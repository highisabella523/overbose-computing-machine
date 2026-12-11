"""Managed external outbound processes (FIREFOX and WARP).

Lumen's data plane is a native Python relay. The Firefox-account VPN core
(Arman VPN) and the WARP/MASQUE core (Aether) are separate programs that expose
a local authenticated-or-loopback SOCKS5 proxy. Embedding their desktop GUIs
would make no sense for a backend, so this module manages them as supervised
child processes:

* the admin supplies the exact command (no binary is assumed to exist);
* the process binds a loopback port only, never a public interface;
* startup, health (a real SOCKS5 handshake, not just an open port), restart
  with bounded exponential backoff, and shutdown are owned by Lumen;
* a missing binary or credentials leaves the outbound "unavailable" and every
  route that selected it fails closed instead of going direct.

The command template supports ``$port``, ``$data_dir`` and ``$config``. It is
split with :mod:`shlex` and executed without a shell.
"""
from __future__ import annotations

import asyncio
import os
import shlex
import sys
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from string import Template
from typing import Any

LOOPBACK_HOST = "127.0.0.1"
RESTART_BASE = 2.0
RESTART_MAX = 60.0
MAX_RESTARTS = 8
HEALTH_TIMEOUT = 2.0
LOG_LINES = 120


class OutboundUnavailableError(OSError):
    """The selected managed outbound is not running/healthy; never fall back."""


@dataclass(frozen=True)
class OutboundKind:
    id: str
    label: str
    description: str
    default_port: int
    documentation: str


KINDS: dict[str, OutboundKind] = {
    "FIREFOX": OutboundKind(
        id="FIREFOX",
        label="FIREFOX (Arman VPN core)",
        description=(
            "Unofficial Firefox-account VPN core. Not affiliated with or endorsed "
            "by Mozilla. Run the Arman VPN server core and point this at its local "
            "SOCKS5/HTTP proxy."
        ),
        default_port=10810,
        documentation="https://github.com/armanlife/arman-vpn-client",
    ),
    "WARP": OutboundKind(
        id="WARP",
        label="WARP (Aether core)",
        description=(
            "Cloudflare WARP through Aether (MASQUE HTTP/3 or HTTP/2, WireGuard). "
            "Run the Aether binary with a persistent config and its loopback SOCKS5 port."
        ),
        default_port=1819,
        documentation="https://github.com/CluvexStudio/Aether",
    ),
}


@dataclass
class OutboundConfig:
    id: str
    enabled: bool = False
    command: str = ""
    port: int = 0
    settings: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "enabled": bool(self.enabled),
            "command": self.command,
            "port": int(self.port or KINDS[self.id].default_port),
            "settings": dict(self.settings),
        }


def _config_from_dict(raw: object) -> OutboundConfig:
    data = raw if isinstance(raw, dict) else {}
    kind_id = str(data.get("id") or "").upper()
    if kind_id not in KINDS:
        raise ValueError(f"unknown outbound kind: {kind_id or '(empty)'}")
    try:
        port = int(data.get("port") or KINDS[kind_id].default_port)
    except (TypeError, ValueError) as exc:
        raise ValueError("outbound port must be an integer") from exc
    if not 1 <= port <= 65535:
        raise ValueError("outbound port must be 1..65535")
    settings = data.get("settings")
    return OutboundConfig(
        id=kind_id,
        enabled=bool(data.get("enabled", False)),
        command=str(data.get("command") or "").strip()[:2000],
        port=port,
        settings=dict(settings) if isinstance(settings, dict) else {},
    )


_configs: dict[str, OutboundConfig] = {}
_processes: dict[str, "ManagedProcess"] = {}


def set_configs(raw: object) -> None:
    """Install persisted configs (the state document is the source of truth)."""
    global _configs
    configs: dict[str, OutboundConfig] = {}
    entries = raw.values() if isinstance(raw, dict) else raw if isinstance(raw, list) else []
    for entry in entries:
        try:
            config = _config_from_dict(entry)
        except ValueError:
            continue
        configs[config.id] = config
    for kind_id in KINDS:
        configs.setdefault(kind_id, OutboundConfig(id=kind_id, port=KINDS[kind_id].default_port))
    _configs = configs


