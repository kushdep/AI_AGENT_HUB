"""Step D5a: PDF tables read by code (pdf_tables), how the split and regroup use them, and the cell clean-up
(normalise) and repair guards (recheck) that came with it. All values are made up."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from agent_hub.documents.docling import parse_response, tables_as_rows
from agent_hub.workflows.library.vehicle_service_history import pdf_tables
from agent_hub.workflows.library.vehicle_service_history.formats import load_profiles
from agent_hub.workflows.library.vehicle_service_history.normalise import identifier, parse_date
from agent_hub.workflows.library.vehicle_service_history.pieces import regroup
from agent_hub.workflows.library.vehicle_service_history.repair import recheck
from agent_hub.workflows.library.vehicle_service_history.tool import split_documents

HEADER = ["S.no", "Job No", "Job Dt", "Kms", "Total Amt", "Lab/Part", "Description", "Qty"]


def _table(rows: list[list[str]], left: float = 0.0, page: int = 1, width: float = 50.0) -> dict[str, Any]:
    """A DoclingDocument JSON table: one cell per value, columns ``width`` points wide from ``left``."""
    cells = [
        {
            "text": text,
            "start_row_offset_idx": r,
            "end_row_offset_idx": r + 1,
            "start_col_offset_idx": c,
            "end_col_offset_idx": c + 1,
            "bbox": {
                "l": left + c * width,
                "r": left + (c + 1) * width - 2,
                "t": 10.0 * r,
                "b": 10.0 * r + 8,
            },
        }
        for r, row in enumerate(rows)
        for c, text in enumerate(row)
    ]
    data = {"table_cells": cells, "num_rows": len(rows), "num_cols": max(len(r) for r in rows)}
    return {"data": data, "prov": [{"page_no": page}]}


def _rows(*tables: dict[str, Any]) -> list[dict[str, Any]]:
    return tables_as_rows({"tables": list(tables)})


def test_tables_as_rows_keeps_cells_pages_and_column_positions() -> None:
    body = {"status": "success", "document": {"md_content": "x", "json_content": {"tables": [_table(
        [HEADER, ["1", "RODL8  B26000 627", "14/06/20 25 09:20", "8861", "0.00", "P", "OIL FILTER", "1"]],
        page=2,
    )]}}}  # fmt: skip
    conversion = parse_response(body)
    (table,) = conversion.table_rows
    assert table["page"] == 2 and table["rows"][0] == HEADER
    assert table["rows"][1][1] == "RODL8 B26000 627"  # wrapped lines joined by one space
    assert table["columns"][0] == [0.0, 48.0] and len(table["columns"]) == len(HEADER)
    assert conversion.tables == 1


def test_cell_clean_up_joins_wrapped_identifiers_and_years() -> None:
    assert identifier("RODL8 B26000 627") == "RODL8B26000627"
    assert identifier("00635A201900585 04/0") == "00635A201900585"  # a date run in from the next column
    assert parse_date("14/06/20 25 09: 20:04") == "2025-06-14"
    assert parse_date("04/03/2020 KIFS Motors") == "2020-03-04"
    assert parse_date("14/06/20 23:10") == "2020-06-14"  # a time, not a wrapped year
    assert parse_date("2014-04-29 10:00:00") == "2014-04-29"
    assert identifier("INV1234567890A INV1234567890B") == "INV1234567890A INV1234567890B"  # two numbers
    assert identifier("INV 12A 3456 789") == "INV12A3456789"  # the model's spaced number
    assert identifier("system 4 wheels bleeding Check F00643E20240411") == "F00643E20240411"
    assert identifier("DD0 - 2000KM FREE INSPECTION") == "DD0 - 2000KM FREE INSPECTION"  # a sentence


def test_line_rows_read_by_code_and_continued_across_pages() -> None:
    page1 = _table([
        HEADER,
        ["1", "RO-1001", "02/01/2025", "1200", "900", "P", "OIL FILTER", "1"],
        ["", "", "", "", "", "L", "OIL CHANGE", "1"],  # a line row: continues RO-1001
        ["", "Billing Remarks", "No Remarks", "", "", "", "", ""],  # a sub-block: left out
    ])  # fmt: skip
    # Page 2 has no header and its columns are split differently, but sit at the same positions.
    page2 = _table([["2", "RO-1002", "05/06/2025", "9800", "450", "L", "WHEEL ALIGNMENT", "1"]], page=2)
    found = pdf_tables.read(_rows(page1, page2))
    assert (found.path, found.visits, found.lines, found.stacked) == ("table", 2, 3, False)
    visits = (found.extraction or {})["service_visits"]
    assert [v["repair_order_number"] for v in visits] == ["RO-1001", "RO-1002"]
    assert [len(v["lines"]) for v in visits] == [2, 1]


def test_stacked_lines_and_missing_visits_keep_only_the_visit_facts() -> None:
    stacked = _table(
        [HEADER, ["1", "ROPUM A220040 76", "11/01/20 22 10:00", "2841", "0.00", "L L P", "A B C", "1 1 1"]]
    )
    found = pdf_tables.read(_rows(stacked))
    assert (found.path, found.stacked) == ("cells", True)
    assert found.facts == [
        {
            "repair_order_number": "ROPUM A220040 76",
            "service_date": "11/01/20 22 10:00",
            "odometer_reading": "2841",
            "total_invoice_amount": 0.0,
        }
    ]
    lined = _table([HEADER, ["1", "RO-1", "02/01/2025", "1200", "900", "P", "OIL FILTER", "1"]])
    # The split's summary lists a visit the table does not have: the model still reads the document.
    assert pdf_tables.read(_rows(lined), expected=["RO-1", "RO-2"]).path == "cells"
    assert pdf_tables.read(_rows(_table([["Label", "Value"], ["Customer", "x"]]))).path == "model"
    # A km cell run into the next column: only a leading plain number is km.
    assert [
        pdf_tables._checked({"odometer_reading": v})["odometer_reading"] for v in ("2630 1FI", "1FS")
    ] == [
        "2630",
        None,
    ]


async def test_split_skips_pieces_for_a_document_read_from_its_tables() -> None:
    table = _table([HEADER, ["1", "RO-1001", "02/01/2025", "1200", "900", "P", "OIL FILTER", "1"]])
    files = {
        "fil_md": b"--- page 1 ---\nService history report\n| S.no | Job No |\n",
        "fil_tables": json.dumps(_rows(table)).encode(),
    }

    async def read(file_id: str) -> bytes | None:
        return files.get(file_id)

    async def save(name: str, text: str) -> str:
        files[f"fil_{len(files)}"] = text.encode()
        return f"fil_{len(files) - 1}"

    parsed = {
        "document": "r.pdf",
        "status": "success",
        "markdown_file_id": "fil_md",
        "tables_file_id": "fil_tables",
    }
    result = await split_documents([parsed], [], None, load_profiles(), read, save)
    (doc,) = result.documents
    assert (doc.status, doc.read_by, doc.table_visits, doc.table_lines) == ("table", "table", 1, 1)
    assert result.pieces == [] and len(result.headers) == 1  # the vehicle step still reads the header
    stored = json.loads(files[str(doc.extraction_file_id)])
    out, _ = regroup(result.model_dump(), [{"vehicle": {"vin": "MA1TEST0000000001"}}], [], {0: stored})
    assert out[0] is not None
    assert out[0]["vehicle"]["vin"] == "MA1TEST0000000001"
    assert out[0]["service_visits"][0]["repair_order_number"] == "RO-1001"
    # B11: the same page re-read by the vision model (a poor OCR read): its tables are not read by code.
    vision = ["=== r.pdf page 1 (vision) ===\n| Job No | Date |\n| RO-1001 | 02/01/2025 |"]
    result = await split_documents([parsed], vision, None, load_profiles(), read, save)
    assert (result.documents[0].read_by, result.documents[0].table_reason) == (
        "model",
        "no service-history table",
    )


def test_overlay_puts_table_values_over_the_models_and_drops_false_ros() -> None:
    split = {
        "documents": [
            {
                "document_index": 0,
                "document": "r.pdf",
                "status": "split",
                "read_by": "cells",
                "facts": [
                    {
                        "repair_order_number": "ROPUM A220040 76",
                        "service_date": "11/01/20 22 10:00",
                        "odometer_reading": "2841",
                    },
                    {"repair_order_number": "RO-9", "service_date": "02/02/2023", "odometer_reading": "3000"},
                ],
            }
        ],
        "headers": [{"document_index": 0}],
        "pieces": [{"document_index": 0, "kind": "visit", "n": 1, "part": 1}],
    }
    vehicle = {"vehicle": {}, "extras": [{"name": "Customer ID", "value": "C220731314"}]}
    model = {
        "service_visits": [
            {"repair_order_number": "ROPUMA22004076", "service_date": "2020-01-11", "lines": [{}]}
        ]
    }
    out, _ = regroup(split, [vehicle], [model])
    visits = (out[0] or {})["service_visits"]
    assert visits[0]["service_date"] == "11/01/20 22 10:00" and visits[0]["odometer_reading"] == "2841"
    assert visits[1]["repair_order_number"] == "RO-9" and visits[1]["lines"] == []  # a visit the model missed
    # The model put the RO in the invoice field and misread the year (matched by the RO); another visit has a
    # garbled RO, the wrong year and its km as the invoice number (matched by its km, the invoice dropped).
    model = {"service_visits": [
        {"repair_order_number": "11", "invoice_number": "RO-9", "service_date": "2020-02-02", "lines": [{}]},
        {"repair_order_number": "DD0 - FREE INSPECTION", "invoice_number": "2841",
         "service_date": "2020-01-11", "odometer_reading": "2841", "lines": [{}]},
    ]}  # fmt: skip
    out, _ = regroup(split, [vehicle], [model])
    visits = (out[0] or {})["service_visits"]
    assert [(v["repair_order_number"], v["service_date"]) for v in visits] == [
        ("RO-9", "02/02/2023"),
        ("ROPUM A220040 76", "11/01/20 22 10:00"),
    ]
    assert visits[1]["invoice_number"] is None
    # A failed visit call: only the split's RO and total. Matched by the total, not added twice.
    failed = {"service_visits": [{"repair_order_number": "F-77", "total_invoice_amount": 512.5, "lines": []}]}
    facts = [{"invoice_number": "INV-0018", "service_date": "04/04/2023", "total_invoice_amount": "512.50"}]
    one = split | {"documents": [split["documents"][0] | {"facts": facts}]}
    out, _ = regroup(one, [vehicle], [failed])
    assert [(v["repair_order_number"], v["invoice_number"]) for v in (out[0] or {})["service_visits"]] == [
        ("F-77", "INV-0018")
    ]
    # More model visits than table rows: a row on a date the model has no visit for is still added.
    many = {"service_visits": [{"repair_order_number": f"RO-{n}00", "lines": [{}]} for n in range(3)]}
    out, _ = regroup(split, [vehicle], [many])
    assert [v["repair_order_number"] for v in (out[0] or {})["service_visits"]][-2:] == [
        "ROPUM A220040 76",
        "RO-9",
    ]
    out, _ = regroup(
        split | {"documents": [split["documents"][0] | {"facts": []}]},
        [vehicle],
        [{"service_visits": [{"invoice_number": "53473 F0064D2023", "odometer_reading": 53473}]}],
    )
    assert (out[0] or {})["service_visits"][0]["invoice_number"] == "F0064D2023"  # km run into the invoice
    for bad in ("Visit 5", "C220731314"):
        out, _ = regroup(split | {"documents": [split["documents"][0] | {"facts": []}]}, [vehicle],
                         [{"service_visits": [{"repair_order_number": bad}]}])  # fmt: skip
        assert (out[0] or {})["service_visits"][0]["repair_order_number"] is None


def test_repair_refuses_zero_for_an_empty_amount_and_copies_of_another_visit() -> None:
    fields = [
        {"path": "documents[0].service_visits[0].total_invoice_amount", "section": "visit",
         "field": "total_invoice_amount", "code": "MISSING_FIELD"},
        {"path": "documents[0].service_visits[0].odometer_reading", "section": "visit",
         "field": "odometer_reading", "code": "MISSING_FIELD"},
        {"path": "documents[0].service_visits[0].service_date", "section": "visit",
         "field": "service_date", "code": "MISSING_FIELD"},
    ]  # fmt: skip
    answer = {"fixes": [
        {"path": fields[0]["path"], "value": "0"},
        {"path": fields[1]["path"], "value": "2630"},
        {"path": fields[2]["path"], "value": "2025-06-14"},
    ]}  # fmt: skip
    as_read = [{"service_visits": [{"lines": []}, {"odometer_reading": 2630, "service_date": "2025-08-11"}]}]
    out = recheck([{"fields": fields}], [answer], date(2026, 1, 1), as_read)
    assert out.rejected == {
        fields[0]["path"]: "zero for an empty value",
        fields[1]["path"]: "same as another visit",
    }
    assert out.fixes == {fields[2]["path"]: "2025-06-14"}


def test_b5_a_table_without_a_header_is_named_from_its_cells() -> None:
    from agent_hub.workflows.library.vehicle_service_history.pdf_tables import guess_header, read

    rows = [
        [str(n), "E1401", "Dealer", f"R2022000{n}9", f"0{n}/01/2022", "MALAM51BLEM551871", f"{n}5,102",
         "Paid Service", "WB02AF1382"]
        for n in range(1, 5)
    ]  # fmt: skip
    assert guess_header(rows) == [
        "", "", "", "RO Number", "Service Date", "VIN", "Odometer", "", "Registration Number"
    ]  # fmt: skip
    found = read([{"name": "table 1", "page": 1, "rows": rows, "columns": []}])
    assert (found.path, found.visits) == ("cells", 4)
    assert found.facts[0]["repair_order_number"] == "R202200019"
    assert guess_header([["Oil filter", "1", "400"], ["Washing", "1", "300"]]) is None  # no RO, no date
