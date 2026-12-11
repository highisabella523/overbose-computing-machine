#!/usr/bin/env python3
"""Real gRPC/HTTP2 interoperability test with an Xray-core client.

Requires XRAY_BIN (Xray executable) and curl. Starts Lumen with the dedicated
gRPC listener (TLS, self-signed certificate generated here), creates a
VLESS/gRPC link, and fetches a local target through an Xray SOCKS client that
uses the gRPC outbound. The assertion is on the target body.
"""
import asyncio, datetime, json, os, shutil, socket, ssl, subprocess, sys, tempfile, time, urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
XRAY = os.environ.get("XRAY_BIN", "")
CURL = shutil.which("curl")
UUID = "6ba7b810-9dad-11d1-80b4-00c04fd430c8"


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def wait_port(port, timeout=25, tls=False):
    end = time.time() + timeout
    while time.time() < end:
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=0.5)
            if tls:
                ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
                ctx.wrap_socket(sock, server_hostname="localhost")
            else:
                sock.close()
            return True
        except OSError:
            time.sleep(0.25)
    return False


def make_cert(directory: Path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    return cert_path, key_path, cert.fingerprint(hashes.SHA256()).hex()


def main():
    if not XRAY or not Path(XRAY).exists():
        print("SKIP grpc interop: set XRAY_BIN to an Xray executable")
        return 0
    if not CURL:
        print("SKIP grpc interop: curl is required")
        return 0
    tmp = Path(tempfile.mkdtemp(prefix="lumen-grpc-"))
    cert, key, pin = make_cert(tmp)
    lumen_port, target_port, socks_port, grpc_port = free_port(), free_port(), free_port(), free_port()
    marker = "grpc-interop-" + os.urandom(6).hex()
    (tmp / "marker.txt").write_text(marker, encoding="utf-8")
    env = {**os.environ, "PORT": str(lumen_port), "ADMIN_PASSWORD": "interop-pw", "DATA_DIR": str(tmp / "data"),
           "LUMEN_REQUIRE_PERSISTENT_STORAGE": "0", "VLESS_GRPC_LISTEN_HOST": "127.0.0.1",
           "VLESS_GRPC_LISTEN_PORT": str(grpc_port), "VLESS_GRPC_SERVICE_NAME": "Tun",
           "VLESS_GRPC_TLS_CERT_FILE": str(cert), "VLESS_GRPC_TLS_KEY_FILE": str(key)}
    procs = []
    try:
        procs.append(subprocess.Popen([sys.executable, "main.py"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        assert wait_port(lumen_port), "Lumen did not start"
        assert wait_port(grpc_port), "gRPC listener did not start"
        target = subprocess.Popen([sys.executable, "-m", "http.server", str(target_port), "--bind", "127.0.0.1", "--directory", str(tmp)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs.append(target)
        assert wait_port(target_port), "target did not start"

        jar = CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        base = f"http://127.0.0.1:{lumen_port}"
        req = urllib.request.Request(base + "/api/login", data=json.dumps({"password": "interop-pw"}).encode(), headers={"Content-Type": "application/json"}, method="POST")
        assert opener.open(req, timeout=10).status == 200, "login failed"
        payload = {"label": "grpc-interop", "protocol": "vless-grpc", "uuid": UUID, "limit_value": 0}
        req = urllib.request.Request(base + "/api/links", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST")
        created = json.loads(opener.open(req, timeout=10).read())
        assert created.get("protocol") == "vless-grpc", created
        assert "type=grpc" in created.get("vless_link", ""), created.get("vless_link")

        config = {
            "log": {"loglevel": "warning"},
            "inbounds": [{"listen": "127.0.0.1", "port": socks_port, "protocol": "socks", "settings": {"udp": False}}],
            "outbounds": [{
                "protocol": "vless",
                "settings": {"vnext": [{"address": "127.0.0.1", "port": grpc_port, "users": [{"id": UUID, "encryption": "none"}]}]},
                "streamSettings": {
                    # TLS with explicit certificate pinning: current Xray
                    # removed allowInsecure in favour of pinnedPeerCertSha256.
                    "network": "grpc", "security": "tls",
                    "tlsSettings": {"serverName": "localhost", "pinnedPeerCertSha256": pin, "alpn": ["h2"]},
                    "grpcSettings": {"serviceName": "Tun", "authority": "localhost"},
                },
            }],
        }
        cfg = tmp / "xray-grpc.json"
        cfg.write_text(json.dumps(config), encoding="utf-8")
        procs.append(subprocess.Popen([XRAY, "run", "-c", str(cfg)], cwd=tmp, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        assert wait_port(socks_port), "Xray client did not start"
        url = f"http://127.0.0.1:{target_port}/marker.txt"
        result = subprocess.run([CURL, "-sS", "--max-time", "20", "--socks5-hostname", f"127.0.0.1:{socks_port}", url], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == marker, (result.stdout, marker)
        print(f"grpc interop: real Xray gRPC/TLS client -> Lumen HTTP/2 gRPC -> target OK ({marker})")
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
