#!/usr/bin/env python3
"""Real-browser smoke test for the Lumen panel (Playwright + Chromium).

Verifies the existing interface still renders at desktop and mobile sizes, that
all pages navigate, that there are no unexpected console/network errors, and
that the new plan/outbound controls persist through a reload.

    python tests/panel_browser_smoke.py [baseUrl] [password]
"""
import json
import os
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8201"
PASSWORD = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("PANEL_PASSWORD", "newpw")
SHOTS = Path(tempfile.mkdtemp(prefix="lumen-shots-"))
DESKTOP = {"width": 1440, "height": 900}
MOBILE = {"width": 390, "height": 844}
PAGES = [
    ("overview", "Control room"), ("links", "Route studio"),
    ("subscriptions", "Subscriptions"), ("subgroups", "Sub Groups"),
    ("connections", "Active connections"), ("traffic", "Traffic"),
    ("logs", "Activity Log"), ("errors", "Errors"),
    ("security", "Security"), ("settings", "Settings"),
]
def expected(kind, detail):
    text = str(detail)
    if "/api/update/status" in text or "favicon" in text or "/api/login" in text:
        return True
    # The deliberate wrong-password attempt (401) and the token-less updater
    # probe (502) are expected; the browser logs them as console errors.
    return kind == "console" and ("401" in text or "502" in text)
results = []

def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("  ok   " if ok else "FAIL ") + name + ("" if ok else "  " + str(detail)[:300]))
    return ok

def attach(problems, page):
    page.on("console", lambda m: problems.append(("console", m.text)) if m.type == "error" else None)
    page.on("pageerror", lambda e: problems.append(("pageerror", str(e))))
    page.on("requestfailed", lambda r: problems.append(("requestfailed", r.url)))
    page.on("response", lambda r: problems.append(("http " + str(r.status), r.url)) if r.status >= 400 else None)

def login(page):
    page.goto(BASE + "/login", wait_until="networkidle")
    page.fill("#pw", PASSWORD)
    page.click("#btn")
    page.wait_for_url("**/dashboard", timeout=15000)
    page.wait_for_timeout(2500)

with sync_playwright() as pw:
    browser = pw.chromium.launch()
    problems = []
    ctx = browser.new_context(viewport=DESKTOP)
    page = ctx.new_page()
    attach(problems, page)

    page.goto(BASE + "/login", wait_until="networkidle")
    check("login page renders", page.locator("#form, form").first.is_visible())
    check("login title mentions Lumen", "Lumen" in page.title())
    page.fill("#pw", "definitely-wrong")
    page.click("#btn")
    page.wait_for_timeout(1200)
    check("wrong password shows an error", page.locator("#err.show").is_visible())
    check("stays on /login", page.url.endswith("/login"))
    login(page)
    check("landed on the dashboard", "/dashboard" in page.url)
    check("sidebar visible", page.locator(".sidebar").is_visible())
    page.screenshot(path=str(SHOTS / "desktop-dashboard.png"), full_page=True)

    for pg, title in PAGES:
        page.click(f'.nav-it[data-pg="{pg}"]')
        page.wait_for_timeout(900)
        visible = page.locator(f"#pg-{pg}.on").is_visible()
        content = page.locator(f"#pg-{pg}").evaluate("el => el.textContent.trim().length")
        check(f'page "{title}" renders', visible and content > 20, f"visible={visible} chars={content}")

    # New controls exist and are backed by the real API.
    page.click('.nav-it[data-pg="settings"]')
    page.wait_for_timeout(1200)
    check("store plans panel present", page.locator("#store-plans-panel").count() == 1)
    check("managed outbounds panel present", page.locator("#managed-outbounds-panel").count() == 1)
    plans = page.evaluate("async () => (await (await fetch('/api/store/plans')).json())")
    check("plans API returns the catalogue", len(plans.get("plans") or []) >= 3, json.dumps(plans)[:200])
    outbounds = page.evaluate("async () => (await (await fetch('/api/outbounds')).json())")
    ids = {o["id"] for o in outbounds.get("outbounds") or []}
    check("outbounds API exposes FIREFOX and WARP", {"FIREFOX", "WARP"} <= ids, ids)

    # Admin edit through the panel persists across a full reload.
    original = next(p for p in plans["plans"] if p["id"] == "economic")
    new_price = int(original["price"]) + 1234
    saved = page.evaluate(
        """async (plan) => {
            const r = await fetch('/api/store/plans', {method:'POST', headers:{'Content-Type':'application/json'},
                body: JSON.stringify({plan, original_id: plan.id})});
            return {status:r.status, body:await r.json()};
        }""",
        {**original, "price": new_price},
    )
    check("plan price update accepted", saved["status"] == 200, saved)
    page.reload(wait_until="networkidle")
    page.wait_for_timeout(1200)
    page.click('.nav-it[data-pg="settings"]')
    page.wait_for_timeout(1500)
    after = page.evaluate("async () => (await (await fetch('/api/store/plans')).json())")
    persisted = next(p for p in after["plans"] if p["id"] == "economic")
    check("plan price persisted after reload", int(persisted["price"]) == new_price, persisted)

    real = [p for p in problems if not expected(p[0], p[1])]
    check("no unexpected console/page errors", not [p for p in real if p[0] in ("console", "pageerror")], real[:5])
    check("no unexpected failed requests", not [p for p in real if p[0] == "requestfailed"], real[:5])
    check("no unexpected HTTP >= 400", not [p for p in real if str(p[0]).startswith("http")], real[:5])
    state = ctx.storage_state()

    # Mobile viewport: same session, no horizontal overflow on any page.
    mctx = browser.new_context(viewport=MOBILE, storage_state=state)
    mpage = mctx.new_page()
    mproblems = []
    attach(mproblems, mpage)
    mpage.goto(BASE + "/dashboard", wait_until="networkidle")
    mpage.wait_for_timeout(1800)
    for pg, title in PAGES:
        mpage.evaluate(f"document.querySelector('.nav-it[data-pg=\"{pg}\"]')?.click()")
        mpage.wait_for_timeout(700)
        overflow = mpage.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        check(f'mobile "{title}" has no horizontal overflow', overflow <= 1, f"overflow={overflow}px")
    mpage.screenshot(path=str(SHOTS / "mobile-dashboard.png"), full_page=True)
    check("no mobile page errors", not [p for p in mproblems if p[0] == "pageerror"], mproblems[:5])
    browser.close()

failed = [r for r in results if not r[1]]
print(f"\n{len(results) - len(failed)}/{len(results)} browser checks passed; screenshots: {SHOTS}")
if failed:
    sys.exit(1)
print("browser smoke: desktop=OK mobile=OK navigation=OK no-console-errors=OK new-controls=OK persistence=OK")