def configs_payload() -> dict:
    return {kind_id: config.as_dict() for kind_id, config in _configs.items()} or {
        kind_id: OutboundConfig(id=kind_id, port=kind.default_port).as_dict()
        for kind_id, kind in KINDS.items()
    }


def get_config(kind_id: object) -> OutboundConfig:
    key = str(kind_id or "").upper()
    if key not in KINDS:
        raise ValueError("unknown outbound kind")
    return _configs.get(key) or OutboundConfig(id=key, port=KINDS[key].default_port)


async def configure(kind_id: object, patch: object) -> OutboundConfig:
    """Validate and apply an admin update, restarting the process if needed."""
    key = str(kind_id or "").upper()
    if key not in KINDS or not isinstance(patch, dict):
        raise ValueError("invalid outbound configuration")
    current = get_config(key)
    merged = current.as_dict()
    merged.update({k: v for k, v in patch.items() if k in {"enabled", "command", "port", "settings"}})
    merged["id"] = key
    updated = _config_from_dict(merged)
    _configs[key] = updated
    await stop(key)
    if updated.enabled:
        await start(key)
    return updated


def data_dir(kind_id: str) -> Path:
    return Path(os.environ.get("DATA_DIR", "/data")) / "outbounds" / kind_id.lower()


class ManagedProcess:
    """One supervised child process with a bounded log and restart policy."""

    def __init__(self, config: OutboundConfig) -> None:
        self.config = config
        self.process: asyncio.subprocess.Process | None = None
        self.task: asyncio.Task | None = None
        self.state = "stopped"
        self.error = ""
        self.started_at = ""
        self.restarts = 0
        self.logs: deque[str] = deque(maxlen=LOG_LINES)
        self._stopping = False

    def command_argv(self) -> list[str]:
        template = Template(self.config.command)
        port = self.config.port
        directory = data_dir(self.config.id)
        rendered = template.safe_substitute(
            port=port,
            data_dir=str(directory),
            config=str(directory / "config.toml"),
        )
        argv = shlex.split(rendered, posix=sys.platform != "win32")
        if sys.platform == "win32":
            # Non-POSIX shlex keeps the quotes; Windows CreateProcess wants the
            # bare path (spaces are preserved because the token is passed as is).
            argv = [
                token[1:-1] if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'"
                else token
                for token in argv
            ]
        return argv

    async def start(self) -> None:
        if self.process is not None or self.state == "running":
            return
        if not self.config.command.strip():
            self.state, self.error = "unavailable", "No command configured"
            return
        try:
            argv = self.command_argv()
        except ValueError as exc:
            self.state, self.error = "failed", f"Invalid command: {exc}"
            return
        if not argv:
            self.state, self.error = "unavailable", "No command configured"
            return
        directory = data_dir(self.config.id)
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.state, self.error = "failed", f"Could not create data directory: {exc}"
            return
        env = dict(os.environ)
        env.update({
            "LUMEN_OUTBOUND_ID": self.config.id,
            "LUMEN_OUTBOUND_PORT": str(self.config.port),
            "LUMEN_OUTBOUND_DATA": str(directory),
        })
        self._stopping = False
        try:
            self.process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(directory),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except (OSError, ValueError) as exc:
            self.process = None
            self.state, self.error = "failed", f"Could not start: {type(exc).__name__}"
            return
        self.state = "running"
        self.error = ""
        self.started_at = datetime.now().isoformat()
        self.task = asyncio.create_task(self._supervise(), name=f"outbound-{self.config.id}")

    async def _supervise(self) -> None:
        process = self.process
        if process is None:
            return
        reader = process.stdout
        if reader is not None:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    self.logs.append(line.decode("utf-8", "replace").rstrip()[:400])
                except Exception:
                    pass
        code = await process.wait()
        self.process = None
        if self._stopping:
            self.state = "stopped"
            return
        self.state = "failed"
        self.error = f"Exited with code {code}"
        if not self.config.enabled or self.restarts >= MAX_RESTARTS:
            return
        self.restarts += 1
        delay = min(RESTART_BASE * (2 ** (self.restarts - 1)), RESTART_MAX)
        await asyncio.sleep(delay)
        if not self._stopping and self.config.enabled:
            await self.start()

    async def stop(self) -> None:
        self._stopping = True
        process, self.process = self.process, None
        if process is not None and process.returncode is None:
            try:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
            except ProcessLookupError:
                pass
        task, self.task = self.task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self.state != "failed":
            self.state = "stopped"

    async def health(self) -> dict:
        if self.state != "running" or self.process is None:
            return {"ok": False, "latency_ms": None, "error": self.error or self.state}
        started = asyncio.get_running_loop().time()
        writer = None
        try:
            async with asyncio.timeout(HEALTH_TIMEOUT):
                reader, writer = await asyncio.open_connection(LOOPBACK_HOST, self.config.port)
                # A real SOCKS5 greeting proves the listener speaks the protocol,
                # not merely that a port is open.
                writer.write(b"\x05\x01\x00")
                await writer.drain()
                reply = await reader.readexactly(2)
                if reply[0] != 5:
                    raise OSError("not a SOCKS5 listener")
            return {"ok": True, "latency_ms": round((asyncio.get_running_loop().time() - started) * 1000, 2), "error": ""}
        except Exception as exc:
            return {"ok": False, "latency_ms": None, "error": type(exc).__name__}
        finally:
            if writer is not None:
                writer.close()


