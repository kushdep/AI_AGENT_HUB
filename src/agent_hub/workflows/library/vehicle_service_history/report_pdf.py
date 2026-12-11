"""The Vehicle Service History report PDF (Vahan template, A4 portrait), drawn from a stored report snapshot.

``render(report)`` takes a ``vehicle_reports`` document (``ServiceHistoryStore.report``) and returns PDF
bytes. It calculates nothing: every number comes from the snapshot's rulebook metrics, so the PDF always
matches what was stored (rulebook DP-32). A metric that is ``partial`` prints with ``*`` and its reason under
the card; ``unavailable`` / ``not_scorable`` print "Not available" or "Not scorable" with the reason (DP-35).
Layout from ``scripts/make_vsh_report.py`` (the first draft, which computed its own numbers).
"""

from __future__ import annotations

import io
import re
from collections.abc import Callable
from datetime import date, datetime
from functools import cache
from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    BaseDocTemplate,
    Flowable,
    Frame,
    KeepTogether,
    PageBreak,
    PageTemplate,
    Spacer,
    Table,
    TableStyle,
)
from reportlab.platypus import Paragraph as _Paragraph

NAVY, BLUE, INK = colors.HexColor("#14284b"), colors.HexColor("#0a6cff"), colors.HexColor("#1f2d44")
MUTE, LINE = colors.HexColor("#6c7a91"), colors.HexColor("#dfe7f2")
CARD, SOFT = colors.HexColor("#f6f9fd"), colors.HexColor("#e8f1ff")
PILLS = {  # bg, fg
    "Regular Service": ("#e6f0ff", "#1a5fd0"),
    "Free Service": ("#e3f6ec", "#0d8a4f"),
    "Major Repair": ("#fff0d9", "#b86e00"),
    "Accident Repair": ("#ffe4e4", "#d02b2b"),
    "Other": ("#eceff4", "#5d6b82"),
}
NA = "Not available"
PW, PH = A4
MX = 38
W = PW - 2 * MX
IW = W - 16
# (regular, medium, bold) faces, first found wins. The image installs DejaVu (fonts-dejavu-core); macOS has
# Helvetica Neue. Both have the ₹ sign; without either, the built-in Helvetica prints "Rs." instead.
FONTS: tuple[tuple[str, tuple[int | None, int | None, int | None], tuple[str, str, str]], ...] = (
    (
        "/usr/share/fonts/truetype/dejavu",
        (None, None, None),
        ("DejaVuSans.ttf", "DejaVuSans.ttf", "DejaVuSans-Bold.ttf"),
    ),
    ("/System/Library/Fonts", (0, 10, 1), ("HelveticaNeue.ttc", "HelveticaNeue.ttc", "HelveticaNeue.ttc")),
)


@cache
def fonts() -> str:
    """Register F / FM / FB once and return the currency prefix the chosen font can print."""
    for folder, faces, files in FONTS:
        paths = [Path(folder) / f for f in files]
        if all(p.exists() for p in paths):
            for name, path, face in zip(("F", "FM", "FB"), paths, faces, strict=True):
                kwargs = {"subfontIndex": face} if face is not None else {}
                pdfmetrics.registerFont(TTFont(name, str(path), **kwargs))
            pdfmetrics.registerFontFamily("F", normal="F", bold="FB", italic="F", boldItalic="FB")
            return "₹"
    # shortcut: no TTF here, so the standard fonts (no ₹); install fonts-dejavu-core to get the sign.
    for name, base in (("F", "Helvetica"), ("FM", "Helvetica"), ("FB", "Helvetica-Bold")):
        pdfmetrics.registerFont(pdfmetrics.Font(name, base, "WinAnsiEncoding"))
    pdfmetrics.registerFontFamily("F", normal="F", bold="FB", italic="F", boldItalic="FB")
    pdfmetrics.registerFontFamily(
        "FM", normal="FM", bold="FB", italic="FM", boldItalic="FB"
    )  # TTFont maps itself; base fonts don't
    return "Rs. "


# ---------- formatting ----------
def esc(t: Any) -> str:
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def d(s: str | None) -> str:
    return datetime.strptime(s[:10], "%Y-%m-%d").strftime("%d %b %Y") if s else NA


def km(x: float | None) -> str:
    return NA if x is None else f"{x:,.0f} km"


def num(x: float | None) -> str:
    return "—" if x is None else f"{x:,.2f}"


def val(x: Any) -> str:
    return NA if x in (None, "") else str(x)


def mask(name: str | None) -> str:
    return (
        NA
        if not name
        else " ".join(p[0] + "*" * (len(p) - 1) if i else p for i, p in enumerate(name.split()))
    )


def ymd(a: str, b: str) -> str:
    da, db = date.fromisoformat(a[:10]), date.fromisoformat(b[:10])
    months = (db.year - da.year) * 12 + db.month - da.month - (1 if db.day < da.day else 0)
    y, m = divmod(months, 12)
    return f"{y} yrs {m} months"


# ---------- styles / flowables ----------
def S(name: str, **kw: Any) -> ParagraphStyle:
    return ParagraphStyle(name, fontName=kw.pop("fontName", "F"), textColor=kw.pop("textColor", INK), **kw)


@cache
def styles() -> dict[str, ParagraphStyle]:
    fonts()
    return dict(
        cell=S("cell", fontSize=6.6, leading=8.2),
        cellb=S("cellb", fontName="FB", fontSize=6.6, leading=8.2, textColor=NAVY),
        th=S("th", fontName="FM", fontSize=6.2, leading=7.6, textColor=MUTE),
        k=S("k", fontSize=6.3, leading=7.8, textColor=MUTE),
        v=S("v", fontName="FB", fontSize=7.2, leading=8.8, textColor=NAVY),
        ctr=S("ctr", fontSize=6.2, leading=7.6, textColor=MUTE, alignment=1),
        big=S("big", fontName="FB", fontSize=13, leading=15, textColor=NAVY, alignment=1),
        tile=S("tile", fontName="FB", fontSize=14, leading=15, textColor=NAVY),
        title=S("title", fontName="FB", fontSize=25, leading=29, textColor=NAVY),
        lead=S("lead", fontSize=7.6, leading=10, textColor=MUTE),
        h=S("h", fontName="FB", fontSize=8.4, leading=10.5, textColor=NAVY),
        hs=S("hs", fontSize=6.2, leading=7.8, textColor=MUTE),
        note=S("note", fontSize=6.2, leading=8, textColor=MUTE),
        body=S("body", fontSize=7, leading=9.4),
        make=S("make", fontName="FB", fontSize=27, leading=30, textColor=NAVY),
        model=S("model", fontName="FB", fontSize=27, leading=30, textColor=BLUE),
        sub=S("sub", fontSize=8.4, leading=11),
        plate=S("plate", fontName="FB", fontSize=11, leading=13, textColor=NAVY),
        view=S("view", fontName="FB", fontSize=6.8, alignment=1, textColor=NAVY),
        banner=S("banner", fontName="FB", fontSize=9, textColor=NAVY),
        right=S("right", fontName="FB", fontSize=6.6, leading=8.2, textColor=NAVY, alignment=2),
        ring=S("ring", fontSize=8, leading=11.5, textColor=NAVY),
        score=S("score", fontName="FB", fontSize=15, leading=19, textColor=NAVY),
    )


