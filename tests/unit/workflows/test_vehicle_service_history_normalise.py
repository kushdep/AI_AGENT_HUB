"""Step E1: one normaliser for every path, driven by each field's type, with a status per value."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from agent_hub.tools.context import ToolExecContext
from agent_hub.workflows.library.vehicle_service_history.assemble import assemble
from agent_hub.workflows.library.vehicle_service_history.models import ServiceLine, ServiceVisit, Vehicle
from agent_hub.workflows.library.vehicle_service_history.normalise import (
    E1Stats,
    FieldKind,
    date_order,
    kind_of,
    normalise,
    normalise_value,
    parse_date,
)
from agent_hub.workflows.library.vehicle_service_history.taxonomy import SERVICE_TYPES
from agent_hub.workflows.library.vehicle_service_history.tool import AssembleArgs, assemble_history
from unit.workflows.test_vehicle_service_history_assemble import doc

TODAY = date(2026, 1, 1)


def test_kinds_come_from_the_model_and_the_canonical_dictionary() -> None:
    assert kind_of(ServiceVisit, "service_date").kind == "date"  # canonical "Date (DATE)"
    assert kind_of(ServiceVisit, "next_service_due_date").kind == "date"
    assert kind_of(ServiceVisit, "odometer_reading").kind == "integer"  # the contract says int
    assert kind_of(ServiceLine, "part_unit_price").kind == "number"
    assert kind_of(Vehicle, "fuel_type") == FieldKind(
        "enum", ("PETROL", "DIESEL", "CNG", "HYBRID", "BEV", "PHEV")
    )  # canonical "Enum" + its "Allowed: [...]" rule
    assert kind_of(ServiceVisit, "service_type") == FieldKind("enum", SERVICE_TYPES)  # the template wins
    assert kind_of(Vehicle, "vin").kind == "vin" and kind_of(Vehicle, "make").kind == "text"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("29/04/2014", "2014-04-29"),
        ("29-04-2014", "2014-04-29"),
        ("29.04.14", "2014-04-29"),
        ("2014-05-05 00:00:00", "2014-05-05"),
        ("2024-01-02T10:00:00Z", "2024-01-02"),
        ("29/04/2014 10:30 AM", "2014-04-29"),
        ("29-Apr-2014", "2014-04-29"),
        ("29th April 2014", "2014-04-29"),
        ("Apr 29, 2014", "2014-04-29"),
        ("20140429", "2014-04-29"),
        ("45678", "2025-01-21"),  # an Excel serial number
        ("12345", None),  # a number outside 1990-2099 is not a date
        ("31/31/2024", None),
        ("soon", None),
        ("N/A", None),
    ],
)
def test_dates(raw: str, expected: str | None) -> None:
    assert parse_date(raw) == expected


def test_day_month_order_is_decided_per_document() -> None:
    assert date_order(["04/29/2014", "01/02/2014"]) == "mdy"  # 29 can only be a day
    assert date_order(["29/04/2014", "01/02/2014"]) == "dmy"
    assert date_order(["29/04/2014", "04/29/2014"]) == "dmy"  # mixed: day-first, as Indian exports write
    assert date_order(["01/02/2014"]) == "dmy"
    assert parse_date("01/02/2014", "mdy") == "2014-01-02" and parse_date("01/02/2014") == "2014-02-01"


@pytest.mark.parametrize(
    ("kind", "raw", "expected"),
    [
        ("number", "(500)", (-500.0, "ok")),
        ("number", "Rs. 1,080/-", (1080.0, "ok")),
        ("number", "₹ 2,500.00", (2500.0, "ok")),
        ("number", 7.5, (7.5, "ok")),
        ("number", "1e3", (None, "invalid")),
        ("number", "-", (None, "missing")),
        ("integer", "12,345 km", (12345, "ok")),
        ("integer", "12345.0", (12345, "ok")),
        ("text", "  N/A ", (None, "missing")),
    ],
)
def test_values_and_status(kind: Any, raw: Any, expected: tuple[Any, str]) -> None:
    assert normalise_value("x", FieldKind(kind), raw) == expected


def test_enums_and_aliases() -> None:
    fuel = kind_of(Vehicle, "fuel_type")
    assert normalise_value("fuel_type", fuel, "Diesel") == ("DIESEL", "ok")
    assert normalise_value("fuel_type", fuel, "Petrol + CNG") == ("CNG", "ok")
    assert normalise_value("fuel_type", fuel, "Electric") == ("BEV", "ok")
    assert normalise_value("fuel_type", fuel, "LPG") == (None, "invalid")
    found = normalise(
        Vehicle, {"vin": "wauz de8u1ey002099", "fuel_type": "LPG"}, ("vin", "fuel_type", "make")
    )
    assert found.values == {"vin": "WAUZDE8U1EY002099", "fuel_type": None, "make": None}
    assert found.status == {"vin": "ok", "fuel_type": "invalid", "make": "missing"}
    assert found.invalid == {"fuel_type": "LPG"}


def _messy() -> dict[str, Any]:
    """What a model reading an invoice may return: every value as the document writes it."""
    return {
        "vehicle": {"vin": "WAUZDE8U1EY002099", "fuel_type": "Diesel", "model_year": "2019.0"},
        "service_visits": [
            {
                "invoice_number": "INV-1",
                "service_date": "04/29/2024",  # month-first: the whole document is read month-first
                "delivery_date": "05/02/2024",
                "odometer_reading": "30,977 km",
                "discount_amount": "(500)",
                "total_invoice_amount": "Rs. 22,713/-",
                "next_service_due_date": "soon",
                "lines": [{"line_type": "part", "part_description": "Oil", "amount": "abc"}],
            }
        ],
    }


def test_assemble_reads_every_path_alike() -> None:
    stats = E1Stats()
    history = assemble([doc("bill.pdf")], [_messy()], today=TODAY, stats=stats)
    (visit,) = history.service_visits
    assert (visit.service_date, visit.delivery_date) == ("2024-04-29", "2024-05-02")
    assert (visit.odometer_reading, visit.discount_amount, visit.total_invoice_amount) == (
        30977,
        -500.0,
        22713.0,
    )
    assert history.vehicle.fuel_type == "DIESEL" and history.vehicle.model_year == 2019
    found = {(r.code, r.path) for r in history.review}
    assert ("DATE_UNREADABLE", "documents[0].service_visits[0].next_service_due_date") in found
    assert ("VALUE_UNREADABLE", "documents[0].service_visits[0].lines[0].amount") in found
    assert stats.date_orders == {"documents[0]": "mdy"}
    assert stats.invalid == {"visit.next_service_due_date": 1, "line.amount": 1}
    assert stats.rewritten["visit.service_date"] == 1 and stats.rewritten["vehicle.fuel_type"] == 1


async def test_assemble_history_reports_e1() -> None:
    ctx = ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1")
    await assemble_history(AssembleArgs(documents=[doc("bill.pdf")], extractions=[_messy()]), ctx)
    details = ctx.audit_details
    assert details["date_orders"] == {"documents[0]": "mdy"}
    assert details["values_unreadable"] == {"visit.next_service_due_date": 1, "line.amount": 1}
    assert details["fields_normalised"] > 0 and details["values_rewritten"]["visit.odometer_reading"] == 1
