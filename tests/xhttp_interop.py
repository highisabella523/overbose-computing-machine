#!/usr/bin/env python3
"""Real XHTTP interoperability test with an Xray-core client.

Requires an Xray executable (``XRAY_BIN``) and curl. Starts Lumen, creates a
VLESS/XHTTP link, runs a local target HTTP server, launches an Xray SOCKS client
using the XHTTP outbound, and fetches the target through it. The assertion is on
the target's body, so a mere open port or SOCKS greeting is not enough.
"""
import json, os, shutil, socket, subprocess, sys, tempfile, time, urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
XRAY = os.environ.get("XRAY_BIN", "")
CURL = shutil.which("curl")
UUID = "6ba7b810-9dad-11d1-80b4-00c04fd430c8"


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def wait_port(port, timeout=25):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.25)
    return False


def main():
    if not XRAY or not Path(XRAY).exists():
        print("SKIP xhttp interop: set XRAY_BIN to an Xray executable")
        return 0
    if not CURL:
        print("SKIP xhttp interop: curl is required")
        return 0
    tmp = Path(tempfile.mkdtemp(prefix="lumen-xhttp-"))
    lumen_port, target_port, socks_port = free_port(), free_port(), free_port()
    marker = "xhttp-interop-" + os.urandom(6).hex()
    (tmp / "marker.txt").write_text(marker, encoding="utf-8")
    data_dir = tmp / "data"
    env = {**os.environ, "PORT": str(lumen_port), "ADMIN_PASSWORD": "interop-pw", "DATA_DIR": str(data_dir), "LUMEN_REQUIRE_PERSISTENT_STORAGE": "0"}
    procs = []
    try:
        procs.append(subprocess.Popen([sys.executable, "main.py"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        assert wait_port(lumen_port), "Lumen did not start"
        target = subprocess.Popen([sys.executable, "-m", "http.server", str(target_port), "--bind", "127.0.0.1", "--directory", str(tmp)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs.append(target)
        assert wait_port(target_port), "target did not start"

        jar = CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        base = f"http://127.0.0.1:{lumen_port}"
        req = urllib.request.Request(base + "/api/login", data=json.dumps({"password": "interop-pw"}).encode(), headers={"Content-Type": "application/json"}, method="POST")
        assert opener.open(req, timeout=10).status == 200, "login failed"
        payload = {"label": "xhttp-interop", "protocol": "vless-xhttp", "transport_settings": {"mode": "auto"}, "uuid": UUID, "limit_value": 0}
        req = urllib.request.Request(base + "/api/links", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST")
        created = json.loads(opener.open(req, timeout=10).read())
        assert created.get("protocol") == "vless-xhttp", created
        assert "type=xhttp" in created.get("vless_link", ""), created.get("vless_link")

        config = {
            "log": {"loglevel": "warning"},
            "inbounds": [{"listen": "127.0.0.1", "port": socks_port, "protocol": "socks", "settings": {"udp": False}}],
            "outbounds": [{
                "protocol": "vless",
                "settings": {"vnext": [{"address": "127.0.0.1", "port": lumen_port, "users": [{"id": UUID, "encryption": "none"}]}]},
                "streamSettings": {"network": "xhttp", "security": "none", "xhttpSettings": {"path": "/xhttp", "host": f"127.0.0.1:{lumen_port}", "mode": "auto"}},
            }],
        }
        cfg = tmp / "xray-client.json"
        cfg.write_text(json.dumps(config), encoding="utf-8")
        procs.append(subprocess.Popen([XRAY, "run", "-c", str(cfg)], cwd=tmp, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        assert wait_port(socks_port), "Xray client did not start"
        url = f"http://127.0.0.1:{target_port}/marker.txt"
        body = subprocess.run([CURL, "-sS", "--max-time", "20", "--socks5-hostname", f"127.0.0.1:{socks_port}", url], capture_output=True, text=True)
        assert body.returncode == 0, body.stderr
        assert body.stdout.strip() == marker, (body.stdout, marker)
        print(f"xhttp interop: real Xray client -> Lumen XHTTP -> target OK ({marker})")
        return 0
    finally:
        for proc in reversed(procs):
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    sys.exit(main())
