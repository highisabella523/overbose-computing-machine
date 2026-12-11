#!/usr/bin/env python3
"""Multi-Location limit matrix: the configured value is a maximum, not a quota.

Covers limits 1, 2, 3, 5, 8 and the supported maximum 10, partially populated
configurations, empty optional slots, exceeding the maximum, and persistence.
"""
import asyncio, os, sys, tempfile, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="lumen-ml-matrix-")
# main.py is tested without downloading framework wheels.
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
import settings as lumen_settings
sys.modules['settings'] = lumen_settings
import main, outbound, proxy_repository as repo, countries

CODES = ["DE", "AL", "LV", "FR", "NL", "SE", "PL", "IT", "ES", "AT", "CH"]

def install_proxies():
    recs = [repo.Record(f"p{c}", f"http://10.0.0.{i + 1}:8080", "http", countries.country_name(c), c, countries.flag_for(c), i) for i, c in enumerate(CODES)]
    repo._records = {r.id: r for r in recs}; repo._last = time.monotonic(); repo._error = ""
    return recs

def locs(n):
    return [{"id": f"loc-{c}", "code": c, "proxy_id": f"p{c}"} for c in CODES[:n]]

async def run():
    recs = install_proxies()
    sub_id, _ = await main.create_sub_group(name="matrix")
    uid, link = await main.make_link(label="shared", limit_bytes=4096, sub_id=sub_id)
    for limit in (1, 2, 3, 5, 8, 10):
        await lumen_settings.apply_settings({"max_subscription_locations": limit})
        assert main._ml_limit() == limit
        for count in sorted({1, min(2, limit), limit}):
            value = await main.validate_multi_location({"enabled": True, "locations": locs(count)})
            assert len(value["locations"]) == count, (limit, count)
            # Empty optional slots never invalidate a partially filled config.
            padded = await main.validate_multi_location({"enabled": True, "locations": locs(count) + [{}, {"code": "", "proxy_id": ""}]})
            assert len(padded["locations"]) == count, (limit, count, "padded")
            async with main.SUBS_LOCK:
                main.SUBS[sub_id]["multi_location"] = value
            entries = main.vless_entries_for_link(main.LINKS[uid], uid, "h.example")
            assert len(entries) == count
            assert await main.resolve_exit_endpoints(main.LINKS[uid], value["locations"][0]["id"]) == [recs[0].endpoint]
        try:
            await main.validate_multi_location({"enabled": True, "locations": locs(limit + 1)})
            raise AssertionError(f"limit {limit} accepted {limit + 1} locations")
        except ValueError:
            pass
        # Persist and reload: a valid partial config must not be flagged.
        await main.save_state(strict=True)
        main.LINKS.clear(); main.SUBS.clear(); await main.load_state()
        assert not main.SUBS[sub_id]["multi_location"].get("migration_required"), limit
        assert len(main.SUBS[sub_id]["multi_location"]["locations"]) >= 1
    # Backward compatibility: an existing two-location group stays usable at any raised limit.
    await lumen_settings.apply_settings({"max_subscription_locations": 8})
    async with main.SUBS_LOCK:
        main.SUBS[sub_id]["multi_location"] = await main.validate_multi_location({"enabled": True, "locations": locs(2)})
    main.SUBS[sub_id]["multi_location"].pop("migration_required", None)
    assert await main.resolve_exit_endpoints(main.LINKS[uid], "loc-AL") == [recs[1].endpoint]
    # The country→preferred mapping is resolved once per validation, not once
    # per location (an O(n) instead of O(n²) lookup for large limits).
    calls = {"n": 0}
    original = main.current_preferred_proxy_by_country
    async def counted():
        calls["n"] += 1
        return {c: f"p{c}" for c in CODES}
    main.current_preferred_proxy_by_country = counted
    try:
        await main.validate_multi_location({"enabled": True, "selection_mode": "country_preferred", "locations": locs(5)})
    finally:
        main.current_preferred_proxy_by_country = original
    assert calls["n"] == 1, calls
    print("ml-limit-matrix: 1=OK 2=OK 3=OK 5=OK 8=OK 10=OK partial=OK empty-slots=OK exceed=rejected persistence=OK legacy-two=OK")

asyncio.run(run())
