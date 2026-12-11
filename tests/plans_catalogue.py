#!/usr/bin/env python3
"""Persistent plan catalogue: validation, atomic persistence, backup recovery."""
import asyncio, importlib, json, os, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="lumen-plans-")
os.environ["DATA_DIR"] = TMP
import store_plans

async def run():
    plans = store_plans.load_plans()
    assert [p["id"] for p in plans] == ["economic", "standard", "trial"]
    updated = await store_plans.upsert_plan({**store_plans.get_plan("economic"), "price": 135_000, "days": 31}, original_id="economic")
    assert updated["price"] == 135_000 and updated["days"] == 31
    assert json.loads((Path(TMP) / "store_plans.json").read_text(encoding="utf-8"))["plans"][0]["price"] == 135_000

    for bad in (
        {**updated, "id": "standard"},                      # duplicate id
        {**updated, "id": "Bad ID"},                        # invalid id
        {**updated, "name": ""},                            # empty name
        {**updated, "days": 0},                             # invalid duration
        {**updated, "price": -1},                          # invalid price
    ):
        try:
            await store_plans.upsert_plan(bad)
            raise AssertionError(f"accepted {bad}")
        except store_plans.PlanError:
            pass
    assert store_plans.get_plan("economic")["price"] == 135_000

    # State survives a simulated process restart.
    importlib.reload(store_plans)
    assert store_plans.get_plan("economic")["price"] == 135_000

    # Deleting the last active plan is refused; existing entries can be removed.
    await store_plans.set_active("trial", False)
    await store_plans.set_active("standard", False)
    try:
        await store_plans.delete_plan("economic")
        raise AssertionError("deleted the last active plan")
    except store_plans.PlanError:
        pass
    await store_plans.delete_plan("trial")
    assert store_plans.get_plan("trial") is None

    # A corrupt primary document recovers from the rotated backup, never empty.
    importlib.reload(store_plans)
    (Path(TMP) / "store_plans.json").write_text("{not json", encoding="utf-8")
    importlib.reload(store_plans)
    recovered = store_plans.plans()
    assert recovered and recovered[0]["id"] == "economic", recovered
    print("plans: defaults=OK update=OK persist=OK restart=OK duplicate=rejected invalid=rejected delete-guard=OK backup-recovery=OK")

asyncio.run(run())
