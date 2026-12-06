"""Opt-in checks of the service-history database against a real replica set (set HUB_TEST_MONGO_URL)."""

from __future__ import annotations

import os
import secrets
from typing import Any

import pytest

from agent_hub.store.db import MongoDatabase
from agent_hub.store.migrate import ensure_service_history
from agent_hub.store.service_history import NoVehicleId, ServiceHistoryStore

pytestmark = pytest.mark.skipif(not os.getenv("HUB_TEST_MONGO_URL"), reason="requires HUB_TEST_MONGO_URL")
VIN = "WAUZDE8U1EY002099"


@pytest.fixture
async def store() -> Any:
    url = os.environ["HUB_TEST_MONGO_URL"]
    name = "vsh_test_" + secrets.token_hex(4)
    db = MongoDatabase(url, database="hub_test_unused", platform_url=url, pool_size=4)
    await ensure_service_history(db, name)
    try:
        yield ServiceHistoryStore(db, name), db, name
    finally:
        await db.client.drop_database(name)
        await db.close()


def visit(ro: str, amount: float, **extra: Any) -> dict[str, Any]:
    return {
        "event_key": f"30505|RO:{ro}",
        "repair_order_number": ro,
        "service_date": "2024-01-02",
        "odometer_reading": 1000,
        "service_type": "Regular Service",
        "total_invoice_amount": amount,
        "lines": [
            {
                "component": "Oil Filter",
                "action": "Replaced",
                "line_type": "part",
                "source": {"document": "a.xlsx"},
            }
        ],
        "source": [{"document": "a.xlsx", "page": None}],
        **extra,
    }


async def test_save_is_idempotent_per_visit_and_tenant_scoped(store: Any) -> None:
    sh, _db, _name = store
    doc = [{"file_name": "a.xlsx", "status": "stored", "review": []}]
    first = await sh.save("t1", {"vin": VIN, "make": "Audi"}, [visit("1", 100)], doc)
    again = await sh.save(
        "t1", {"vin": VIN, "model": "Q3"}, [visit("1", 120), visit("2", 50, service_type="Tune-up")], doc
    )
    assert again["vehicle_id"] == first["vehicle_id"] and again["visit_ids"][0] == first["visit_ids"][0]
    assert any("Tune-up" in d for d in again["dropped"])
    visits = await sh.visits("t1", first["vehicle_id"])
    assert [v["total_invoice_amount"] for v in visits] == [120, 50]
    assert visits[0]["service_date"] == "2024-01-02" and visits[0]["sources"][0]["document_name"] == "a.xlsx"
    vehicle = await sh.vehicle("t1", first["vehicle_id"])
    assert (vehicle["make"], vehicle["model"]) == ("Audi", "Q3")  # the second file did not blank the make
    assert await sh.vehicle("t2", first["vehicle_id"]) is None
    assert await sh.visits("t2", first["vehicle_id"]) == []
    with pytest.raises(NoVehicleId):
        await sh.save("t1", {"vin": "bad"}, [], doc)


async def test_reports_get_sequential_ids_and_stay_with_their_tenant(store: Any) -> None:
    sh, db, name = store
    saved = await sh.save("t1", {"registration_number": "MH12AB1234"}, [visit("1", 100)], [])
    body = {
        "vehicle_id": saved["vehicle_id"],
        "visit_ids": saved["visit_ids"],
        "rule_version": "SHMS-1.1",
        "metrics": {"DM-001": {"rule": "DM-001", "value": 1, "status": "ok"}},
        "cutoff": "2026-12-01",
    }
    one, two = await sh.add_report("t1", body), await sh.add_report("t1", body)
    assert one[:4] == "VHP-" and int(two[-3:]) == int(one[-3:]) + 1
    report = await sh.report("t1", one)
    assert report["metrics"]["DM-001"]["value"] == 1 and report["cutoff"] == "2026-12-01"
    assert await sh.report("t2", one) is None
    assert not [c for c in await ensure_service_history(db, name) if c.startswith(("collection", "index"))]