# The reader is a customer: rulebook and configuration ids ("(DM-020)", "(rulebook DM-031)", "(DEC-04)") and
# the names of unapproved scoring settings stay in the stored snapshot, not on the page.
_RULE_IDS = re.compile(r"\s*\((?:rulebook\s+)?(?:DM|DEC|CFG|DP|SC)-[^)]*\)")
_NOT_APPROVED = re.compile(r"Not approved yet:[^.]*\.")


def customer_text(text: str) -> str:
    text = _RULE_IDS.sub("", text)
    return _NOT_APPROVED.sub("The scoring rules for this dimension are not approved yet.", text)


def Paragraph(text: str, style: str | ParagraphStyle = "cell") -> _Paragraph:
    return _Paragraph(customer_text(text), styles()[style] if isinstance(style, str) else style)


def P(t: Any, s: str = "cell") -> _Paragraph:
    return Paragraph(str(t), s)


class Pill(Flowable):
    def __init__(self, text: str, bg: str, fg: str, size: float = 6.2) -> None:
        super().__init__()
        self.text, self.bg, self.fg, self.size = text, colors.HexColor(bg), colors.HexColor(fg), size
        self.w, self.h = pdfmetrics.stringWidth(text, "FM", size) + 12, size + 6

    def wrap(self, aw: float, ah: float) -> tuple[float, float]:
        return self.w, self.h

    def draw(self) -> None:
        c = self.canv
        c.setFillColor(self.bg)
        c.roundRect(0, 0, self.w, self.h, 3, stroke=0, fill=1)
        c.setFillColor(self.fg)
        c.setFont("FM", self.size)
        c.drawString(6, 3.4, self.text)


def pill(t: str | None) -> Pill:
    bg, fg = PILLS.get(t or "Other", PILLS["Other"])
    return Pill(t or "Unclassified", bg, fg)


class Chip(Flowable):
    def wrap(self, aw: float, ah: float) -> tuple[float, float]:
        return 15, 15

    def draw(self) -> None:
        c = self.canv
        c.setFillColor(SOFT)
        c.roundRect(0, 0, 15, 15, 4, stroke=0, fill=1)
        c.setFillColor(BLUE)
        c.roundRect(4.5, 4.5, 6, 6, 1.5, stroke=0, fill=1)


class Ring(Flowable):
    def __init__(self, size: float, text: str, sub: str) -> None:
        super().__init__()
        self.size, self.text, self.sub = size, text, sub

    def wrap(self, aw: float, ah: float) -> tuple[float, float]:
        return self.size, self.size

    def draw(self) -> None:
        c, r = self.canv, self.size / 2
        c.setStrokeColor(colors.HexColor("#e3e9f2"))
        c.setLineWidth(13)
        c.circle(r, r, r - 8, stroke=1, fill=0)
        c.setFillColor(NAVY)
        c.setFont("FB", 17)
        c.drawCentredString(r, r + 2, self.text)
        c.setFillColor(MUTE)
        c.setFont("F", 6.4)
        c.drawCentredString(r, r - 11, self.sub)


class Logo(Flowable):
    def wrap(self, aw: float, ah: float) -> tuple[float, float]:
        return 40, 30

    def draw(self) -> None:
        c = self.canv
        c.setFillColor(NAVY)
        p = c.beginPath()
        for i, (x, y) in enumerate(((0, 22), (9, 22), (16, 7), (26, 22), (31, 22), (17, 0), (14, 0))):
            (p.lineTo if i else p.moveTo)(x, y)
        p.close()
        c.drawPath(p, stroke=0, fill=1)
        c.setFillColor(BLUE)
        c.rect(31, 22, 10, 3.6, stroke=0, fill=1)
        c.rect(34.2, 18.8, 3.6, 10, stroke=0, fill=1)


class SectionTag(Flowable):
    def __init__(self, no: int, label: str) -> None:
        super().__init__()
        self.no, self.label = no, label

    def wrap(self, aw: float, ah: float) -> tuple[float, float]:
        return aw, 16

    def draw(self) -> None:
        c = self.canv
        c.setFillColor(SOFT)
        c.roundRect(0, 0, 20, 13, 3, stroke=0, fill=1)
        c.setFillColor(BLUE)
        c.setFont("FB", 7)
        c.drawCentredString(10, 3.6, f"{self.no:02d}")
        c.setFillColor(MUTE)
        c.setFont("FM", 5.6)
        x = 26.0
        for ch in self.label.upper():
            c.drawString(x, 4, ch)
            x += pdfmetrics.stringWidth(ch, "FM", 5.6) + 0.9


def head(title: str) -> Table:
    return Table(
        [[Chip(), Paragraph(f"<b>{esc(title)}</b>", "h")]],
        colWidths=[22, W - 22],
        style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)],
    )


def card(title: str, inner: Any, sub: str | None = None, pad: float = 8) -> Table:
    top = Table(
        [[Chip(), [Paragraph(f"<b>{esc(title)}</b>", "h")] + ([Paragraph(esc(sub), "hs")] if sub else [])]],
        colWidths=[22, W - 2 * pad - 22],
        style=[
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ],
    )
    t = Table([[top], [inner]], colWidths=[W])
    t.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), CARD),
                ("BOX", (0, 0), (-1, -1), 0.6, LINE),
                ("ROUNDEDCORNERS", [7, 7, 7, 7]),
                ("LINEBELOW", (0, 0), (-1, 0), 0.5, LINE),
                ("LEFTPADDING", (0, 0), (-1, -1), pad),
                ("RIGHTPADDING", (0, 0), (-1, -1), pad),
                ("TOPPADDING", (0, 0), (-1, 0), 8),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 7),
                ("TOPPADDING", (0, 1), (-1, 1), 8),
                ("BOTTOMPADDING", (0, 1), (-1, 1), 9),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    return t


def table(
    rows: list[list[Any]],
    widths: list[float],
    extra: tuple[Any, ...] = (),
    zebra: bool = False,
    pad: float = 3,
) -> Table:
    t = Table(rows, colWidths=widths, repeatRows=1)
    cmds = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.4, LINE),
        ("TOPPADDING", (0, 0), (-1, -1), pad),
        ("BOTTOMPADDING", (0, 0), (-1, -1), pad),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("BACKGROUND", (0, 0), (-1, -1), colors.white),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef3fa")),
    ]
    if zebra:
        cmds.append(("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#fafcff")]))
    t.setStyle(TableStyle(cmds + list(extra)))
    return t


