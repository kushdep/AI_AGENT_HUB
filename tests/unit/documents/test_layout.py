"""Page forms and sections (documents/layout.py), and the page signals Docling's JSON gives them."""

from __future__ import annotations

from typing import Any

from agent_hub.documents.docling import page_stats
from agent_hub.documents.layout import PageForm, page_form, page_label, sections


def form(**kw: Any) -> str:
    values: dict[str, Any] = {"n": 1, "chars": 500, "text_layer": 500, "picture_area": 0.0, "screen": False}
    return page_form(**(values | kw)).form


def test_page_forms() -> None:
    assert form() == "digital"
    assert form(text_layer=0) == "scan"  # OCR read it, the PDF carries no text
    assert form(picture_area=0.8, screen=True) == "screenshot"
    assert form(picture_area=0.3, screen=True) == "digital"  # a URL in a footer is not a screenshot
    assert form(picture_area=0.9, chars=30, text_layer=0) == "image"
    assert form(chars=5, text_layer=0) == "empty"
    assert form(text_layer=None) == "scan"  # an image upload


def test_page_label() -> None:
    assert page_label(["SERVICE HISTORY REPORT", "Page 4"]) == 4
    assert page_label(["Page 2 of 58"]) == 2 and page_label(["page 3/9"]) == 3
    assert page_label(["Page 4 shows the visits", "Total 1200"]) is None


def pages(*forms: tuple[str, int | None]) -> list[PageForm]:
    return [PageForm(n, f, label) for n, (f, label) in enumerate(forms, 1)]  # type: ignore[arg-type]


def cut(*forms: tuple[str, int | None]) -> list[tuple[int, int, str]]:
    return [(s.first, s.last, s.form) for s in sections(pages(*forms))]


def test_three_formats_in_one_upload() -> None:
    # Screenshots, then a "Page 1..3" report, then an unnumbered printed sheet (made-up layout of 8 pages).
    shots = [("screenshot", None)] * 2
    report = [("digital", 1), ("digital", 2), ("digital", 3)]
    sheet = [("digital", None)] * 3
    found = sections(pages(*shots, *report, *sheet))
    assert [(s.first, s.last, s.form) for s in found] == [
        (1, 2, "screenshot"),
        (3, 5, "digital"),
        (6, 8, "digital"),
    ]
    assert [s.reason for s in found] == ["first page", "form screenshot -> digital", "page numbering stops"]


def test_numbering_that_starts_again_is_a_new_document() -> None:
    assert cut(("digital", 1), ("digital", 2), ("digital", 1), ("digital", 2)) == [
        (1, 2, "digital"),
        (3, 4, "digital"),
    ]


def test_a_missed_footer_or_a_blank_page_does_not_cut_a_document() -> None:
    assert cut(("digital", 1), ("digital", None), ("digital", 3), ("empty", None), ("digital", 4)) == [
        (1, 5, "digital")
    ]
    assert cut(("empty", None), ("scan", None), ("scan", None)) == [(1, 3, "scan")]


def test_page_stats_give_picture_cover_labels_and_screen_text() -> None:
    box = {"l": 0, "r": 500, "t": 700, "b": 100, "coord_origin": "BOTTOMLEFT"}
    document = {
        "pages": {"1": {"size": {"width": 600, "height": 800}}, "2": {"size": {"width": 600, "height": 800}}},
        "texts": [
            {"text": "https://dealer.example.test/history", "prov": [{"page_no": 1}]},
            {"text": "Type here to search", "prov": [{"page_no": 1}]},
            {"text": "RO No RO-17 Odometer 12000", "prov": [{"page_no": 2}]},
            {"text": "Page 2", "prov": [{"page_no": 2}]},
        ],
        "pictures": [{"prov": [{"page_no": 1, "bbox": box}]}, {"prov": [{"page_no": 1, "bbox": box}]}],
    }
    one, two = page_stats(document)
    assert (one.picture_area, one.screen, one.label) == (1.0, True, None)  # two pictures, capped at the page
    assert (two.picture_area, two.screen, two.label) == (0.0, False, 2)
