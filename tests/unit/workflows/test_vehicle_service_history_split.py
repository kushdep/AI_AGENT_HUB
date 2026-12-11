"""Step P0: splitting document text into visits (split.py). All text is made up in each format's shape."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from agent_hub.tools.errors import ToolFailure
from agent_hub.workflows.library.vehicle_service_history.formats import (
    DocumentLayout,
    FormatProfile,
    load_profiles,
)
from agent_hub.workflows.library.vehicle_service_history.pieces import vehicle_text
from agent_hub.workflows.library.vehicle_service_history.split import (
    detect_document,
    split_sections,
    split_visits,
    squeeze,
    vehicle_ids,
)
from agent_hub.workflows.library.vehicle_service_history.tool import split_documents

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


def test_the_trace_says_where_each_visit_starts_and_why() -> None:
    split = split_visits(ROWS_TEXT, ROWS)
    assert split.trace["mode"] == "patterns" and split.trace["layout"]["visit_start"] == [r"^\|\s*SH #"]
    starts = split.trace["starts"]
    assert len(starts) == split.trace["patterns"]["matched_lines"] == 2
    assert all(s["text"].startswith("| SH #") and "dropped" not in s for s in starts)
    assert [p["kind"] for p in split.trace["pieces"]] == ["header", "visit", "visit"]
    windows = split_visits("x\n" * 10, None).trace
    assert (windows["mode"], windows["why"]) == ("windows", "no repeated visit start, no profile")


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
    rows = "\n".join(f"| SH-1 | part {i} | 1 |" for i in range(70))
    text = f"| SH # | Part | Qty |\n|---|---|---|\n{rows}\n"
    parts = visits(split_visits(text, ROWS))
    # Short in characters, but 70 lines answer too long for one call: parts of at most 30 rows each.
    assert [p.part for p in parts] == [1, 2, 3]
    body = [[line for line in p.text.split("\n")[2:] if line.startswith("| SH-1")] for p in parts]
    assert [len(b) for b in body] == [29, 30, 11]  # the first part's 30 rows include the header row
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


def test_p4_summary_continues_on_a_headerless_table_and_joins_the_workshop_words() -> None:
    """Citroën: the summary runs on to page 2 with no header row (Docling takes the first row for one), and
    the RO Type and RO Sub Type columns both give the workshop's category words."""
    layout = DocumentLayout(
        summary_key=("RO Number",),
        summary_with=("Service Dealer",),
        summary_fields={
            "dealer_name": ("Service Dealer",),
            "dealer_city": ("City",),
            "workshop_service_type": ("RO Type", "RO Sub Type"),
        },
    )
    profile = SUMMARY.model_copy(update={"document": layout})
    text = "\n".join(
        [
            "--- page 1 ---",
            "| RO Number | RO Type | RO Sub Type | Service Dealer | City |",
            "|---|---|---|---|---|",
            "| RO-A/001 | GR | GR | LANDMARK CARS | THANE |",
            "",
            "--- page 2 ---",
            "| RO-A/002 | BP | Insurance Claim | PPS MOTORS | MUMBAI |",
            "|---|---|---|---|---|",
            "| RO-A/003 | PM | First Free Service | PPS MOTORS | MUMBAI |",
            "",
            "## DETAILED SERVICE HISTORY",
            *(f"| RO Num | RO-A/00{n} |\n|---|---|\n| Odometer | {n}000 |\n" for n in (1, 2, 3)),
        ]
    )
    found = visits(split_visits(text, profile))
    assert [p.facts for p in found] == [
        {"dealer_name": "LANDMARK CARS", "dealer_city": "THANE", "workshop_service_type": "GR"},
        {
            "dealer_name": "PPS MOTORS",
            "dealer_city": "MUMBAI",
            "workshop_service_type": "BP / Insurance Claim",
        },
        {
            "dealer_name": "PPS MOTORS",
            "dealer_city": "MUMBAI",
            "workshop_service_type": "PM / First Free Service",
        },
    ]


# --- repeats: the visit start found from the text alone (no profile) ---------------------------------------


