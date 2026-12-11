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


def test_regroup_puts_the_workshop_words_in_the_visit_hints() -> None:
    """The model's workshop type and billing words become ``hints`` for the visit rules; the summary's RO
    type joins the visit's own words (Citroën: "GR" in the summary, "Towed Vehicle" in the visit block)."""
    split = {
        **SPLIT,
        "pieces": [
            {
                **SPLIT["pieces"][0],
                "key": "R1",
                "facts": {"workshop_service_type": "GR", "dealer_name": "LANDMARK"},
            },
            SPLIT["pieces"][1],
            {**SPLIT["pieces"][2], "key": "R2"},
            SPLIT["pieces"][3],
        ],
    }
    visits = [
        {
            "service_visits": [
                {
                    "repair_order_number": "R1",
                    "workshop_service_type": "Towed Vehicle",
                    "workshop_billing": "Customer Paid",
                    "lines": [],
                }
            ]
        },
        None,
        {"service_visits": [{"repair_order_number": "R2", "workshop_billing": " ", "lines": []}]},
        None,
    ]
    out, _ = regroup(split, [{"vehicle": {}}, {"vehicle": {}}], visits)
    first, second = out[0]["service_visits"]
    assert first["hints"] == {"service_category": "GR / Towed Vehicle", "billing": "Customer Paid"}
    assert first["dealer_name"] == "LANDMARK" and "workshop_service_type" not in first
    assert "hints" not in second and "workshop_billing" not in second


def test_regroup_fills_a_short_or_missing_vin_from_the_text() -> None:
    vin = "MBJ11JV4007012345"
    split = {
        **SPLIT,
        "headers": [
            {"document_index": 0, "document": "a.pdf", "text_file_id": "h0", "vin": vin,
             "registration_number": "MH12AB1234"},
            {"document_index": 2, "document": "c.pdf", "text_file_id": "h2", "vin": vin},
        ],
    }  # fmt: skip
    full = "WAUZZZ8U1EY002099"
    out, _ = regroup(split, [{"vehicle": {"vin": "MBJUYMM1S"}}, {"vehicle": {"vin": full}}], [])
    assert out[0]["vehicle"] == {"vin": vin, "registration_number": "MH12AB1234"}  # cut short: replaced
    assert out[2]["vehicle"] == {"vin": full}  # a full VIN from the model is kept
    out, _ = regroup(split, [None, None], [])
    assert out[0]["vehicle"]["vin"] == vin  # the vehicle call failed


def test_regroup_gives_the_header_dealer_to_visits_without_one() -> None:
    vehicles = [{"vehicle": {}, "dealer_name": " Thane Motors "}, {"vehicle": {}}]
    visits = [
        {"service_visits": [{"repair_order_number": "R1", "lines": []}]},
        {"service_visits": []},
        {"service_visits": [{"repair_order_number": "R2", "dealer_name": "Satyam Ford", "lines": []}]},
        {"service_visits": [{"repair_order_number": "R9", "lines": []}]},
    ]
    out, _ = regroup(SPLIT, vehicles, visits)
    assert [v["dealer_name"] for v in out[0]["service_visits"]] == ["Thane Motors", "Satyam Ford"]
    assert out[2]["service_visits"][0].get("dealer_name") is None  # c.pdf's header names no dealer


def test_regroup_drops_an_ro_that_is_a_part_number_and_a_registration_that_is_the_vin() -> None:
    vin = "WAUZZZ8U1EY002099"
    visits = [
        {
            "service_visits": [
                {"repair_order_number": "5Q0-615-601G", "lines": [{"part_number": "5Q0615601G"}]}
            ]
        },
        {"service_visits": []},
        {"service_visits": []},
        None,
    ]
    out, _ = regroup(SPLIT, [{"vehicle": {"vin": vin, "registration_number": vin}}, None], visits)
    assert out[0]["vehicle"]["registration_number"] is None
    assert out[0]["service_visits"][0]["repair_order_number"] is None


