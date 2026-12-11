"""Persistent subscription-plan catalogue shared by the web panel and the bot.

This module is the single source of truth for plan name, price, duration,
quota, description, limits and enabled state. Both the FastAPI admin endpoints
(``main.py``) and the Telegram sales bot (``telegram_bot.py``) import *this*
module, so a change made in either interface is visible in the other
immediately and survives a restart.

The catalogue is stored as its own small JSON document with an atomic replace
and one rotating backup. It is deliberately independent from the Telegram
store document: the bot can be disabled while the web panel still manages
prices, and a corrupt Telegram store can never destroy the price list.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
from pathlib import Path
from typing import Any

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
PLANS_FILE = DATA_DIR / "store_plans.json"
PLANS_BACKUP = DATA_DIR / "store_plans.json.bak"

PLAN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
MAX_PLANS = 64

DEFAULT_PLANS: list[dict] = [
    {"id": "economic", "name": "اقتصادی", "quota_bytes": 10 * 1024 ** 3, "quota_label": "10 GB", "days": 25, "price": 80_000, "trial": False, "active": True, "description": "", "ip_limit": 0},
    {"id": "standard", "name": "استاندارد", "quota_bytes": 20 * 1024 ** 3, "quota_label": "20 GB", "days": 30, "price": 100_000, "trial": False, "active": True, "description": "", "ip_limit": 0},
    {"id": "trial", "name": "تستی", "quota_bytes": 150 * 1024 ** 2, "quota_label": "150 MB", "days": 1, "price": 0, "trial": True, "active": True, "description": "", "ip_limit": 0},
]

_lock = asyncio.Lock()
_plans: list[dict] = copy.deepcopy(DEFAULT_PLANS)
_loaded = False


class PlanError(ValueError):
    """An operator-facing plan validation error."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _fmt_bytes(value: int) -> str:
    size = float(max(0, int(value)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:g} {unit}"
        size /= 1024
    return f"{size:g} TB"


def _as_int(value: Any, *, field: str, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise PlanError(f"{field} must be an integer") from exc
    if not minimum <= number <= maximum:
        raise PlanError(f"{field} must be {minimum}..{maximum}")
    return number


def normalize_plan(raw: object, *, existing_ids: set[str] | None = None, original_id: str = "") -> dict:
    """Validate one plan and return its canonical stored form."""
    if not isinstance(raw, dict):
        raise PlanError("plan must be an object")
    plan_id = str(raw.get("id") or "").strip().lower()
    if not PLAN_ID_RE.fullmatch(plan_id):
        raise PlanError("plan id must be 2-32 lowercase letters, digits, '-' or '_'")
    if plan_id != original_id and existing_ids and plan_id in existing_ids:
        raise PlanError(f"plan id '{plan_id}' already exists")
    name = str(raw.get("name") or "").strip()
    if not 1 <= len(name) <= 60:
        raise PlanError("plan name must be 1-60 characters")
    quota_bytes = _as_int(raw.get("quota_bytes", 0), field="quota_bytes", minimum=0, maximum=10 ** 15)
    quota_label = str(raw.get("quota_label") or "").strip()[:24] or _fmt_bytes(quota_bytes)
    days = _as_int(raw.get("days", 30), field="days", minimum=1, maximum=3650)
    price = _as_int(raw.get("price", 0), field="price", minimum=0, maximum=10 ** 12)
    ip_limit = _as_int(raw.get("ip_limit", 0), field="ip_limit", minimum=0, maximum=1000)
    description = str(raw.get("description") or "").strip()[:160]
    return {
        "id": plan_id,
        "name": name,
        "quota_bytes": quota_bytes,
        "quota_label": quota_label,
        "days": days,
        "price": price,
        "trial": bool(raw.get("trial", False)),
        "active": bool(raw.get("active", True)),
        "description": description,
        "ip_limit": ip_limit,
    }


def _read_document(path: Path) -> list[dict]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries = raw.get("plans") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        raise ValueError("plans document is not a list")
    result: list[dict] = []
    seen: set[str] = set()
    for item in entries[:MAX_PLANS]:
        plan = normalize_plan(item, existing_ids=seen)
        seen.add(plan["id"])
        result.append(plan)
    return result


def load_plans() -> list[dict]:
    """Load the catalogue from disk, falling back to a backup then defaults."""
    global _plans, _loaded
    if _loaded:
        return copy.deepcopy(_plans)
    for path in (PLANS_FILE, PLANS_BACKUP):
        try:
            if not path.exists():
                continue
            plans = _read_document(path)
            if plans:
                _plans = plans
                _loaded = True
                return copy.deepcopy(_plans)
        except Exception:
            continue
    _plans = copy.deepcopy(DEFAULT_PLANS)
    _loaded = True
    return copy.deepcopy(_plans)


def _write_sync(plans: list[dict]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if PLANS_FILE.exists():
        try:
            PLANS_FILE.replace(PLANS_BACKUP)
        except OSError:
            pass
    tmp = PLANS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 1, "plans": plans}, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(PLANS_FILE)


async def _persist(plans: list[dict]) -> None:
    await asyncio.to_thread(_write_sync, plans)


def plans() -> list[dict]:
    """Current catalogue (a copy; callers can never mutate the source)."""
    if not _loaded:
        load_plans()
    return copy.deepcopy(_plans)


def active_plans() -> list[dict]:
    return [plan for plan in plans() if plan.get("active", True)]


def get_plan(plan_id: object) -> dict | None:
    key = str(plan_id or "")
    for plan in plans():
        if plan["id"] == key:
            return plan
    return None


async def upsert_plan(raw: object, *, original_id: str = "") -> dict:
    """Create a plan, or replace ``original_id`` with the validated values."""
    global _plans
    async with _lock:
        if not _loaded:
            load_plans()
        existing = {plan["id"] for plan in _plans if plan["id"] != original_id}
        plan = normalize_plan(raw, existing_ids=existing, original_id=original_id)
        # Replace in place so editing a plan never reorders the catalogue.
        known_ids = {item["id"] for item in _plans}
        candidate = [plan if item["id"] == original_id else item for item in _plans]
        if original_id not in known_ids:
            if len(candidate) >= MAX_PLANS:
                raise PlanError(f"at most {MAX_PLANS} plans are supported")
            candidate.append(plan)
        if not any(item.get("active", True) for item in candidate):
            raise PlanError("at least one plan must remain active")
        await _persist(candidate)
        _plans = candidate
        return copy.deepcopy(plan)


async def set_active(plan_id: str, active: bool) -> dict:
    plan = get_plan(plan_id)
    if plan is None:
        raise PlanError("plan not found")
    plan["active"] = bool(active)
    if not active and not any(p.get("active", True) for p in plans() if p["id"] != plan_id):
        raise PlanError("at least one plan must remain active")
    return await upsert_plan(plan, original_id=plan_id)


async def delete_plan(plan_id: str) -> dict:
    """Remove one plan. Existing orders keep their own copy of the plan."""
    global _plans
    async with _lock:
        if not _loaded:
            load_plans()
        target = next((p for p in _plans if p["id"] == plan_id), None)
        if target is None:
            raise PlanError("plan not found")
        remaining = [p for p in _plans if p["id"] != plan_id]
        if not remaining:
            raise PlanError("cannot delete the last plan")
        if target.get("active", True) and not any(p.get("active", True) for p in remaining):
            raise PlanError("cannot delete the last active plan")
        await _persist(remaining)
        _plans = remaining
        return copy.deepcopy(target)