def report(visits: int = 5, page: int = 1) -> str:
    """A made-up numbered report from ``page`` on: a vehicle block, then one page per visit with labels and a
    parts table."""
    out = [
        f"--- page {page} ---",
        "SERVICE HISTORY REPORT",
        "Model: Sedan X",
        "Chassis: MA1TEST0000000001",
        "",
    ]
    for n in range(1, visits + 1):
        out += [
            *([f"--- page {page + n - 1} ---"] if n > 1 else []),
            f"OEM Visit #{n} | Service Order: SO-{44100 + n}",
            "Service Type: Periodic Maintenance",
            f"Date: 0{n}/02/2023",
            f"Mileage: {n * 10000}",
            "| Part No | Description | Qty |",
            "|---|---|---|",
            f"| P-{n}01 | Oil filter | 1 |",
            f"| P-{n}02 | Engine oil | 4 |",
            f"Page {n} of {visits}",
        ]
    return "\n".join(out)


def test_a_visit_counter_starts_each_visit_without_a_profile() -> None:
    split = split_visits(report(), None)
    assert split.mode == "repeats" and split.visits == 5
    assert split.trace["repeats"]["by"] == "counter"
    assert split.trace["repeats"]["shape"].startswith("oem visit #9 | service order: x9")
    assert "Chassis" in split.pieces[0].text and split.pieces[0].kind == "header"
    assert all(p.text.startswith(f"OEM Visit #{p.n} ") for p in visits(split))
    assert all(p.key is None for p in visits(split))  # a repeated line names no RO number


def test_an_id_that_differs_every_time_starts_each_visit() -> None:
    text = "\n".join(
        line
        for n in (7, 3, 9, 4)
        for line in (f"Repair Order No: RO-77{n}1", "Customer complaint: noise", f"Odometer {n}5000 km", "")
    )
    split = split_visits(text, None)
    assert (split.mode, split.visits, split.trace["repeats"]["by"]) == ("repeats", 4, "distinct id")


def test_page_numbers_and_table_rows_are_not_visit_starts() -> None:
    rows = "\n".join(f"| {i} | Brake pad set | {i * 2} |" for i in range(1, 30))
    pages = "\n".join(f"--- page {n} ---\nJob card details\n{rows}\nPage {n} of 4" for n in range(1, 5))
    split = split_visits(f"| No | Item | Qty |\n|---|---|---|\n{pages}", None)
    assert split.mode == "windows" and split.visits == 0


def test_each_section_is_cut_on_its_own_and_numbered_across_the_document() -> None:
    shots = "\n".join(f"--- page {n} ---\nhttps://dealer.example.test/history\nscreen {n}" for n in (1, 2))
    body = report(3, page=3)
    sheet = "--- page 6 ---\nPrinted sheet\nrow a\n--- page 7 ---\nrow b"
    sections = [
        {"first": 1, "last": 2, "form": "screenshot"},
        {"first": 3, "last": 5, "form": "digital"},
        {"first": 6, "last": 7, "form": "digital"},
    ]
    split, match = split_sections(f"{shots}\n{body}\n{sheet}", sections, [])
    assert [(s["first"], s["mode"], s["visits"]) for s in split.sections] == [
        (1, "windows", 0),
        (3, "repeats", 3),
        (6, "windows", 0),
    ]
    assert (split.mode, split.visits, match.profile) == ("repeats", 3, None)
    kinds = [(p.kind, p.n) for p in split.pieces]
    # The report's vehicle block is the header (for the vehicle step), not the screenshots before it.
    assert kinds == [("window", 1), ("header", 0), ("visit", 1), ("visit", 2), ("visit", 3), ("window", 2)]
    assert "Chassis" in split.pieces[1].text
    assert split.pieces[2].pages == [3, 4]  # a visit ends with the next page's mark
    vehicle = vehicle_text(split)
    assert "Chassis" in vehicle and "OEM Visit #1 " in vehicle and "dealer.example.test" not in vehicle
    one, _ = split_sections(report(3), sections[:1], [])
    assert (one.mode, one.visits, len(one.sections)) == ("repeats", 3, 1)  # one section: the whole text


# --- one vehicle per file (made-up VINs and registrations) -----------------------------------------------


