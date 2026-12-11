"""Genuine HTTP/2 gRPC inbound for the VLESS relay.

Xray's gRPC transport is a bidirectional HTTP/2 stream carrying length-prefixed
gRPC messages under ``/{serviceName}/Tun``. Uvicorn here is HTTP/1.1-only, so
this module runs a dedicated ``h2`` listener (plaintext h2c or TLS when a
certificate is mounted) and feeds the decoded VLESS byte stream into the same
``relay_vless._run_vless_session`` core as WebSocket, Raw TCP and XHTTP.

Deployment is opt-in through the VLESS_GRPC_* environment variables; when the
listener is not configured the transport reports itself unavailable instead of
emitting a URI that cannot work.
"""
from __future__ import annotations

import asyncio
import os
import ssl
from pathlib import Path
from typing import Any

import h2.config
import h2.connection
import h2.events
import h2.exceptions

MAX_CONNECTIONS = 128
GRPC_PREFIX = 5
MAX_MESSAGE = 16 * 1024 * 1024


def config() -> dict[str, Any]:
    try:
        port = int(os.environ.get("VLESS_GRPC_LISTEN_PORT", "0") or 0)
    except ValueError:
        port = 0
    try:
        max_connections = int(os.environ.get("VLESS_GRPC_MAX_CONNECTIONS", str(MAX_CONNECTIONS)) or MAX_CONNECTIONS)
    except ValueError:
        max_connections = MAX_CONNECTIONS
    return {
        "host": os.environ.get("VLESS_GRPC_LISTEN_HOST", "0.0.0.0").strip() or "0.0.0.0",
        "port": port if 0 <= port <= 65535 else 0,
        "cert": os.environ.get("VLESS_GRPC_TLS_CERT_FILE", "").strip(),
        "key": os.environ.get("VLESS_GRPC_TLS_KEY_FILE", "").strip(),
        "service_name": (os.environ.get("VLESS_GRPC_SERVICE_NAME", "Tun").strip() or "Tun")[:40],
        "max_connections": max(1, min(max_connections, 1024)),
    }


def service_for_location(location_id: object) -> str:
    """The gRPC service name carries the Multi-Location hint as a suffix."""
    base = config()["service_name"]
    safe = "".join(ch for ch in str(location_id or "") if ch.isalnum() or ch in "-_")[:24]
    return f"{base}__{safe}" if safe else base


def location_from_service(service: str) -> str:
    base = config()["service_name"]
    if service.startswith(base + "__"):
        return service[len(base) + 2:][:24]
    return ""


def _tls_context() -> ssl.SSLContext | None:
    cfg = config()
    if not (cfg["cert"] and cfg["key"]):
        return None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cfg["cert"], cfg["key"])
    context.set_alpn_protocols(["h2"])
    return context