def test_regroup_cleans_header_rows_index_codes_and_copied_part_names() -> None:
    lines = [
        {"line_type": "part", "part_description": "Part Description", "part_quantity": "Quantity"},
        {"line_type": "labour", "operation_code": "3", "operation_description": "Wheel alignment"},
        {"line_type": "labour", "operation_code": "L", "operation_description": "Washing"},
        {"line_type": "labour", "operation_code": "99P", "operation_description": "Pick up"},
        {"line_type": "part", "part_number": "OF-1", "part_description": "OIL FILTER",
         "operation_code": "P", "operation_description": "Oil filter"},
    ]  # fmt: skip
    visits = [{"service_visits": [{"repair_order_number": "R1", "lines": lines}]}, {}, {}, None]
    out, _ = regroup(SPLIT, [{"vehicle": {}}, None], visits)
    got = out[0]["service_visits"][0]["lines"]
    assert [(line.get("operation_code"), line.get("operation_description")) for line in got] == [
        (None, "Wheel alignment"),
        (None, "Washing"),
        ("99P", "Pick up"),
        (None, None),
    ]
    assert got[-1]["part_description"] == "OIL FILTER"


def test_c5_ro_and_invoice_cells_drop_the_index_km_or_date_run_into_them() -> None:
    from agent_hub.workflows.library.vehicle_service_history.pieces import _clean_keys

    assert _clean_keys({"repair_order_number": "12 F0061DD202201456"})["repair_order_number"] == (
        "F0061DD202201456"
    )
    assert _clean_keys({"invoice_number": "53473 F00643D20230411"})["invoice_number"] == "F00643D20230411"
    assert (
        _clean_keys({"invoice_number": "00635A201900585 04/03/2020"})["invoice_number"] == "00635A201900585"
    )
    kept = {"repair_order_number": "RO 12345", "invoice_number": "INV-1 INV-2"}  # no single key word
    assert _clean_keys(dict(kept)) == kept


def test_c4_a_continuation_part_with_its_own_dated_order_is_its_own_visit() -> None:
    split = {
        "documents": [{"document_index": 0, "document": "v.pdf", "status": "split"}],
        "headers": [],
        "pieces": [
            {"document_index": 0, "document": "v.pdf", "kind": "visit", "n": 1, "part": p, "pages": [p]}
            for p in (1, 2, 3)
        ],
    }
    visits = [
        {"service_visits": [{"repair_order_number": "F0061DD202201456", "service_date": "2022-08-26",
                             "lines": [{"n": 1}]}]},
        {"service_visits": [{"repair_order_number": "F0061DD202202977", "service_date": "2022-12-29",
                             "lines": [{"n": 2}]}]},
        {"service_visits": [{"repair_order_number": None, "lines": [{"n": 3}]}]},
    ]  # fmt: skip
    out, _ = regroup(split, [], visits)
    first, second = out[0]["service_visits"]
    assert first["lines"] == [{"n": 1}] and second["lines"] == [{"n": 2}, {"n": 3}]


def test_c5_a_wrapped_ro_keeps_its_tail_and_r22_fields_move_to_their_line_type() -> None:
    from agent_hub.workflows.library.vehicle_service_history.pieces import _clean_keys, _clean_lines

    wrapped = {"repair_order_number": "RO27IC0700040023 74"}
    assert _clean_keys(dict(wrapped)) == wrapped
    extraction = {"service_visits": [{"lines": [
        {"line_type": "part", "operation_code": "28113C7000", "operation_description": "FILTER-AIR CLEANER"},
        {"line_type": "labour", "operation_code": "5", "operation_description": "Replace tailgate",
         "part_number": "SC2ER6301010GH1"},
        {"line_type": "labour", "operation_description": "Discount", "amount": None},
    ]}]}  # fmt: skip
    _clean_lines(extraction)
    part, labour, discount = extraction["service_visits"][0]["lines"]
    assert (part["part_number"], part["part_description"], part["operation_description"]) == (
        "28113C7000",
        "FILTER-AIR CLEANER",
        None,
    )
    assert (labour["operation_code"], labour["part_number"]) == ("SC2ER6301010GH1", None)
    assert discount["operation_description"] == "Discount"  # a visit column's label is a real line
