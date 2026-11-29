"""Step P0: splitting document text into visits (split.py). All text is made up in each format's shape."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from agent_hub.workflows.library.vehicle_service_history.formats import (
    DocumentLayout,
    FormatProfile,
    load_profiles,
)
from agent_hub.workflows.library.vehicle_service_history.split import (
    detect_document,
    split_visits,
    squeeze,
)

SUMMARY = FormatProfile(
    id="sumco_pdf_v1",
    brand="Sumco",
    signature=("Date of Job Card", "RO Number", "KM Reading", "Date of Complaint", "Labor Code"),
    document=DocumentLayout(summary_key=("RO Number",), summary_with=("Date of Complaint",)),
)
ROWS = FormatProfile(
    id="rowco_pdf_v1",
    brand="Rowco",
    signature=("SH #", "Service Date", "Servicing Dealer", "Kms"),
    document=DocumentLayout(visit_start=(r"^\|\s*SH #",)),
)
KEYED = FormatProfile(
    id="keyco_pdf_v1",
    brand="Keyco",
    signature=("Sl. No.", "RO Number", "RO Date"),
    document=DocumentLayout(visit_start=(r"^\|.*?\b\d{1,3}\s*\|?\s*(?P<key>K\d{6})\b",)),
)

SUMMARY_TEXT = """--- page 1 ---
## Vehicle details
VIN : ZZZ00000000000001

| Date of Job Card | Date of Complaint | RO Number | KM Reading |
|---|---|---|---|
| 01/01/2024 | 01/01/2024 | RO-A/001 | 1000 |
| 01/02/2024 | 30/01/2024 | RO-A/002 | 2000 |
| 01/03/2024 | 01/03/2024 | RO-A/003 | 3000 |

| 1 Date of Job | RO Number | KM Reading |
|---|---|---|
| 01/01/2024 | RO-A/001 | 1000 |

| S. No. | Labor Code | Labor Description |
|---|---|---|
| 1 | L1 | Wash, polish |

--- page 2 ---
2
Date of Job Card RO Number KM Reading
01/02/2024
RO-A/002
| S. No. | Labor Code | Labor Description |
|---|---|---|
| 1 | L2 | Oil change |

| 3 Date of Job | RO Number | KM Reading |
|---|---|---|
| 01/03/2024 | RO-A/003 | 3000 |
| S. No. | Labor Code | Labor Description |
"""

ROWS_TEXT = """--- page 1 ---
## Service History
| Chassis # | Model |
|---|---|
| ZZZ1 | Alpha |

| SH # | Service Date | Kms |
|---|---|---|
| SH-1 | 01/01/2024 | 100 |

Jobs (Job code, Job Description)
J1, first free service, FREE-1-CITY

| SH # | Service Date | Kms |
|---|---|---|
| SH-2 | 01/02/2024 | 200 |

