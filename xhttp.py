"""Native XHTTP (SplitHTTP) inbound for the VLESS relay.

Xray's XHTTP transport carries one VLESS session over ordinary HTTP requests:
a long-lived GET for downlink and a sequence of POSTs for uplink. This module
implements that wire behaviour directly on top of FastAPI/Uvicorn (HTTP/1.1),
reusing ``relay_vless._run_vless_session`` so authentication, IP limits, quota,
Multi-Location and exit-proxy selection behave exactly like WebSocket.

Observed client contract (Xray 26.x, mode=auto):
    GET  /{path}/{uuid}            long-lived downlink stream
    POST /{path}/{uuid}/{seq}      raw VLESS bytes, sequence starts at 0

No WebSocket or ordinary HTTP proxy is involved: the POST bodies are the VLESS
byte stream itself. Sessions are keyed by (uuid, client IP) so two devices that
share a config cannot steal each other's downlink.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import Request
# Starlette's responses are used directly: the project's lightweight test
# harness stubs fastapi but leaves the real starlette package importable.
from starlette.responses import Response, StreamingResponse

MAX_POST_BYTES = 8 * 1024 * 1024
MAX_UPLINK_BUFFERED = 32 * 1024 * 1024
SESSION_IDLE_SECONDS = 300.0

_sessions: dict[tuple[str, str], "_Session"] = {}
_lock = asyncio.Lock()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    return request.client.host if request.client else "unknown"


def _location(uuid: str, loc: str) -> str:
    return str(loc or "")[:24]


class _XHTTPIO:
    """Byte-stream adapter exposing one XHTTP session to the VLESS core."""

    __slots__ = ("session",)

    def __init__(self, session: "_Session") -> None:
        self.session = session

    async def receive(self) -> dict:
        chunk = await self.session.uplink.get()
        if chunk is None:
            return {"type": "http.disconnect"}
        return {"type": "http.receive", "bytes": chunk}

    def receive_nowait(self) -> dict | None:
        try:
            chunk = self.session.uplink.get_nowait()
        except asyncio.QueueEmpty:
            return None
        if chunk is None:
            return {"type": "http.disconnect"}
        return {"type": "http.receive", "bytes": chunk}

    async def send_bytes(self, data: bytes | bytearray | memoryview) -> None:
        if self.session.closed:
            raise ConnectionError("xhttp session closed")
        await self.session.downlink.put(bytes(data))

    async def flush(self) -> None:
        return None

    async def close(self, *, code: int = 1000, reason: str = "") -> None:
        await self.session.finish()


class _Session:
    def __init__(self, uuid: str, client_ip: str, location_id: str) -> None:
        self.uuid = uuid
        self.client_ip = client_ip
        self.location_id = location_id
        self.uplink: asyncio.Queue = asyncio.Queue(maxsize=256)
        self.downlink: asyncio.Queue = asyncio.Queue(maxsize=256)
        self.closed = False
        self.task: asyncio.Task | None = None
        self.reaper: asyncio.Task | None = None
        self.last_seen = time.monotonic()
        self.next_seq = 0
        self.sequence: dict[int, bytes] = {}
        self.buffered = 0

    def start(self) -> None:
        from relay_vless import _run_vless_session

        self.task = asyncio.create_task(
            _run_vless_session(
                _XHTTPIO(self),
                self.uuid,
                client_ip=self.client_ip,
                location_id=self.location_id,
                transport="vless-xhttp",
            ),
            name=f"xhttp-{self.uuid[:8]}",
        )
        self.reaper = asyncio.create_task(self._reap(), name=f"xhttp-reap-{self.uuid[:8]}")

    async def _reap(self) -> None:
        while not self.closed:
            await asyncio.sleep(30)
            if time.monotonic() - self.last_seen > SESSION_IDLE_SECONDS:
                await self.finish()
                return

    async def push(self, seq: int, body: bytes) -> None:
        self.last_seen = time.monotonic()
        if self.closed:
            return
        if seq < self.next_seq:
            return  # duplicate retransmit: already delivered
        if seq > self.next_seq:
            if seq - self.next_seq > 1024 or self.buffered + len(body) > MAX_UPLINK_BUFFERED:
                raise ValueError("xhttp uplink sequence window exceeded")
            self.sequence.setdefault(seq, body)
            self.buffered += len(body)
            return
        await self.uplink.put(body)
        self.next_seq += 1
        while self.next_seq in self.sequence:
            chunk = self.sequence.pop(self.next_seq)
            self.buffered -= len(chunk)
            await self.uplink.put(chunk)
            self.next_seq += 1

    async def finish(self) -> None:
        if self.closed:
            return
        self.closed = True
        for queue in (self.uplink, self.downlink):
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass
        for task in (self.task, self.reaper):
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        async with _lock:
            _sessions.pop((self.uuid, self.client_ip), None)


async def _session_for(request: Request, uuid: str, location_id: str = "") -> _Session:
    key = (uuid, _client_ip(request))
    async with _lock:
        session = _sessions.get(key)
        if session is None or session.closed:
            session = _Session(uuid, key[1], _location(uuid, location_id))
            _sessions[key] = session
            session.start()
        elif location_id:
            session.location_id = _location(uuid, location_id)
        return session


async def handle_post(request: Request, uuid: str, seq: object = 0, location_id: str = "") -> Response:
    try:
        sequence = int(seq)
    except (TypeError, ValueError):
        return Response(status_code=400)
    if sequence < 0:
        return Response(status_code=400)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_POST_BYTES:
        return Response(status_code=413)
    body = await request.body()
    if len(body) > MAX_POST_BYTES:
        return Response(status_code=413)
    session = await _session_for(request, uuid, location_id)
    try:
        await session.push(sequence, body)
    except ValueError:
        return Response(status_code=409)
    return Response(status_code=200)


async def handle_get(request: Request, uuid: str, location_id: str = "") -> StreamingResponse:
    session = await _session_for(request, uuid, location_id)

    async def stream():
        try:
            while True:
                chunk = await session.downlink.get()
                if chunk is None:
                    break
                yield chunk
        finally:
            await session.finish()

    headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    return StreamingResponse(stream(), media_type="application/octet-stream", headers=headers)


def reset_sessions() -> None:
    """Test helper: drop every session without touching global state."""
    _sessions.clear()
