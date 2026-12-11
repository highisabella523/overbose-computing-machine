#!/usr/bin/env python3
"""TLS SNI modes are independent from the dial address and the WS host.

Three modes are exercised separately: automatic, explicit/custom and disabled.
Disabled must stay empty through persistence and link generation.
"""
import asyncio, os, sys, tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="lumen-sni-")
import types
class App:
    def __init__(self, *a, **k): pass
    def deco(self, *a, **k): return lambda f: f
    on_event = get = post = patch = delete = api_route = middleware = deco
    def add_middleware(self, *a, **k): pass
    def add_api_websocket_route(self, *a, **k): pass
class HTTPException(Exception):
    def __init__(self, status_code=500, detail=''): self.status_code = status_code; self.detail = detail
class Dummy: pass
class WebSocketDisconnect(Exception): pass
fa = types.ModuleType('fastapi'); fa.FastAPI = App; fa.Request = Dummy; fa.HTTPException = HTTPException; fa.WebSocket = Dummy; fa.WebSocketDisconnect = WebSocketDisconnect; fa.Depends = lambda f: f
responses = types.ModuleType('fastapi.responses')
for n in ['Response', 'HTMLResponse', 'JSONResponse', 'RedirectResponse']:
    setattr(responses, n, type(n, (), {'__init__': lambda self, *a, **k: None}))
cors = types.ModuleType('fastapi.middleware.cors'); cors.CORSMiddleware = Dummy
sys.modules.update({'fastapi': fa, 'fastapi.responses': responses, 'fastapi.middleware': types.ModuleType('fastapi.middleware'), 'fastapi.middleware.cors': cors})
sys.modules['aiofiles'] = types.ModuleType('aiofiles')
httpx = types.ModuleType('httpx'); httpx.AsyncClient = Dummy; httpx.Limits = Dummy; httpx.Timeout = Dummy; sys.modules['httpx'] = httpx
uv = types.ModuleType('uvicorn'); uv.Config = Dummy; uv.Server = Dummy; sys.modules['uvicorn'] = uv
t = types.ModuleType('telegram_bot')
async def noop(*a, **k): pass
t.start_bot = noop; t.stop_bot = noop; sys.modules['telegram_bot'] = t
pg = types.ModuleType('pages'); pg.LOGIN_HTML = pg.DASHBOARD_HTML = pg.LANDING_HTML = ''; sys.modules['pages'] = pg
from config_address import link_hosts
import main

def q(link):
    return parse_qs(urlsplit(link).query)

async def run():
    service = "service.example.com"
    # 1) Automatic: domain address is its own SNI; an IP keeps the service SNI.
    assert link_hosts("", "", service, sni_mode="auto") == (service, service)
    assert link_hosts("edge.example.com", "", service, sni_mode="auto") == ("edge.example.com", "edge.example.com")
    assert link_hosts("104.16.1.1", "", service, sni_mode="auto") == ("104.16.1.1", service)
    # 2) Explicit: the typed SNI wins and never rewrites the dial address.
    assert link_hosts("104.16.1.1", "front.example.org", service, sni_mode="auto") == ("104.16.1.1", "front.example.org")
    assert link_hosts("104.16.1.1", "front.example.org", service, sni_mode="off") == ("104.16.1.1", "front.example.org")
    # 3) Disabled: empty stays empty, never back-filled from address or host.
    assert link_hosts("104.16.1.1", "", service, sni_mode="off") == ("104.16.1.1", "")
    assert link_hosts("edge.example.com", "", service, sni_mode="off") == ("edge.example.com", "")

    uid, link = await main.make_link(label="sni-off", address="104.16.1.1", sni="", sni_mode="off")
    generated = main.vless_link_for_link(link, uid, service)
    params = q(generated)
    assert "sni" not in params, params
    assert params["host"] == [service], params
    assert generated.split("@", 1)[1].startswith("104.16.1.1:"), generated

    uid2, link2 = await main.make_link(label="sni-explicit", address="104.16.1.1", sni="front.example.org")
    params2 = q(main.vless_link_for_link(link2, uid2, service))
    assert params2["sni"] == ["front.example.org"] and params2["host"] == [service], params2

    uid3, link3 = await main.make_link(label="sni-auto-ip", address="104.16.1.1", sni="", sni_mode="auto")
    params3 = q(main.vless_link_for_link(link3, uid3, service))
    assert params3["sni"] == [service], params3

    await main.save_state(strict=True)
    main.LINKS.clear()
    await main.load_state()
    assert main.LINKS[uid]["sni"] == "" and main.LINKS[uid]["sni_mode"] == "off"
    assert "sni" not in q(main.vless_link_for_link(main.LINKS[uid], uid, service))
    print("sni-modes: auto=OK explicit=OK off=OK dial-independent=OK ws-host-independent=OK persistence=OK")

asyncio.run(run())
