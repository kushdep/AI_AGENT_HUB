"""How each page of a document was made, and the document cut into sections of alike pages (no model).

One upload can hold several documents: "honda 3 formats.pdf" is 13 pages of dealer-portal screenshots, a
58-page "Page 1..58" report and 9 pages of a printed spreadsheet. Steps after ``doc.parse`` should judge and
read each **section**, not the whole file, so ``doc.parse`` returns a form per page and the sections.

A page's **form** comes from cheap signals only:

- ``screenshot``: pictures cover much of the page and its text shows a browser or desktop (a URL, "Type here
  to search"): the text read from it includes tabs, menus and the taskbar;
- ``image``: pictures cover most of the page, with little text of the PDF's own (a photo, a diagram);
- ``scan``: no text layer of its own, but OCR read text from it;
- ``digital``: the PDF carries the page's text;
- ``empty``: nothing read.

A new section starts when the form changes, or when the page's own "Page N" numbering starts again at 1 or
appears or stops (a numbered report followed by an unnumbered one). An empty page stays in the section before
it, so a blank back page does not cut a document in two.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

Form = Literal["screenshot", "image", "scan", "digital", "empty"]

TEXT_LAYER_MIN = 20  # characters of the PDF's own text that make a page digital
PICTURE_COVER = 0.4  # share of the page pictures cover for a screenshot
IMAGE_COVER = 0.6  # share for an image page (a photo or a diagram with little text of its own)
SCREEN_MARKS = re.compile(
    r"https?://\S|www\.\S+\.\w|type here to search|search the web|\b(?:ENG|ENG IN)\s+\d{1,2}:\d{2}",
    re.IGNORECASE,
)
PAGE_LABEL = re.compile(r"(?i)^\s*page\s*(\d{1,4})(?:\s*(?:of|/)\s*\d{1,4})?\s*$")


@dataclass
class PageForm:
    n: int
    form: Form
    label: int | None = None  # the page's own "Page N"
    reasons: list[str] = field(default_factory=list)


@dataclass
class Section:
    n: int
    form: Form
    first: int
    last: int
    pages: int
    reason: str  # why it starts here


def page_label(texts: Sequence[str]) -> int | None:
    """The page's own number, from a "Page 4" / "Page 4 of 58" line."""
    for text in texts:
        if m := PAGE_LABEL.match(text):
            return int(m.group(1))
    return None


def page_form(
    *,
    n: int,
    chars: int,
    text_layer: int | None,
    picture_area: float,
    screen: bool,
    label: int | None = None,
    min_chars: int = 40,
) -> PageForm:
    """``chars``: characters Docling read on the page; ``text_layer``: characters the PDF itself carries
    (None when unknown, e.g. an image upload); ``picture_area``: share of the page that pictures cover;
    ``screen``: its text shows a browser or desktop (``SCREEN_MARKS``)."""
    # A short digital page carries little text, but a good part of what was read; a scan carries none, or a
    # stamp's few characters against the hundreds OCR read.
    own = bool(text_layer) and (text_layer >= TEXT_LAYER_MIN or 10 * text_layer >= chars)  # type: ignore[operator]
    if screen and picture_area >= PICTURE_COVER:
        return PageForm(
            n, "screenshot", label, [f"pictures cover {picture_area:.0%}", "browser or desktop text"]
        )
    if picture_area >= IMAGE_COVER and chars < 4 * min_chars:
        return PageForm(n, "image", label, [f"pictures cover {picture_area:.0%}", f"{chars} characters"])
    if own:
        return PageForm(n, "digital", label, [f"text layer {text_layer} characters"])
    if chars >= min_chars:
        return PageForm(
            n, "scan", label, ["no text layer" if text_layer is not None else "image", "OCR read"]
        )
    return PageForm(n, "empty", label, [f"{chars} characters"])


def sections(pages: Sequence[PageForm]) -> list[Section]:
    """Runs of alike pages, in page order."""
    out: list[Section] = []
    previous: PageForm | None = None
    for page in _fill_label_gaps(pages):
        reason = _break(previous, page) if out else "first page"
        if reason is None:
            last = out[-1]
            last.last, last.pages = page.n, last.pages + 1
            if last.form == "empty" and page.form != "empty":
                last.form = page.form
        else:
            out.append(Section(len(out) + 1, page.form, page.n, page.n, 1, reason))
        if page.form != "empty":
            previous = page
    return out


def _fill_label_gaps(pages: Sequence[PageForm]) -> list[PageForm]:
    """A page whose "Page N" was not read between Page N-1 and Page N+1 gets N, so one missed footer does not
    cut a report in two."""
    out = list(pages)
    for i in range(1, len(out) - 1):
        before, page, after = out[i - 1], out[i], out[i + 1]
        if page.label is None and before.label is not None and after.label == before.label + 2:
            out[i] = PageForm(page.n, page.form, before.label + 1, page.reasons)
    return out


def _break(previous: PageForm | None, page: PageForm) -> str | None:
    if previous is None or page.form == "empty":
        return None
    if page.form != previous.form:
        return f"form {previous.form} -> {page.form}"
    if (page.label is None) != (previous.label is None):
        return "page numbering starts" if page.label is not None else "page numbering stops"
    if page.label == 1 and previous.label is not None and previous.label >= 1:
        return "page numbering starts again"
    return None