def kv(rows: list[tuple[str, Any]], widths: list[float]) -> Table:
    t = Table([[P(a, "k"), P(esc(b), "v")] for a, b in rows], colWidths=widths)
    t.setStyle(
        TableStyle(
            [
                ("LINEBELOW", (0, 0), (-1, -2), 0.4, LINE),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 2),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    return t


def figures(items: list[tuple[str, str, str]], width: float) -> Table:
    cw = width / len(items)
    t = Table(
        [
            [
                [P(label, "ctr"), Spacer(1, 4), Paragraph(esc(v), "big"), Spacer(1, 2), P(sub, "ctr")]
                for label, v, sub in items
            ]
        ],
        colWidths=[cw] * len(items),
    )
    t.setStyle(
        TableStyle(
            [
                ("LINEAFTER", (0, 0), (-2, -1), 0.5, LINE),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    return t


def tile(label: str, value: str, sub: str, width: float, bg: Any = colors.white) -> Table:
    t = Table(
        [[[P(label, "k"), Spacer(1, 3), Paragraph(esc(value), "tile"), Spacer(1, 1), P(esc(sub), "k")]]],
        colWidths=[width],
    )
    t.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), bg),
                ("BOX", (0, 0), (-1, -1), 0.5, LINE),
                ("ROUNDEDCORNERS", [5, 5, 5, 5]),
                ("LEFTPADDING", (0, 0), (-1, -1), 7),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    return t


def grid(tiles: list[Any], widths: list[float], gap: float = 5) -> Table:
    t = Table([tiles], colWidths=widths)
    t.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), gap),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    return t


def section(no: int, tag: str, title: str, lead: str | None = None) -> list[Any]:
    out = [SectionTag(no, tag), Spacer(1, 8), Paragraph(esc(title), "title"), Spacer(1, 4)]
    return out + ([Paragraph(esc(lead), "lead"), Spacer(1, 8)] if lead else [])


class Numbered(canvas.Canvas):
    def __init__(self, *a: Any, **k: Any) -> None:
        super().__init__(*a, **k)
        self._saved: list[dict[str, Any]] = []

    def showPage(self) -> None:
        self._saved.append(dict(self.__dict__))
        self._startPage()

    def save(self) -> None:
        total = len(self._saved)
        for state in self._saved:
            self.__dict__.update(state)
            self.setFont("F", 6.4)
            self.setFillColor(MUTE)
            self.drawCentredString(PW * 0.43, 24, f"Page {self._pageNumber} of {total}")
            super().showPage()
        super().save()


class Metrics:
    """Reads one snapshot's metrics; ``show`` prints a value, ``Not available`` or ``x *`` and keeps the
    reasons of partial values for the note under the card."""

    def __init__(self, report: dict[str, Any], currency: str) -> None:
        self.m: dict[str, dict[str, Any]] = report.get("metrics") or {}
        self.currency = currency
        self.notes: list[str] = []

    def get(self, rule: str) -> dict[str, Any]:
        return self.m.get(rule) or {"rule": rule, "status": "unavailable", "reason": "Not calculated."}

    def value(self, rule: str) -> Any:
        return self.get(rule).get("value")

    def show(self, rule: str, fmt: Callable[[Any], str] = str, label: str = "") -> str:
        r = self.get(rule)
        if r.get("value") is None:
            return "Not scorable" if r.get("status") == "not_scorable" else NA
        text = fmt(r["value"])
        if r.get("status") == "partial":
            self.notes.append(
                f"* {label or r.get('key', rule)}: {r.get('reason') or 'partial data'} ({rule})."
            )
            return text + " *"
        return text

    def inr(self, x: float | None, dec: int = 2) -> str:
        return "—" if x is None else f"{self.currency}{x:,.{dec}f}"

    def flush(self) -> list[Any]:
        out = [Paragraph(esc(n), "note") for n in self.notes]
        self.notes = []
        return out


# Stored fuel values are upper-case codes; "BEV".title() printed "Bev".
FUEL_NAMES = {"BEV": "Electric (BEV)", "PHEV": "Plug-in Hybrid", "HEV": "Hybrid", "CNG": "CNG", "LPG": "LPG"}


def _fuel(value: Any) -> str:
    text = str(value or "").strip()
    return FUEL_NAMES.get(text.upper(), text.title()) if text else NA


def _cover(start: Any, end: Any, on: str) -> str:
    """A cover's dates and whether it is active on the report date ``on`` (YYYY-MM-DD)."""
    if not (start or end):
        return NA
    when = f"{d(start)} to {d(end)}" if start and end else f"From {d(start)}" if start else f"Until {d(end)}"
    if not end or not on:
        return when
    state = (
        "Expired"
        if str(end)[:10] < on[:10]
        else "Not started"
        if start and str(start)[:10] > on[:10]
        else "Active"
    )
    return f"{when} ({state})"  # kv() escapes its values: no markup here


def _page1(veh: dict[str, Any], on: str = "") -> list[Any]:
    fuel = _fuel(veh.get("fuel_type"))
    plate = Table(
        [[P("IND", "k"), Paragraph(f"<b>{esc(val(veh.get('registration_number')))}</b>", "plate")]],
        colWidths=[24, 118],
        style=[
            ("BOX", (0, 0), (-1, -1), 0.8, NAVY),
            ("ROUNDEDCORNERS", [3, 3, 3, 3]),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ],
    )
    category = veh.get("vehicle_category")
    title = Table(
        [
            [
                [
                    Paragraph(esc(veh.get("make") or "Make not recorded"), "make"),
                    Paragraph(esc(val(veh.get("model"))), "model"),
                    Spacer(1, 6),
                    Paragraph(
                        f"{esc(val(veh.get('variant')))}&nbsp;&nbsp;|&nbsp;&nbsp;{esc(fuel)}&nbsp;&nbsp;|&nbsp;&nbsp;"
                        f"{esc(val(veh.get('model_year')))}",
                        "sub",
                    ),
                    Spacer(1, 8),
                    plate,
                    Spacer(1, 6),
                    Pill(str(category) if category else f"Vehicle category: {NA}", "#eceff4", "#5d6b82"),
                ],
                Table(
                    [[P("Vehicle image not available", "ctr")]],
                    colWidths=[W * 0.46],
                    rowHeights=[130],
                    style=[
                        ("BACKGROUND", (0, 0), (-1, -1), CARD),
                        ("ROUNDEDCORNERS", [8, 8, 8, 8]),
                        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ],
                ),
            ]
        ],
        colWidths=[W * 0.52, W * 0.48],
        style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)],
    )
    cc = veh.get("engine_capacity_cc")
    engine = NA if cc is None else f"{cc} cc"
    strip = Table(
        [
            [
                [P(a, "k"), P(esc(b), "v")]
                for a, b in (
                    ("Body Type", val(veh.get("body_type"))),
                    ("Fuel Type", fuel),
                    ("Transmission", val(veh.get("transmission"))),
                    ("Engine Capacity", engine),
                    ("Manufacture Year", val(veh.get("model_year"))),
                )
            ]
        ],
        colWidths=[W / 5] * 5,
    )
    strip.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.6, LINE),
                ("ROUNDEDCORNERS", [6, 6, 6, 6]),
                ("LINEAFTER", (0, 0), (-2, -1), 0.5, LINE),
                ("LEFTPADDING", (0, 0), (-1, -1), 12),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    cw3 = (W - 12) / 3

    def small_card(title: str, rows: list[tuple[str, Any]]) -> Table:
        top = Table(
            [[Chip(), Paragraph(f"<b>{esc(title)}</b>", "h")]],
            colWidths=[22, cw3 - 38],
            style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)],
        )
        t = Table([[top], [kv(rows, [58, cw3 - 16 - 58])]], colWidths=[cw3])
        t.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), CARD),
                    ("BOX", (0, 0), (-1, -1), 0.6, LINE),
                    ("ROUNDEDCORNERS", [7, 7, 7, 7]),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.5, LINE),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                    ("TOPPADDING", (0, 0), (-1, 0), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, 0), 7),
                    ("BOTTOMPADDING", (0, 1), (-1, 1), 10),
                ]
            )
        )
        return t

    state_rto = (
        NA
        if not (veh.get("registration_state") or veh.get("rto"))
        else f"{val(veh.get('registration_state'))} / {val(veh.get('rto'))}"
    )
    three = Table(
        [
            [
                small_card(
                    "Ownership Details",
                    [
                        ("Owner Name", mask(veh.get("customer_name"))),
                        ("Number of Owners", val(veh.get("ownership_sequence"))),
                        ("Ownership Type", val(veh.get("ownership_type"))),
                    ],
                ),
                small_card(
                    "Financer Details",
                    [
                        ("Financer Name", val(veh.get("financer_name"))),
                        ("Financing Status", val(veh.get("financing_status"))),
                        ("Loan Type", val(veh.get("loan_type"))),
                    ],
                ),
                small_card(
                    "Registration Details",
                    [
                        ("Registration Number", val(veh.get("registration_number"))),
                        ("Registration Date", d(veh.get("registration_date"))),
                        ("State / RTO", state_rto),
                        ("RC Status", val(veh.get("rc_status"))),
                        ("First delivery to owner", d(veh.get("original_delivery_date"))),
                    ],
                ),
            ]
        ],
        colWidths=[cw3 + 6] * 3,
        style=[
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ],
    )
    col = (W - 16) / 3
    spec = Table(
        [
            [
                kv(
                    [
                        ("Make", val(veh.get("make"))),
                        ("Model", val(veh.get("model"))),
                        ("Variant", val(veh.get("variant"))),
                        ("Body Type", val(veh.get("body_type"))),
                    ],
                    [44, col - 52],
                ),
                kv(
                    [
                        ("Fuel Type", fuel),
                        ("Transmission", val(veh.get("transmission"))),
                        ("Engine Capacity", engine),
                        ("Seating Capacity", val(veh.get("seating_capacity"))),
                    ],
                    [54, col - 62],
                ),
                kv(
                    [
                        ("Manufacture Year", val(veh.get("model_year"))),
                        ("Engine Number", val(veh.get("engine_number"))),
                        ("Chassis / VIN Number", val(veh.get("vin"))),
                        ("Color", val(veh.get("color"))),
                    ],
                    [56, col - 64],
                ),
            ]
        ],
        colWidths=[col + 2] * 3,
        style=[
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("LINEAFTER", (0, 0), (-2, -1), 0.5, LINE),
        ],
    )
    return [
        SectionTag(1, "Vehicle Overview"),
        Spacer(1, 10),
        title,
        Spacer(1, 12),
        strip,
        Spacer(1, 12),
        three,
        Spacer(1, 12),
        card(
            "Key Specifications",
            spec,
            "Technical and physical details of the vehicle as per available records.",
        ),
        Spacer(1, 12),
        card(
            "Sale, Warranty & Plans",
            kv(
                [
                    ("Selling Dealer", val(veh.get("selling_dealer_name"))),
                    ("Dealer Location", val(veh.get("selling_dealer_city"))),
                    (
                        "Basic Warranty",
                        _cover(veh.get("warranty_start_date"), veh.get("warranty_end_date"), on),
                    ),
                    (
                        "Extended Warranty",
                        _cover(
                            veh.get("extended_warranty_start_date"), veh.get("extended_warranty_end_date"), on
                        ),
                    ),
                    ("RSA Plan", _cover(veh.get("rsa_start_date"), veh.get("rsa_end_date"), on)),
                ],
                [90, W - 122],
            ),
            "As printed on the dealer file; the status is on the report date.",
        ),
        Spacer(1, 8),
        Paragraph(
            "Registry details (registration date, RTO, RC status, owners, financer, body type, transmission, "
            "engine) are not "
            "printed on dealer service files and need a Vahan/RTO lookup. Owner name is masked.",
            "note",
        ),
        PageBreak(),
    ]