class _GRPCIO:
    """VLESS byte stream over one HTTP/2 gRPC stream."""

    __slots__ = ("conn", "stream_id", "writer", "uplink", "closed", "send_event", "client_ip")

    def __init__(self, conn: h2.connection.H2Connection, stream_id: int, writer: asyncio.StreamWriter) -> None:
        self.conn = conn
        self.stream_id = stream_id
        self.writer = writer
        peer = writer.get_extra_info("peername")
        self.client_ip = str(peer[0]) if isinstance(peer, tuple) and peer else "unknown"
        self.uplink: asyncio.Queue = asyncio.Queue(maxsize=256)
        self.closed = False
        self.send_event = asyncio.Event()

    async def receive(self) -> dict:
        chunk = await self.uplink.get()
        if chunk is None:
            return {"type": "grpc.disconnect"}
        return {"type": "grpc.receive", "bytes": chunk}

    def receive_nowait(self) -> dict | None:
        try:
            chunk = self.uplink.get_nowait()
        except asyncio.QueueEmpty:
            return None
        if chunk is None:
            return {"type": "grpc.disconnect"}
        return {"type": "grpc.receive", "bytes": chunk}

    async def send_bytes(self, data: bytes | bytearray | memoryview) -> None:
        if self.closed:
            raise ConnectionError("grpc stream closed")
        payload = bytes(data)
        frame = b"\x00" + len(payload).to_bytes(4, "big") + payload
        while frame:
            window = self.conn.local_flow_control_window(self.stream_id)
            if window <= 0:
                self.send_event.clear()
                await self.send_event.wait()
                continue
            part, frame = frame[:window], frame[window:]
            try:
                self.conn.send_data(self.stream_id, part, end_stream=False)
            except (h2.exceptions.StreamClosedError, h2.exceptions.ProtocolError):
                self.closed = True
                raise ConnectionError("grpc stream closed")
            self.writer.write(self.conn.data_to_send())
            await self.writer.drain()

    async def flush(self) -> None:
        await self.writer.drain()

    async def close(self, *, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.conn.send_headers(self.stream_id, [("grpc-status", "0")], end_stream=True)
            self.writer.write(self.conn.data_to_send())
            await self.writer.drain()
        except Exception:
            pass


class GRPCListener:
    """Owns the opt-in gRPC/HTTP2 listener and its connection lifecycle."""

    def __init__(self) -> None:
        self.server: asyncio.AbstractServer | None = None
        self.running = False
        self.error = ""
        self._connections: set[asyncio.Task] = set()

    def availability(self) -> tuple[bool, str]:
        cfg = config()
        if not cfg["port"]:
            return False, "gRPC listener is not configured (set VLESS_GRPC_LISTEN_PORT)."
        if not self.running:
            return False, self.error or "gRPC listener is not running."
        return True, ""

    async def start(self) -> None:
        if self.running:
            return
        cfg = config()
        if not cfg["port"]:
            self.error = "gRPC listener is not configured"
            return
        try:
            self.server = await asyncio.start_server(
                self._handle, cfg["host"], cfg["port"], ssl=_tls_context(),
            )
            self.running = True
            self.error = ""
        except Exception as exc:
            self.error = f"gRPC listener failed: {type(exc).__name__}: {exc}"
            self.server = None

    async def stop(self) -> None:
        self.running = False
        if self.server is not None:
            self.server.close()
            try:
                await self.server.wait_closed()
            except Exception:
                pass
            self.server = None
        for task in list(self._connections):
            task.cancel()
        if self._connections:
            await asyncio.gather(*self._connections, return_exceptions=True)
        self._connections.clear()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if len(self._connections) >= config()["max_connections"]:
            writer.close()
            return
        task = asyncio.current_task()
        if task is not None:
            self._connections.add(task)
        conn = h2.connection.H2Connection(config=h2.config.H2Configuration(client_side=False, header_encoding="utf-8"))
        conn.initiate_connection()
        writer.write(conn.data_to_send())
        await writer.drain()
        streams: dict[int, _GRPCIO] = {}
        sessions: set[asyncio.Task] = set()
        buffers: dict[int, bytearray] = {}
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.RequestReceived):
                        stream_id = event.stream_id
                        headers = {str(k).lower(): str(v) for k, v in event.headers}
                        path = headers.get(":path", "")
                        service = path.strip("/").split("/", 1)[0]
                        base = config()["service_name"]
                        if (
                            headers.get(":method") != "POST"
                            or not path.endswith("/Tun")
                            or not (service == base or service.startswith(base + "__"))
                            or not headers.get("content-type", "").startswith("application/grpc")
                        ):
                            conn.send_headers(stream_id, [(":status", "404")], end_stream=True)
                            writer.write(conn.data_to_send())
                            continue
                        conn.send_headers(stream_id, [
                            (":status", "200"),
                            ("content-type", "application/grpc"),
                            ("grpc-encoding", "identity"),
                            ("grpc-accept-encoding", "identity"),
                        ])
                        writer.write(conn.data_to_send())
                        io = _GRPCIO(conn, stream_id, writer)
                        streams[stream_id] = io
                        buffers[stream_id] = bytearray()
                        session = asyncio.create_task(
                            self._serve(io, location_from_service(service)),
                            name=f"grpc-{stream_id}",
                        )
                        sessions.add(session)
                        session.add_done_callback(sessions.discard)
                    elif isinstance(event, h2.events.DataReceived):
                        stream_id = event.stream_id
                        buffer = buffers.get(stream_id)
                        io = streams.get(stream_id)
                        if buffer is None or io is None:
                            continue
                        buffer.extend(event.data)
                        conn.acknowledge_received_data(event.flow_controlled_length, stream_id)
                        while len(buffer) >= GRPC_PREFIX:
                            length = int.from_bytes(buffer[1:5], "big")
                            if length > MAX_MESSAGE:
                                await io.uplink.put(None)
                                buffer.clear()
                                break
                            if len(buffer) < GRPC_PREFIX + length:
                                break
                            message = bytes(buffer[GRPC_PREFIX:GRPC_PREFIX + length])
                            del buffer[:GRPC_PREFIX + length]
                            await io.uplink.put(message)
                        writer.write(conn.data_to_send())
                        await writer.drain()
                    elif isinstance(event, h2.events.WindowUpdated):
                        io = streams.get(event.stream_id)
                        if io is not None:
                            io.send_event.set()
                    elif isinstance(event, h2.events.StreamEnded):
                        io = streams.get(event.stream_id)
                        if io is not None:
                            await io.uplink.put(None)
                    elif isinstance(event, h2.events.StreamReset):
                        io = streams.get(event.stream_id)
                        if io is not None:
                            await io.uplink.put(None)
                writer.write(conn.data_to_send())
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError, h2.exceptions.ProtocolError):
            pass
        finally:
            for io in streams.values():
                await io.uplink.put(None)
            for session in list(sessions):
                session.cancel()
            if sessions:
                await asyncio.gather(*sessions, return_exceptions=True)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            if task is not None:
                self._connections.discard(task)

    async def _serve(self, io: _GRPCIO, location_id: str) -> None:
        from relay_vless import _collect_header, _run_vless_session

        try:
            _command, address, port, payload, header_bytes, uuid = await _collect_header(
                io, b"", prefetch_payload=False, include_uuid=True,
            )
            await _run_vless_session(
                io,
                uuid,
                client_ip=io.client_ip,
                location_id=location_id,
                transport="vless-grpc",
                prepared_header=(_command, address, port, payload, header_bytes),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            await io.uplink.put(None)


GRPC_LISTENER = GRPCListener()