Parts (Part#, Description, Quantity)
P1, oil filter, 1
"""


def visits(split):  # type: ignore[no-untyped-def]
    return [p for p in split.pieces if p.kind == "visit"]


def test_squeeze_removes_table_padding() -> None:
    assert (
        squeeze("| a      | b   |\n|--------|-----|\ntext   with  gaps")
        == "| a | b |\n|---|---|\ntext with gaps"
    )


def test_detect_document_by_signature_labels() -> None:
    profiles = [SUMMARY, ROWS, KEYED]
    found = detect_document(SUMMARY_TEXT, profiles)
    assert (found.profile, found.score) == ("sumco_pdf_v1", 1.0)
    assert detect_document("nothing known here", profiles).profile is None
    # Close scores of two brands: unknown without a hint, the hinted brand with one.
    tie = "SH # Service Date Servicing Dealer Kms Sl. No. RO Number RO Date"
    assert detect_document(tie, [ROWS, KEYED]).profile is None
    assert detect_document(tie, [ROWS, KEYED], hint="Rowco").profile == "rowco_pdf_v1"


def test_summary_keys_start_visits_and_take_their_label_lines() -> None:
    split = split_visits(SUMMARY_TEXT, SUMMARY)
    assert split.mode == "summary"
    assert split.expected == ["RO-A/001", "RO-A/002", "RO-A/003"]
    assert split.missing == []
    header = split.pieces[0]
    assert header.kind == "header" and "VIN" in header.text and "RO-A/003 | 3000" in header.text
    found = visits(split)
    assert [p.key for p in found] == ["RO-A/001", "RO-A/002", "RO-A/003"]
    assert found[0].text.startswith("| 1 Date of Job")  # the table holding the key, from its header
    assert "Wash, polish" in found[0].text
    # Visit 2 is printed as loose lines: the label lines above its RO number come with it.
    assert found[1].text.startswith("--- page 2 ---\n2\nDate of Job Card")
    assert "01/02/2024" in found[1].text and "Oil change" in found[1].text
    assert found[1].pages == [2]
    assert "Oil change" not in found[2].text


def test_summary_reports_keys_never_found() -> None:
    text = SUMMARY_TEXT.replace(
        "| 3 Date of Job | RO Number | KM Reading |\n|---|---|---|\n| 01/03/2024 | RO-A/003 | 3000 |\n", ""
    )
    split = split_visits(text, SUMMARY)
    assert split.missing == ["RO-A/003"]
    assert split.visits == 2


def test_summary_runs_over_two_tables_and_ignores_detail_tables() -> None:
    profile = SUMMARY.model_copy(
        update={"document": DocumentLayout(summary_key=("RO Num.",), summary_with=("Visit num.",))}
    )
    text = (
        "| Summary - Visit num. | Summary - RO Num. |\n|---|---|\n| 2 | X0000002 |\n\n--- page 2 ---\n"
        "| Visit num. | RO Num. |\n|---|---|\n| 1 | X0000001 |\n\n"
        "| RO Num | Job |\n|---|---|\n| X0000002 | wash |\n| X0000002 | oil |\n| X0000001 | brakes |\n"
    )
    split = split_visits(text, profile)
    assert split.expected == ["X0000002", "X0000001"]
    first, second = visits(split)
    assert first.key == "X0000002" and "oil" in first.text and "brakes" not in first.text
    # Visit 2 starts mid-table: the table's header row is repeated so its columns stay readable.
    assert second.text.startswith("| RO Num | Job |\n|---|---|\n| X0000001 | brakes |")


def test_patterns_start_visits() -> None:
    split = split_visits(ROWS_TEXT, ROWS)
    assert split.mode == "patterns"
    first, second = visits(split)
    assert first.text.startswith("| SH # |") and "FREE-1-CITY" in first.text and "SH-2" not in first.text
    assert second.text.startswith("| SH # |") and "oil filter" in second.text
    assert "Chassis" in split.pieces[0].text


def test_a_key_printed_again_is_the_same_visit() -> None:
    text = (
        "| Sl. No. | RO Number | RO Date |\n|---|---|---|\n| 1 | K000001 | 01/01/2024 |\nwash\n"
        "--- page 2 ---\n| 1 | K000001 | 01/01/2024 |\noil\n"
        "| 2 K000002 | 01/02/2024 |\nbrakes\n"
    )
    split = split_visits(text, KEYED)
    assert [p.key for p in visits(split)] == ["K000001", "K000002"]
    assert "oil" in visits(split)[0].text


def test_unknown_format_falls_back_to_overlapping_windows() -> None:
    text = "\n".join(f"line {i} " + "x" * 90 for i in range(200))
    split = split_visits(text, None)
    assert split.mode == "windows" and split.visits == 0
    assert all(len(p.text) <= 6000 for p in split.pieces)
    joined = "\n".join(p.text for p in split.pieces)
    assert all(f"line {i} " in joined for i in range(200))
    first, second = split.pieces[:2]
    assert first.text.split("\n")[-1] in second.text  # overlap


def test_a_long_visit_is_cut_into_parts_without_losing_text() -> None:
    rows = "\n".join(f"| SH-1 | part {i} | " + "y" * 60 + " |" for i in range(300))
    giant = "| " + " | ".join(f"cell {i}" for i in range(2000)) + " |"
    text = f"| SH # | Part | Note |\n|---|---|---|\n{rows}\n{giant}\n"
    split = split_visits(text, ROWS, max_chars=4000)
    parts = visits(split)
    assert len(parts) > 2 and {p.n for p in parts} == {1}
    assert [p.part for p in parts] == list(range(1, len(parts) + 1))
    assert all(len(p.text) <= 4000 for p in parts)
    assert all(p.text.startswith("| SH # | Part | Note |") for p in parts)  # every part keeps the columns
    joined = "\n".join(p.text for p in parts)
    assert all(f"part {i} |" in joined for i in range(300))
    assert all(f"cell {i} " in joined for i in range(2000))


def test_document_layout_checks_its_patterns() -> None:
    with pytest.raises(ValidationError, match="not a regular expression"):
        DocumentLayout(visit_start=("(unclosed",))


def test_packaged_pdf_profiles_have_layouts() -> None:
    profiles = {p.id: p for p in load_profiles()}
    for pid in (
        "byd_pdf_v1",
        "mg_pdf_v1",
        "tata_pdf_v1",
        "isuzu_raw_v1",
        "mahindra_pdf_v1",
        "nissan_datsun_pdf_v1",
        "renault_pdf_v1",
        "volvo_pdf_v1",
    ):
        layout = profiles[pid].document
        assert layout is not None and (layout.summary_key or layout.visit_start), pid


def test_a_visit_with_many_lines_is_cut_by_rows() -> None:
    rows = "\n".join(f"| SH-1 | part {i} | 1 |" for i in range(30))
    text = f"| SH # | Part | Qty |\n|---|---|---|\n{rows}\n"
    parts = visits(split_visits(text, ROWS))
    # Short in characters, but 30 lines answer too long for one call: parts of at most 14 rows each.
    assert [p.part for p in parts] == [1, 2, 3]
    body = [[line for line in p.text.split("\n")[2:] if line.startswith("| SH-1")] for p in parts]
    assert [len(b) for b in body] == [13, 14, 3]  # the first part's 14 rows include the header row
    assert all(p.text.startswith("| SH # | Part | Qty |\n|---|---|---|") for p in parts)


def test_p4_summary_rows_give_visit_facts() -> None:
    layout = DocumentLayout(
        summary_key=("RO Number",),
        summary_with=("Date of Complaint",),
        summary_fields={"service_date": ("Date of Job Card",), "odometer_reading": ("KM Reading",)},
    )
    profile = SUMMARY.model_copy(update={"document": layout})
    text = SUMMARY_TEXT.replace(
        "| 01/02/2024 | 30/01/2024 | RO-A/002 | 2000 |", "| 01/02/2024 | 30/01/2024 | RO-A/002 | n/a |"
    )
    found = visits(split_visits(text, profile))
    assert [p.facts for p in found] == [
        {"service_date": "01/01/2024", "odometer_reading": "1000"},
        {"service_date": "01/02/2024"},  # "n/a" is not kilometres: left to the model
        {"service_date": "01/03/2024", "odometer_reading": "3000"},
    ]
    with pytest.raises(ValidationError, match="summary_fields can name"):
        DocumentLayout(summary_fields={"customer_name": ("Name",)})