def _page2(mx: Metrics) -> list[Any]:
    span = mx.get("DM-005")
    span_text = (
        ymd(span["first_date"], span["latest_date"])
        if span.get("first_date")
        else mx.show("DM-005", lambda v: f"{v} days")
    )
    out = section(
        2,
        "Service Summary & Intelligence",
        "Service Summary",
        "Key metrics from the recorded service history, calculated with the SHMS rulebook.",
    )
    out += [
        card(
            "Service Overview",
            figures(
                [
                    ("Total Recorded Services", mx.show("DM-001"), "Distinct service events"),
                    (
                        "First Recorded Odometer",
                        mx.show("DM-002", km, "First recorded odometer"),
                        "Earliest valid reading",
                    ),
                    (
                        "Latest Recorded Odometer",
                        mx.show("DM-003", km, "Latest recorded odometer"),
                        "Most recent valid reading",
                    ),
                    (
                        "Average Service Interval",
                        mx.show("DM-004", km, "Average service interval"),
                        "Between consecutive readings",
                    ),
                    ("Service History Span", span_text, "From first to latest service date"),
                ],
                IW,
            ),
            "Core metrics derived from available and validated service records.",
        ),
        *mx.flush(),
        Spacer(1, 8),
    ]
    work = mx.value("DM-010") or []
    left = kv(
        [
            ("Service Date", d(mx.value("DM-006"))),
            ("Odometer Reading", mx.show("DM-007", km)),
            ("Service Type", mx.show("DM-008")),
            ("Service Centre", mx.show("DM-009")),
        ],
        [60, 130],
    )
    work_t = Table(
        [[P("Work Performed (as per records)", "v")]]
        + [[Paragraph("• " + esc(x), "body")] for x in work]
        + ([] if work else [[P(esc(mx.get("DM-010").get("reason") or NA), "body")]]),
        colWidths=[IW - 205],
        style=[
            ("BACKGROUND", (0, 0), (-1, -1), colors.white),
            ("BOX", (0, 0), (-1, -1), 0.5, LINE),
            ("LINEBELOW", (0, 0), (-1, -2), 0.4, LINE),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ],
    )
    out += [
        card(
            "Latest Service Details",
            Table(
                [[left, work_t]],
                colWidths=[200, IW - 200],
                style=[("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)],
            ),
        ),
        Spacer(1, 8),
    ]
    hw, q, t3 = (IW - 8) / 2, (IW - 15) / 4, (IW - 10) / 3
    by_type = mx.value("DM-019") or {}
    types_tbl = Table(
        [[P(t, "k"), P(f"<b>{c}</b>")] for t, c in by_type.items() if c] or [[P(NA, "k"), ""]],
        colWidths=[t3 - 40, 28],
    )
    types_tbl.setStyle(
        TableStyle(
            [
                ("LINEBELOW", (0, 0), (-1, -2), 0.4, LINE),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]
        )
    )
    types_box = Table(
        [[[P("Service Types (by count)", "k"), Spacer(1, 3), types_tbl]]],
        colWidths=[t3 - 6],
        style=[
            ("BACKGROUND", (0, 0), (-1, -1), colors.white),
            ("BOX", (0, 0), (-1, -1), 0.5, LINE),
            ("ROUNDEDCORNERS", [5, 5, 5, 5]),
            ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ],
    )
    avg, cpk = mx.get("DM-011"), mx.get("DM-012")
    avg_sub = (
        f"{mx.inr(avg.get('numerator'), 0)} ÷ {avg.get('denominator')} recorded services"
        if avg.get("value") is not None
        else avg.get("reason") or ""
    )
    cpk_sub = (
        f"{mx.inr(cpk.get('numerator'), 0)} ÷ {km(cpk.get('denominator'))}"
        if cpk.get("value") is not None
        else cpk.get("reason") or ""
    )
    add = [
        grid(
            [
                tile(
                    "Average Service Cost",
                    mx.show("DM-011", mx.inr, "Average service cost"),
                    avg_sub,
                    hw - 5,
                    SOFT,
                ),
                tile(
                    "Cost per km",
                    mx.show("DM-012", lambda v: mx.inr(v) + " / km", "Cost per km"),
                    cpk_sub,
                    hw - 5,
                    SOFT,
                ),
            ],
            [hw, hw],
        ),
        Spacer(1, 5),
        grid(
            [
                tile(
                    "Total Distance Covered",
                    mx.show("DM-013", km),
                    "Latest odometer - first odometer reading",
                    q - 5,
                ),
                tile(
                    "Average Time Between Services",
                    mx.show("DM-014", lambda v: f"{round(v)} days", "Average time between services"),
                    "Based on valid service dates",
                    q - 5,
                ),
                tile(
                    "Total Parts Replaced",
                    mx.show("DM-015", lambda v: f"{v:g}", "Total parts replaced"),
                    "Replaced parts, fluids excluded",
                    q - 5,
                ),
                tile("Unique Components Replaced", mx.show("DM-016"), "Distinct components", q - 5),
            ],
            [q] * 4,
        ),
        Spacer(1, 5),
        grid(
            [
                tile(
                    "Total Recorded Service Cost",
                    mx.show("DM-017", mx.inr, "Total recorded service cost"),
                    "Sum of invoice totals",
                    t3 - 5,
                ),
                tile(
                    "Distinct Service Centres",
                    mx.show("DM-018", label="Distinct service centres"),
                    "Based on dealer code, else name",
                    t3 - 5,
                ),
                types_box,
            ],
            [t3] * 3,
        ),
    ]
    return [*out, card("Additional Service Metrics", add), *mx.flush(), PageBreak()]


def _page3(mx: Metrics) -> list[Any]:
    out = section(
        3,
        "Service History Timeline",
        "Service History Timeline",
        "Chronological view of all available service records.",
    )
    rows: list[list[Any]] = [
        [
            P(t, "th")
            for t in (
                "",
                "Date (newest first)",
                "Odometer Reading",
                "Service Type",
                "Key Work Performed",
                "Service Centre",
                "Billing Type",
                f"Amount ({mx.currency.strip()})",
            )
        ]
    ]
    years: dict[int, list[int]] = {}
    for v in mx.value("DM-020") or []:
        y = v["year"]
        rows.append(
            [
                P(f"<b>{y}</b>", "cellb") if y not in years else "",
                P(d(v["service_date"])),
                P(km(v["odometer"])),
                pill(v["service_type"]),
                [Paragraph("• " + esc(x)) for x in (v["key_work"] or [])[:3]],
                P(esc(v["dealer_name"] or NA)),
                P(
                    f"<b>{esc(v['settlement_type'] or NA)}</b>"
                    + "".join(f"<br/>+ {esc(b)} lines" for b in v.get("line_billing") or [])
                ),
                P(num(v["total_invoice_amount"])),
            ]
        )
        years.setdefault(y, []).append(len(rows) - 1)
    last = len(rows)
    rows.append(
        [
            P(""),
            "",
            "",
            "",
            Paragraph("<b>Total Service Cost</b>", "right"),
            "",
            "",
            P(f"<b>{mx.show('DM-017', mx.inr)}</b>", "cellb"),
        ]
    )
    extra: list[Any] = [
        ("ALIGN", (7, 1), (7, -1), "RIGHT"),
        ("BACKGROUND", (0, last), (-1, last), CARD),
        ("SPAN", (0, last), (3, last)),
        ("SPAN", (4, last), (6, last)),
        ("VALIGN", (0, 1), (-1, -2), "MIDDLE"),
    ]
    for rs in years.values():
        if len(rs) > 1:
            extra.append(("SPAN", (0, rs[0]), (0, rs[-1])))
        extra.append(("BACKGROUND", (0, rs[0]), (0, rs[-1]), colors.HexColor("#f1f6fd")))
    out += [table(rows, [34, 56, 50, 66, 128, 64, 62, 59], extra=tuple(extra), pad=2.6), Spacer(1, 6)]
    undated = mx.get("DM-020").get("undated") or []
    if undated:
        out.append(
            Paragraph(
                f"{len(undated)} visit(s) have no valid date and are not placed on the timeline (DM-020).",
                "note",
            )
        )
    legend = Table(
        [[P("<b>Service Type Legend</b>")] + [pill(t) for t in PILLS]],
        colWidths=[80] + [(W - 100) / 5] * 5,
        style=[
            ("BACKGROUND", (0, 0), (-1, -1), CARD),
            ("BOX", (0, 0), (-1, -1), 0.5, LINE),
            ("ROUNDEDCORNERS", [5, 5, 5, 5]),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ],
    )
    amounts = "Amounts are invoice totals including tax. “—” means no amount is recorded, not a free visit."
    return [*out, legend, Spacer(1, 4), *mx.flush(), Paragraph(amounts, "note"), PageBreak()]


def _page4(mx: Metrics) -> list[Any]:
    out = section(
        4,
        "Repair & Component Intelligence",
        "Repair & Component Intelligence",
        "Repairs, component replacements, repeat repairs, labour and parts expenditure where available.",
    )
    out += [
        card(
            "A. Repair Overview",
            figures(
                [
                    ("Total Repair Events Recorded", mx.show("DM-021"), ""),
                    ("Distinct Components with Intervention", mx.show("DM-022"), ""),
                    ("Routine Maintenance Events", mx.show("DM-023"), ""),
                    ("Non-routine Repair Events", mx.show("DM-024"), ""),
                    ("Events with Parts Records", mx.show("DM-025"), mx.get("DM-025").get("scope") or ""),
                    ("Events with Labour Records", mx.show("DM-026"), mx.get("DM-026").get("scope") or ""),
                ],
                IW,
            ),
        ),
        *mx.flush(),
        Spacer(1, 10),
    ]
    out += [
        head("B. Component Intervention Register"),
        Paragraph(
            "Parts and Labour are the component's own line amounts; “—” where the record has none. "
            "A visit's bill is never "
            "copied onto each component (rulebook DM-031); what no line names stays with the visit total.",
            "note",
        ),
        Spacer(1, 4),
    ]
    rows: list[list[Any]] = [
        [
            P(t, "th")
            for t in (
                "#",
                "Component / System",
                "Date",
                "Odometer",
                "Action",
                "Event Type",
                "Billing Type",
                "Source",
                "Parts",
                "Labour",
                "Total",
            )
        ]
    ]
    for i, r in enumerate(mx.value("DM-027") or [], 1):
        rows.append(
            [
                P(i),
                P(esc(r["label"])),
                P(d(r["service_date"])),
                P(km(r["odometer"])),
                P(esc(" + ".join(r["actions"]))),
                P(esc(r["service_type"] or "Unclassified")),
                P(f"<b>{esc(r['settlement_type'] or NA)}</b>"),
                P("Service Record"),
                P(num(r["parts_amount"])),
                P(num(r["labour_amount"])),
                P(num(r["total_amount"])),
            ]
        )
    if len(rows) == 1:
        rows.append([P("—"), P("No component interventions recorded"), *[P("—")] * 9])
    out += [table(rows, [20, 80, 48, 44, 38, 46, 54, 40, 49, 50, 50], zebra=True, pad=2.2), Spacer(1, 10)]
    out += [head("C. Repeat Repair Patterns"), Spacer(1, 4)]
    rows = [
        [
            P(t, "th")
            for t in (
                "Component / System",
                "Interventions",
                "Dates",
                "Mileage Between Events",
                "Actions",
                "Billing Type",
            )
        ]
    ]
    for g in mx.value("DM-032") or []:
        rows.append(
            [
                P(esc(g["label"])),
                P(g["count"]),
                P(", ".join(d(x) for x in g["dates"])),
                P("; ".join(km(x) for x in g["mileage_between"])),
                P(", ".join(f"{a} ({(x or '')[:4]})" for a, x in zip(g["actions"], g["dates"], strict=True))),
                P(f"<b>{esc(' / '.join(g['billing']))}</b>"),
            ]
        )
    if len(rows) == 1:
        rows.append([P("No component has two or more recorded interventions"), "", "", "", "", ""])
    out += [table(rows, [92, 48, 150, 92, 90, 47], zebra=True), Spacer(1, 10)]
    top = mx.value("DM-042") or {}
    out += [
        KeepTogether(
            [
                head("D. Parts, Labour & Expenditure (repairs only)"),
                Spacer(1, 4),
                grid(
                    [
                        tile(
                            "Total Expenditure",
                            mx.show("DM-037", mx.inr, "Repair expenditure"),
                            f"Across {mx.value('DM-021') or 0} repair events",
                            118,
                            SOFT,
                        ),
                        tile(
                            "Parts Cost",
                            mx.show("DM-038", mx.inr, "Repair parts cost"),
                            "Pre-tax subtotal",
                            96,
                        ),
                        tile(
                            "Labour Cost",
                            mx.show("DM-039", mx.inr, "Repair labour cost"),
                            "Pre-tax subtotal",
                            96,
                        ),
                        tile(
                            "Average Repair Cost",
                            mx.show("DM-040", mx.inr, "Average repair cost"),
                            "Per repair event",
                            96,
                        ),
                        tile(
                            "Highest Repair Event",
                            mx.show("DM-041", mx.inr),
                            f"({d(top.get('service_date'))})" if top else "",
                            96,
                        ),
                    ],
                    [123, 101, 101, 101, 93],
                ),
                Spacer(1, 5),
            ]
        )
    ]
    rows = [[P(t, "th") for t in ("Date", "Key Work", "Parts", "Labour", "Total incl. tax")]]
    for v in sorted(mx.get("DM-037").get("events") or [], key=lambda v: -(v["total_invoice_amount"] or 0)):
        rows.append(
            [
                P(d(v["service_date"])),
                P(esc(", ".join(v["key_work"]))),
                P(num(v["total_parts_amount"])),
                P(num(v["total_labor_amount"])),
                P(f"<b>{num(v['total_invoice_amount'])}</b>"),
            ]
        )
    taxed = "Parts and labour are pre-tax subtotals; the total includes tax, so the three do not sum."
    return [
        *out,
        table(rows, [58, 233, 60, 60, 108], zebra=True),
        *mx.flush(),
        Paragraph(taxed, "note"),
        PageBreak(),
    ]


def _page5(mx: Metrics) -> list[Any]:
    out = section(
        5,
        "Accident & Body Repair Assessment",
        "Accident & Body Repair Assessment",
        "Assessment based on documented service records, body repairs and related entries.",
    )
    count = mx.value("DM-043") or 0
    banner = (
        f"{count} accident / body repair event{'s' if count > 1 else ''} recorded"
        if count
        else "No accident / body repair events recorded in available records"
    )
    by_view = mx.value("DM-044") or {}
    empty = mx.value("DM-046") or {}
    cells = []
    for view in ("front", "rear", "top", "left", "right"):
        panels = by_view.get(view) or []
        text = (
            ", ".join(f"{p['panel']} ({' + '.join(p['actions'])})" for p in panels) or empty.get(view) or NA
        )
        cells.append(
            [
                Spacer(1, 38),
                Paragraph(f"<b>{view.title()} View</b>", "view"),
                Spacer(1, 3),
                Paragraph(esc(text), "ctr"),
                Spacer(1, 30),
            ]
        )
    vrow = Table(
        [cells],
        colWidths=[IW / 5] * 5,
        style=[("LINEAFTER", (0, 0), (-2, -1), 0.5, LINE), ("VALIGN", (0, 0), (-1, -1), "TOP")],
    )
    out += [
        card(
            "Accident / Body Repair Overview",
            [
                Paragraph(
                    "Body panels with a recorded repair, replacement or paint entry are listed per view. "
                    "“No recorded body work” means the "
                    "uploaded records show none; it does not state the vehicle is undamaged (DM-046).",
                    "hs",
                ),
                Spacer(1, 6),
                Paragraph(f"<b>{esc(banner)}</b>", "banner"),
                Spacer(1, 8),
                vrow,
            ],
        ),
        Spacer(1, 10),
    ]
    rows: list[list[Any]] = [
        [
            P(t, "th")
            for t in (
                "#",
                "Date",
                "Odometer Reading",
                "Area / Panel",
                "Action Recorded",
                "Service Centre",
                "Billing Type",
            )
        ]
    ]
    body = [r for r in mx.value("DM-027") or [] if r.get("body_panel")]
    for i, r in enumerate(body, 1):
        rows.append(
            [
                P(i),
                P(d(r["service_date"])),
                P(km(r["odometer"])),
                P(esc(r["body_panel"])),
                P(esc(" + ".join(r["actions"]))),
                P(esc(r["dealer_name"] or NA)),
                P(f"<b>{esc(r['settlement_type'] or NA)}</b>"),
            ]
        )
    if not body:
        rows.append(
            [
                P("—"),
                P("—"),
                P("—"),
                P("No accident or body repair entries in the uploaded records"),
                P("—"),
                P("—"),
                P("—"),
            ]
        )
    unmapped = mx.get("DM-044").get("location_not_mapped") or []
    note = (
        [Paragraph(f"Location not mapped: {esc(', '.join(p['panel'] for p in unmapped))}.", "note")]
        if unmapped
        else []
    )
    events = table(rows, [18, 60, 70, 110, 80, 100, 81])
    return [*out, head("Accident / Body Repair Events"), Spacer(1, 4), events, *note, PageBreak()]


def _page6_7(mx: Metrics, report: dict[str, Any]) -> list[Any]:
    veh = report.get("vehicle") or {}
    weights = report.get("weights") or {
        "maintenance_weight": 0.4,
        "odometer_weight": 0.25,
        "repair_weight": 0.35,
    }
    overall = mx.get("DM-053")
    score_text = f"{overall['display']}" if overall.get("value") is not None else "Not scorable"
    band = mx.value("DM-054")
    out = section(
        6,
        "Vehicle Health Score",
        "Vehicle Health Score",
        "A single score based on condition-related signals and maintenance patterns from available service "
        "records.",
    )
    why = band or overall.get("reason") or ""
    ring = Table(
        [
            [
                Ring(140, score_text, "out of 100"),
                Paragraph(
                    esc(why)
                    + " The score is not a mechanical inspection and does not predict future performance.",
                    "ring",
                ),
                Table(
                    [
                        [P(a, "k"), P(f"<b>{esc(b)}</b>")]
                        for a, b in (
                            ("Make", val(veh.get("make"))),
                            ("Model", val(veh.get("model"))),
                            ("Variant", val(veh.get("variant"))),
                            ("Fuel Type", _fuel(veh.get("fuel_type"))),
                            ("Registration Date", d(veh.get("registration_date"))),
                        )
                    ],
                    colWidths=[52, 82],
                    style=[
                        ("LINEBELOW", (0, 0), (-1, -2), 0.4, LINE),
                        ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                        ("TOPPADDING", (0, 0), (-1, -1), 4),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                    ],
                ),
            ]
        ],
        colWidths=[155, 170, IW - 325],
        style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE")],
    )
    out += [card("Overall Score", ring), Spacer(1, 10)]
    dims = (
        (
            "DM-047",
            "Maintenance consistency",
            "maintenance_weight",
            "Recorded service intervals compared with an applicable maintenance schedule.",
        ),
        (
            "DM-048",
            "Odometer consistency",
            "odometer_weight",
            "Chronological consistency of recorded odometer readings, where verifiable.",
        ),
        (
            "DM-049",
            "Repair & component indicators",
            "repair_weight",
            "Assessment of documented repair and component interventions based on defined rules.",
        ),
    )
    rows = []
    for rule, title, weight, desc in dims:
        dim = mx.get(rule)
        shown = f"{dim['value']:.0f}" if dim.get("value") is not None else "—"
        rows.append(
            [
                [
                    Paragraph(
                        f"<b>{esc(title)}</b>&nbsp;&nbsp;"
                        f"<font size=5.6 color='#0a6cff'>{weights[weight]:.0%} weight</font>",
                        "h",
                    ),
                    Paragraph(esc(desc), "hs"),
                ],
                [
                    Paragraph(f"{shown} <font size=7 color='#6c7a91'>/ 100</font>", "score"),
                    Paragraph(esc(dim.get("reason") or ""), "hs"),
                ],
            ]
        )
    out += [
        card(
            "Dimension Scores",
            Table(
                rows,
                colWidths=[IW * 0.5, IW * 0.5 - 6],
                style=[
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                    ("BOX", (0, 0), (-1, -1), 0.5, LINE),
                    ("LINEBELOW", (0, 0), (-1, -2), 0.5, LINE),
                    ("TOPPADDING", (0, 0), (-1, -1), 9),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
                ],
            ),
            "The overall score is a weighted average of the assessed dimensions.",
        ),
        Spacer(1, 10),
    ]
    cov = report.get("coverage") or {}
    anomalies = mx.get("DM-048").get("anomalies") or []
    evidence = Table(
        [
            [P(a), P(b, "cellb")]
            for a, b in (
                ("Dated visits with odometer", f"{cov.get('with_odometer', 0)} of {cov.get('events', 0)}"),
                ("Odometer anomalies found", str(len(anomalies))),
                ("Repair visits", f"{mx.value('DM-021') or 0} of {cov.get('events', 0)}"),
                (
                    "Visits with invoice amount",
                    f"{cov.get('with_invoice_amount', 0)} of {cov.get('events', 0)}",
                ),
            )
        ],
        colWidths=[IW * 0.3, IW * 0.17],
        style=[
            ("LINEBELOW", (0, 0), (-1, -2), 0.4, LINE),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ],
    )
    bullets = [
        Paragraph("• " + esc(t), "body")
        for t in (
            "The score is derived from available service records using defined and versioned rules.",
            "It is not a mechanical inspection, diagnostic or a prediction that the vehicle will fail.",
            "Missing records do not automatically result in a lower score. Only supported indicators, as per "
            "defined rules, are considered.",
        )
    ]
    out += [
        card(
            "About the Vehicle Health Score",
            Table(
                [[bullets, [P("<b>Evidence available</b>"), Spacer(1, 2), evidence]]],
                colWidths=[IW / 2, IW / 2 - 4],
                style=[("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)],
            ),
        ),
        PageBreak(),
    ]
    out += section(
        7,
        "Score Methodology",
        "How the Vehicle Health Score is Calculated",
        "The score is based on defined rules applied to available service records. "
        "It reflects condition-related signals "
        "and maintenance patterns from the records and is not a mechanical inspection.",
    )
    parts = []
    for rule, title, weight, _ in dims:
        contribution = mx.get({"DM-047": "DM-050", "DM-048": "DM-051", "DM-049": "DM-052"}[rule])
        weighted = f"{contribution['value']:.1f}" if contribution.get("value") is not None else "—"
        parts += [
            [
                P(title, "k"),
                Paragraph(f"<b>{weights[weight]:.0%}</b>", "big"),
                P(f"Weighted score: {weighted}", "k"),
            ],
            P("+", "ctr"),
        ]
    parts[-1] = P("=", "ctr")
    framework = Table(
        [[*parts, [P("Overall Vehicle Health Score", "k"), Paragraph(f"<b>{esc(score_text)}</b>", "h")]]],
        colWidths=[92, 14, 92, 14, 100, 14, IW - 326],
        style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE")],
    )
    out += [
        card(
            "Scoring Framework",
            framework,
            "Overall = weighted average of the three dimensions (rulebook DM-050…053).",
        ),
        Spacer(1, 8),
    ]
    notes = Table(
        [
            [
                [
                    P("<b>Service history-based score</b>"),
                    P("Derived from recorded service history using defined rules; not an inspection.", "hs"),
                ],
                [
                    P("<b>Data availability</b>"),
                    P(
                        "Subject to the accuracy, completeness and consistency of the available records.",
                        "hs",
                    ),
                ],
                [
                    P("<b>No prediction</b>"),
                    P("Does not predict future performance or guarantee the vehicle will not fail.", "hs"),
                ],
                [
                    P("<b>Versioned methodology</b>"),
                    P(
                        esc(
                            f"Rulebook {report.get('rule_version')}, "
                            f"configuration {report.get('config_version')}."
                        ),
                        "hs",
                    ),
                ],
            ]
        ],
        colWidths=[IW / 4] * 4,
        style=[
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LINEAFTER", (0, 0), (-2, -1), 0.5, LINE),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ],
    )
    return [*out, card("Important Notes", notes), PageBreak()]


def _page8(report: dict[str, Any]) -> list[Any]:
    out = section(
        8,
        "Data Notes",
        "Data Notes & Review Flags",
        "What the rulebook checks found in the records behind this report.",
    )
    rows: list[list[Any]] = [[P(t, "th") for t in ("Severity", "Rule", "Check", "Message")]]
    order = {"critical": 0, "warning": 1, "info": 2}
    for w in sorted(report.get("warnings") or [], key=lambda w: (order.get(w["severity"], 3), w["code"])):
        rows.append([P(w["severity"].title()), P(w.get("rule") or ""), P(w["code"]), P(esc(w["message"]))])
    if len(rows) == 1:
        rows.append([P("—"), P(""), P("No warnings"), P("")])
    out += [table(rows, [48, 40, 110, W - 198], zebra=True, pad=4), Spacer(1, 10)]
    cov = report.get("coverage") or {}
    for text in (
        f"Report {report.get('report_id')} was calculated on {d(report.get('cutoff'))} "
        f"with rulebook {report.get('rule_version')} "
        f"(configuration {report.get('config_version')}) from {cov.get('events', 0)} recorded visit(s).",
        "Values marked * are partial: calculated from the records that have the data, "
        "with the reason under the card.",
        "“Not available” means the records do not hold what the metric needs; it is never printed as 0.",
        "Registry details (registration date, RTO, RC status, owners, financer) need a Vahan/RTO lookup.",
    ):
        out += [Paragraph("• " + esc(text), "body"), Spacer(1, 3)]
    return out


def render(report: dict[str, Any]) -> bytes:
    """PDF bytes for one stored report snapshot."""
    currency = fonts()
    styles()
    mx = Metrics(report, currency)
    report_id = str(report.get("report_id") or "")
    generated = d(str(report.get("generated_at") or report.get("cutoff") or ""))

    def furniture(c: Any, _doc: Any) -> None:
        c.saveState()
        logo = Logo()
        logo.canv = c
        c.translate(MX, PH - 56)
        logo.draw()
        c.restoreState()
        c.setStrokeColor(LINE)
        c.setLineWidth(0.6)
        c.line(MX + 56, PH - 58, MX + 56, PH - 33)
        c.setFillColor(NAVY)
        c.setFont("FB", 7.6)
        c.drawString(MX + 66, PH - 44, "Vehicle Service History Report")
        c.setFillColor(MUTE)
        c.setFont("F", 5.6)
        c.drawString(MX + 66, PH - 52, "Trusted records. Clear insights. Informed decisions.")
        bx = PW - MX - 118
        c.setFillColor(CARD)
        c.setStrokeColor(LINE)
        c.roundRect(bx, PH - 58, 118, 26, 6, stroke=1, fill=1)
        c.setFillColor(MUTE)
        c.setFont("F", 5.4)
        c.drawString(bx + 10, PH - 43, "Report ID")
        c.setFillColor(NAVY)
        c.setFont("FB", 6.6)
        c.drawString(bx + 10, PH - 53, report_id)
        c.setStrokeColor(LINE)
        c.line(MX, PH - 66, PW - MX, PH - 66)
        c.line(MX, 38, PW - MX, 38)
        c.setFillColor(MUTE)
        c.setFont("F", 4.6)
        c.drawRightString(
            PW - MX,
            28,
            "The Report is the aggregation of service records uploaded to our platform/service(s) "
            "and information",
        )
        c.drawRightString(PW - MX, 22, f"available in them. Generated {generated}.")

    out = io.BytesIO()
    doc = BaseDocTemplate(
        out,
        pagesize=A4,
        leftMargin=MX,
        rightMargin=MX,
        topMargin=78,
        bottomMargin=46,
        title="Vehicle Service History Report",
        author="vehicle-service-history",
    )
    doc.addPageTemplates(
        [
            PageTemplate(
                id="p",
                frames=[
                    Frame(
                        MX,
                        46,
                        W,
                        PH - 124,
                        id="f",
                        leftPadding=0,
                        rightPadding=0,
                        topPadding=0,
                        bottomPadding=0,
                    )
                ],
                onPage=furniture,
            )
        ]
    )
    story = [
        *_page1(report.get("vehicle") or {}, str(report.get("generated_at") or report.get("cutoff") or "")),
        *_page2(mx),
        *_page3(mx),
        *_page4(mx),
        *_page5(mx),
        *_page6_7(mx, report),
        *_page8(report),
    ]
    doc.build(story, canvasmaker=Numbered)
    return out.getvalue()
