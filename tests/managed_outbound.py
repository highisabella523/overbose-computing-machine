#!/usr/bin/env python3
"""Managed outbound lifecycle: loopback-only SOCKS5, health, stop, failure."""
import asyncio, os, socket, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="lumen-ob-")
os.environ["DATA_DIR"] = TMP
import managed_outbound as mo

FAKE = Path(TMP) / "fake_socks.py"
FAKE.write_text(
    "import socket,sys\n"
    "s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
    "s.bind(('127.0.0.1',int(sys.argv[1])));s.listen(8)\n"
    "while True:\n"
    "    c,_=s.accept()\n"
    "    try:\n"
    "        head=c.recv(2)\n"
    "        c.sendall(b'\\x05\\x00' if head[:1]==b'\\x05' else b'\\x05\\xff')\n"
    "    finally:\n"
    "        c.close()\n",
    encoding="utf-8",
)

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close(); return port

async def run():
    mo.set_configs({})
    port = free_port()
    mo.set_configs({"WARP": {"id": "WARP", "enabled": True, "command": f'"{sys.executable}" "{FAKE}" $port', "port": port}})
    status = await mo.start("WARP")
    for _ in range(40):
        status = await mo.status("WARP")
        if status["healthy"]:
            break
        await asyncio.sleep(0.1)
    assert status["running"] and status["healthy"], status
    assert await mo.socks_endpoint("WARP") == f"socks5://127.0.0.1:{port}"
    await mo.stop("WARP")
    assert not (await mo.status("WARP"))["running"]
    try:
        await mo.socks_endpoint("WARP")
        raise AssertionError("stopped outbound resolved")
    except mo.OutboundUnavailableError:
        pass

    # No command: unavailable, never a fabricated connection.
    mo.set_configs({"FIREFOX": {"id": "FIREFOX", "enabled": True, "command": ""}})
    status = await mo.start("FIREFOX")
    assert status["state"] == "unavailable" and not status["healthy"]
    await mo.stop_all()

    # A crashing core is reported as failed; it does not leave a stray process.
    mo.set_configs({"WARP": {"id": "WARP", "enabled": False, "command": f'"{sys.executable}" -c "import sys;sys.exit(9)"', "port": free_port()}})
    await mo.start("WARP")
    for _ in range(30):
        status = await mo.status("WARP")
        if status["state"] == "failed":
            break
        await asyncio.sleep(0.1)
    assert status["state"] == "failed" and not status["running"], status
    assert "Exited with code 9" in status["error"]
    await mo.stop_all()

    # Unknown kinds and out-of-range ports are discarded on load; the safe
    # default for the known kind stays in force.
    mo.set_configs({"x": {"id": "NOPE"}, "y": {"id": "WARP", "port": 0}, "z": {"id": "WARP", "port": 70000}})
    assert mo.get_config("WARP").port == mo.KINDS["WARP"].default_port
    try:
        mo.get_config("NOPE")
        raise AssertionError("unknown kind accepted")
    except ValueError:
        pass
    print("managed-outbound: start=OK socks5-health=OK loopback=OK stop=OK fail-closed=OK unavailable=OK crash-report=OK validation=OK")

asyncio.run(run())