def test_vehicle_ids_ignore_part_numbers_and_join_ocr_variants() -> None:
    text = (
        "VIN: MA1TA2BC5DH612345\nChassis MA1TAZBC5DH612345\n"  # one VIN, read twice (2 -> Z)
        "Part 01463S2A000410240 | 33500T00K017141AS\n"  # 17 characters, not VINs
        "Registration No: KA 01 AB 1234\n"
        "Dealer GSTIN 29ABCDE1234F1Z5 Ph KA011234\n"  # no registration label: not counted
    )
    assert vehicle_ids(text) == (["MA1TA2BC5DH612345"], ["KA01AB1234"])


def test_two_vehicles_are_found() -> None:
    text = "Vehicle No: KA01AB1234 VIN MA1TA2BC5DH612345\n...\nVehicle No: TN09CD5678 VIN MALBM51BLHM378489"
    vins, registrations = vehicle_ids(text)
    assert len(vins) == 2 and registrations == ["KA01AB1234", "TN09CD5678"]


async def test_a_file_with_two_vehicles_fails_the_split() -> None:
    files = {
        "fil_md": b"Registration No: KA01AB1234\nOEM Visit #1\n--- page 2 ---\nRegistration No: TN09CD5678"
    }

    async def read(file_id: str) -> bytes | None:
        return files.get(file_id)

    async def save(name: str, text: str) -> str:
        return "fil_saved"

    parsed = {"document": "mixed.pdf", "status": "success", "markdown_file_id": "fil_md"}
    with pytest.raises(ToolFailure) as failure:
        await split_documents([parsed], [], None, [], read, save)
    assert failure.value.code == "MULTIPLE_VEHICLES"
    assert "mixed.pdf" in str(failure.value) and "KA01AB1234, TN09CD5678" in str(failure.value)


def test_c1_a_start_backs_up_over_label_value_rows_of_its_own_table() -> None:
    from agent_hub.workflows.library.vehicle_service_history.split import _back_up, _blocks

    def visit(day: str, ro: str) -> list[str]:
        return ["| Visit Details | |", "|---|---|", f"| Repair Order Date | {day} |",
                f"| Repair Order Number | {ro} |", "| Mileage | 518 |", ""]  # fmt: skip

    lines = [*visit("2022-07-08", "R1"), *visit("2022-11-26", "R2"), *visit("2023-01-22", "R3")]
    blocks, owner = _blocks(lines)
    # Each visit's RO row is the start: its date row above (same table) goes with it.
    assert [_back_up(lines, at, 0, blocks, owner, False) for at in (3, 9, 15)] == [0, 6, 12]
    # One table holding every visit: the row above repeats nothing, but an earlier one repeats the start's
    # label, so the start stays put.
    stacked = [line for line in lines if line and not line.startswith(("| Visit", "|---"))]
    stacked = ["| Visit Details | |", "|---|---|", *stacked]
    blocks, owner = _blocks(stacked)
    assert _back_up(stacked, 6, 0, blocks, owner, False) == 6


def test_c4_mercedes_cuts_at_each_visit_number() -> None:
    from agent_hub.workflows.library.vehicle_service_history.formats import load_profiles

    mercedes = next(p for p in load_profiles() if p.id == "mercedes_benz_pdf_v1")

    def visit(n: int, km: int, order: str) -> str:
        return (
            f"| Visit No. | {n} | | |\n|---|---|---|---|\n"
            f"| Current Mileage | {km} | Servicing Dealer | X |\n\n"
            f"## Parts\n\nOrder # {order}\n\n## Labour\n\nOrder # {order} WorkOrder Date 30-Sep-2025\n\n"
            f"| Sr. No. | Customer Concern | Amount |\n|---|---|---|\n| 1 | SERVICE | 8550 |\n\n"
            f"## Sublet\n\nOrder # {order}\n\n"
        )

    text = "## Service History\n\n" + "".join(visit(n, 1000 * n, f"GM03A{n}WOR39") for n in (3, 2, 1))
    split = split_visits(text, mercedes)
    pieces = [p for p in split.pieces if p.kind == "visit"]
    assert split.mode == "patterns" and len(pieces) == 3
    assert all(f"| {1000 * n} |" in p.text and "WOR39" in p.text for p, n in zip(pieces, (3, 2, 1)))
    assert "| 2000 |" not in pieces[0].text