async def start(kind_id: object) -> dict:
    key = str(kind_id or "").upper()
    if key not in KINDS:
        raise ValueError("unknown outbound kind")
    process = _processes.get(key)
    if process is None:
        process = _processes[key] = ManagedProcess(get_config(key))
    else:
        process.config = get_config(key)
    await process.start()
    return await status(key)


async def stop(kind_id: object) -> None:
    process = _processes.get(str(kind_id or "").upper())
    if process is not None:
        await process.stop()


async def stop_all() -> None:
    for kind_id in list(_processes):
        await stop(kind_id)


async def start_enabled() -> None:
    for kind_id in KINDS:
        if get_config(kind_id).enabled:
            await start(kind_id)


async def status(kind_id: object) -> dict:
    key = str(kind_id or "").upper()
    config = get_config(key)
    process = _processes.get(key)
    health = await process.health() if process is not None else {"ok": False, "latency_ms": None, "error": "not started"}
    return {
        "id": key,
        "label": KINDS[key].label,
        "description": KINDS[key].description,
        "documentation": KINDS[key].documentation,
        "enabled": config.enabled,
        "command_configured": bool(config.command),
        "port": config.port,
        "state": process.state if process is not None else "stopped",
        "running": bool(process is not None and process.state == "running" and process.process is not None),
        "healthy": bool(health.get("ok")),
        "latency_ms": health.get("latency_ms"),
        "error": health.get("error") or (process.error if process is not None else ""),
        "restarts": process.restarts if process is not None else 0,
        "started_at": process.started_at if process is not None else "",
        "logs": list(process.logs)[-20:] if process is not None else [],
        "settings": dict(config.settings),
    }


async def statuses() -> list[dict]:
    return [await status(kind_id) for kind_id in KINDS]


async def socks_endpoint(kind_id: object) -> str:
    """Loopback SOCKS5 endpoint for a healthy managed outbound, or fail closed."""
    key = str(kind_id or "").upper()
    if key not in KINDS:
        raise OutboundUnavailableError("unknown managed outbound")
    process = _processes.get(key)
    if process is None or process.state != "running":
        raise OutboundUnavailableError(f"managed outbound {key} is not running")
    health = await process.health()
    if not health.get("ok"):
        raise OutboundUnavailableError(f"managed outbound {key} is unhealthy")
    return f"socks5://{LOOPBACK_HOST}:{process.config.port}"
