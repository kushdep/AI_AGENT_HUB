"""Step P1: piece notes, vision pages in the split text, and piece answers joined back per document."""

from __future__ import annotations

from agent_hub.workflows.library.vehicle_service_history.pieces import (
    document_text,
    missing_visits,
    note,
    regroup,
)
from agent_hub.workflows.library.vehicle_service_history.split import Piece

SPLIT = {
    "documents": [
        {"document_index": 0, "document": "a.pdf", "status": "split"},
        {"document_index": 1, "document": "b.pdf", "status": "failed"},
        {"document_index": 2, "document": "c.pdf", "status": "split"},
    ],
    "headers": [
        {"document_index": 0, "document": "a.pdf", "text_file_id": "h0"},
        {"document_index": 2, "document": "c.pdf", "text_file_id": "h2"},
    ],
    "pieces": [
        {"document_index": 0, "document": "a.pdf", "kind": "visit", "n": 1, "part": 1, "pages": [1]},
        {"document_index": 0, "document": "a.pdf", "kind": "visit", "n": 1, "part": 2, "pages": [2]},
        {"document_index": 0, "document": "a.pdf", "kind": "visit", "n": 2, "part": 1, "pages": [3]},
        {
            "document_index": 2,
            "document": "c.pdf",
            "kind": "visit",
            "n": 1,
            "part": 1,
            "pages": [1],
            "key": "R9",
        },
    ],
}


def test_regroup_joins_pieces_per_document() -> None:
    vehicles = [
        {"document_type": "service history", "vehicle": {"vin": "V1"}, "extras": [{"name": "x"}]},
        None,
    ]
    visits = [
        {"service_visits": [{"repair_order_number": "R1", "invoice_number": None, "lines": [{"n": 1}]}]},
        {"service_visits": [{"repair_order_number": None, "invoice_number": "I1", "lines": [{"n": 2}]}]},
        {"service_visits": [{"repair_order_number": "R2", "page": 4, "lines": []}]},
        None,  # the call for c.pdf's only visit failed
    ]
    out, failed = regroup(SPLIT, vehicles, visits)
    a, b, c = out
    assert b is None  # not split: as a failed visits call was before
    assert a is not None and a["vehicle"] == {"vin": "V1"} and a["document_type"] == "service history"
    first, second = a["service_visits"]
    # Part 2 of visit 1 adds its lines and the values part 1 lacks; it is not a visit of its own.
    assert first == {
        "repair_order_number": "R1",
        "invoice_number": "I1",
        "lines": [{"n": 1}, {"n": 2}],
        "page": 1,
    }
    assert second["page"] == 4  # the model's own page wins over the piece's first page
    assert c == {"document_type": None, "vehicle": {}, "service_visits": [], "extras": []}
    assert [(f["kind"], f["document"]) for f in failed] == [("header", "c.pdf"), ("visit", "c.pdf")]


def test_regroup_with_fewer_answers_than_pieces_counts_them_failed() -> None:
    out, failed = regroup(SPLIT, [], [])
    assert out[0] == {"document_type": None, "vehicle": {}, "service_visits": [], "extras": []}
    assert [f["kind"] for f in failed] == ["header", "header", "visit", "visit", "visit", "visit"]


def test_notes_say_what_each_piece_is() -> None:
    visit = Piece("visit", 2, "text", [1], key="RO-7")
    assert note(visit, "a.pdf", 5, 1) == (
        "This text is visit 2 of 5 in a.pdf. Its repair order number is RO-7. Return it as one service visit."
    )
    assert "continues in 2 more part(s)" in note(visit, "a.pdf", 5, 3)
    part = Piece("visit", 2, "text", [2], key="RO-7", part=3)
    assert "continues visit 2 of 5 in a.pdf (part 3 of 3)" in note(part, "a.pdf", 5, 3)
    assert note(Piece("window", 4, "text", [3]), "a.pdf", 0, 1).startswith("This text is window 4 of a.pdf")


def test_document_text_puts_vision_pages_in_place() -> None:
    markdown = "--- page 1 ---\nfirst\n\n--- page 2 ---\n..."
    assert document_text(markdown, {}) == markdown
    assert document_text(markdown, {2: "read again"}) == "--- page 1 ---\nfirst\n\n--- page 2 ---\nread again"
    assert document_text("", {1: "photo"}) == "\n\n--- page 1 ---\nphoto"


def test_regroup_takes_the_split_key_as_a_left_out_ro_number() -> None:
    visits = [{"service_visits": [{"repair_order_number": None, "lines": []}]}] * 3 + [
        {"service_visits": [{"repair_order_number": "", "lines": []}]}
    ]
    out, _ = regroup(SPLIT, [{"vehicle": {}}, {"vehicle": {}}], visits)
    assert [v["repair_order_number"] for v in out[0]["service_visits"]] == [None, None]  # no key
    assert [v["repair_order_number"] for v in out[2]["service_visits"]] == ["R9"]


def test_missing_visits_checks_the_history_against_the_split() -> None:
    split = {
        **SPLIT,
        "documents": [
            {**SPLIT["documents"][0], "visits": 2, "expected": ["RO-1", "RO 2"]},
            SPLIT["documents"][1],
            {**SPLIT["documents"][2], "visits": 1},
        ],
    }
    # a.pdf: RO 2 is missing (the summary's key, matched however it is spaced); c.pdf: its piece key is there.
    visits = [("ro-1", ["a.pdf"]), ("R9", ["c.pdf", "a.pdf"])]
    [short] = missing_visits(split, visits)
    assert short == {
        "document_index": 0,
        "document": "a.pdf",
        "expected": 2,
        "found": 2,
        "missing": ["RO 2"],
        "pages": [],
    }
    # Without RO numbers, the count alone: c.pdf had one visit cut and none came back.
    assert [m["document"] for m in missing_visits(split, [("RO-1", ["a.pdf"]), ("RO2", ["a.pdf"])])] == [
        "c.pdf"
    ]
    assert missing_visits(split, [("RO-1", ["a.pdf"]), ("RO2", ["a.pdf"]), (None, ["c.pdf"])])[0][
        "missing"
    ] == ["R9"]


def test_p4_summary_facts_replace_the_model_values() -> None:
    split = {
        **SPLIT,
        "pieces": [
            {
                **SPLIT["pieces"][0],
                "key": "R1",
                "facts": {"odometer_reading": "77574", "service_date": "12/11/2025"},
            },
            SPLIT["pieces"][1],
            {**SPLIT["pieces"][2], "key": "R2", "facts": {"odometer_reading": "100"}},
            SPLIT["pieces"][3],
        ],
    }
    visits = [
        {"service_visits": [{"repair_order_number": "R1", "odometer_reading": 77000, "lines": [{"n": 1}]}]},
        {"service_visits": [{"lines": [{"n": 2}]}]},
        {"service_visits": []},  # answered, but with no visit: the summary row still makes one
        None,
    ]
    out, _ = regroup(split, [{"vehicle": {}}, {"vehicle": {}}], visits)
    first, second = out[0]["service_visits"]
    assert (first["odometer_reading"], first["service_date"], len(first["lines"])) == (
        "77574",
        "12/11/2025",
        2,
    )
    assert second == {"repair_order_number": "R2", "lines": [], "page": 3, "odometer_reading": "100"}
