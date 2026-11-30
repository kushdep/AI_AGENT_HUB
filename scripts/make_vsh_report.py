"""Vahan-template (A4 portrait) Vehicle Service History PDF from a vehicle-service-history workflow output.

usage: make_report_v2.py <workflow-output.json> <out.pdf>
Only values present in the JSON are printed; everything else prints "Not available" / "—".
"""
NA_MAKE = 'Make not recorded'
import json, re, sys
from collections import OrderedDict
from datetime import date, datetime

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import (BaseDocTemplate, Flowable, Frame, KeepTogether, PageBreak, PageTemplate,
                                Paragraph as _Paragraph, Spacer, Table, TableStyle)

HN = "/System/Library/Fonts/HelveticaNeue.ttc"
pdfmetrics.registerFont(TTFont("F", HN, subfontIndex=0))
pdfmetrics.registerFont(TTFont("FM", HN, subfontIndex=10))
pdfmetrics.registerFont(TTFont("FB", HN, subfontIndex=1))
pdfmetrics.registerFontFamily("F", normal="F", bold="FB", italic="F", boldItalic="FB")

NAVY = colors.HexColor("#14284b")
BLUE = colors.HexColor("#0a6cff")
INK = colors.HexColor("#1f2d44")
MUTE = colors.HexColor("#6c7a91")
LINE = colors.HexColor("#dfe7f2")
CARD = colors.HexColor("#f6f9fd")
SOFT = colors.HexColor("#e8f1ff")
PILLS = {  # bg, fg
    "Regular Service": ("#e6f0ff", "#1a5fd0"), "Free Service": ("#e3f6ec", "#0d8a4f"),
    "Major Repair": ("#fff0d9", "#b86e00"), "Accident Repair": ("#ffe4e4", "#d02b2b"), "Other": ("#eceff4", "#5d6b82"),
}
NA = "Not available"
REPAIR_TYPES = ("Major Repair", "Accident Repair")
ROUTINE_TYPES = ("Regular Service", "Free Service")
INTERVENTIONS = ("Replaced", "Repaired", "Paint Work")
NOT_COMPONENT = (None, "Washing & Cleaning", "Other")
RANK = {"Replaced": 3, "Repaired": 2, "Paint Work": 1}

src_path, out_path = sys.argv[1], sys.argv[2]
raw = json.load(open(src_path))
data = raw.get("output", raw)
veh = data["vehicle"]
HAS_COST = any(v.get("total_invoice_amount") for v in data["service_visits"])
veh["make"] = veh.get("make") or NA_MAKE
visits = sorted(data["service_visits"], key=lambda v: (v["service_date"] or "", v["repair_order_number"] or ""))
newest = list(reversed(visits))
review = data.get("review", [])
today = date(2026, 11, 28)
REPORT_ID = "VHP-%s-001" % today.strftime("%Y%m%d")


# ---------- formatting ----------
def d(s):
    return datetime.strptime(s, "%Y-%m-%d").strftime("%d %b %Y") if s else NA


def inr(x, dec=2):
    if not HAS_COST and x == 0:
        return "Not recorded"
    return "—" if x is None else "₹" + f"{x:,.{dec}f}"


def num(x):
    return "—" if x is None else f"{x:,.2f}"


def km(x):
    return NA if x is None else f"{x:,.0f} km"


def val(x):
    return NA if x in (None, "") else str(x)


def mask(name):
    return NA if not name else " ".join(p[0] + "*" * (len(p) - 1) if i else p for i, p in enumerate(name.split()))


def ymd(a, b):
    da, db = datetime.strptime(a, "%Y-%m-%d"), datetime.strptime(b, "%Y-%m-%d")
    m = (db.year - da.year) * 12 + db.month - da.month - (1 if db.day < da.day else 0)
    y, m = divmod(m, 12)
    return f"{y} yrs {m} months"


def esc(t):
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------- numbers (rules: docs/implementation/service-history-db/report-queries.md) ----------
dated = [v for v in visits if v["service_date"]]
first_odo, last_odo = dated[0]["odometer_reading"], dated[-1]["odometer_reading"]
pairs_km = [b["odometer_reading"] - a["odometer_reading"] for a, b in zip(dated, dated[1:])
            if a["odometer_reading"] is not None and b["odometer_reading"] is not None]
pairs_days = [(datetime.strptime(b["service_date"], "%Y-%m-%d") - datetime.strptime(a["service_date"], "%Y-%m-%d")).days
              for a, b in zip(dated, dated[1:])]
odo_decreases = sum(1 for x in pairs_km if x < 0)
total_cost = sum(v["total_invoice_amount"] or 0 for v in visits)
n = len(visits)
distance = last_odo - first_odo
by_type = OrderedDict((t, 0) for t in ("Regular Service", "Free Service", "Major Repair", "Accident Repair", "Other"))
for v in visits:
    by_type[v["service_type"] or "Other"] += 1
centres = {v["dealer_code"] or v["dealer_name"] for v in visits}
replaced_lines = [(v, l) for v in visits for l in v["lines"] if l["action"] == "Replaced" and l["component"] not in NOT_COMPONENT]
parts_replaced = sum(1 for _, l in replaced_lines if l["line_type"] == "part")
unique_replaced = len({l["component"] for _, l in replaced_lines})


def comp_label(l):
    if l["body_panel"]:
        return f"Body Panel — {l['body_panel']}"
    return f"{l['component']} ({l['position']})" if l["position"] else l["component"]


interventions = []
for v in visits:
    grp = OrderedDict()
    for l in v["lines"]:
        if l["action"] in INTERVENTIONS and l["component"] not in NOT_COMPONENT:
            k = (l["component"], l["body_panel"], l["position"])
            if k not in grp or RANK[l["action"]] > RANK[grp[k]["action"]]:
                grp[k] = l
    interventions += [(v, k, l) for k, l in grp.items()]

repair_visits = [v for v in visits if v["service_type"] in REPAIR_TYPES]
rep_total = sum(v["total_invoice_amount"] or 0 for v in repair_visits)
rep_parts = sum(v["total_parts_amount"] or 0 for v in repair_visits)
rep_lab = sum(v["total_labor_amount"] or 0 for v in repair_visits)
rep_groups = OrderedDict()
for v, k, l in interventions:
    rep_groups.setdefault(k, []).append((v, l))
repeats = sorted([(k, g) for k, g in rep_groups.items() if len(g) >= 2], key=lambda kg: -len(kg[1]))

BODY_WORDS = re.compile(r"bumper|fender|wing|door|bonnet|hood|grille|headlamp|head lamp|tail ?lamp|tail ?light|windshield|boot|tailgate|quarter|roof panel|body", re.I)
names_panel = lambda l: bool(BODY_WORDS.search(" ".join(filter(None, (l["operation_description"], l["part_description"])))))
body_work = [(v, l) for v in visits for l in v["lines"] if l["body_panel"] and l["action"] in INTERVENTIONS and names_panel(l)]
body_held = [(v, l) for v in visits for l in v["lines"] if l["body_panel"] and (v, l) not in body_work]

# ---------- styles / flowables ----------
PW, PH = A4
MX = 38
W = PW - 2 * MX


def S(name, **kw):
    return ParagraphStyle(name, fontName=kw.pop("fontName", "F"), textColor=kw.pop("textColor", INK), **kw)


ST = dict(
    cell=S("cell", fontSize=6.6, leading=8.2), cellb=S("cellb", fontName="FB", fontSize=6.6, leading=8.2, textColor=NAVY),
    th=S("th", fontName="FM", fontSize=6.2, leading=7.6, textColor=MUTE), k=S("k", fontSize=6.3, leading=7.8, textColor=MUTE),
    v=S("v", fontName="FB", fontSize=7.2, leading=8.8, textColor=NAVY), ctr=S("ctr", fontSize=6.2, leading=7.6, textColor=MUTE, alignment=1),
    big=S("big", fontName="FB", fontSize=13, leading=15, textColor=NAVY, alignment=1),
    title=S("title", fontName="FB", fontSize=25, leading=29, textColor=NAVY),
    lead=S("lead", fontSize=7.6, leading=10, textColor=MUTE), h=S("h", fontName="FB", fontSize=8.4, leading=10.5, textColor=NAVY),
    hs=S("hs", fontSize=6.2, leading=7.8, textColor=MUTE), note=S("note", fontSize=6.2, leading=8, textColor=MUTE),
    body=S("body", fontSize=7, leading=9.4), bul=S("bul", fontSize=6.8, leading=9, leftIndent=8, bulletIndent=0),
)


def Paragraph(text, style):
    return _Paragraph(text, style)


P = lambda t, s="cell": Paragraph(str(t), ST[s])


class Pill(Flowable):
    def __init__(self, text, bg, fg, size=6.2):
        super().__init__()
        self.text, self.bg, self.fg, self.size = text, colors.HexColor(bg), colors.HexColor(fg), size
        self.w = pdfmetrics.stringWidth(text, "FM", size) + 12
        self.h = size + 6

    def wrap(self, aw, ah):
        return self.w, self.h

    def draw(self):
        c = self.canv
        c.setFillColor(self.bg); c.roundRect(0, 0, self.w, self.h, 3, stroke=0, fill=1)
        c.setFillColor(self.fg); c.setFont("FM", self.size); c.drawString(6, 3.4, self.text)


def pill(t):
    bg, fg = PILLS.get(t, PILLS["Other"])
    return Pill(t or "Other", bg, fg)


class Chip(Flowable):  # small blue icon tile used in card headers
    def __init__(self, s=15, glyph=None):
        super().__init__(); self.s = s

    def wrap(self, aw, ah):
        return self.s, self.s

    def draw(self):
        c = self.canv; s = self.s
        c.setFillColor(SOFT); c.roundRect(0, 0, s, s, 4, stroke=0, fill=1)
        c.setFillColor(BLUE); c.roundRect(s * .3, s * .3, s * .4, s * .4, 1.5, stroke=0, fill=1)


class Ring(Flowable):
    def __init__(self, size, text, sub):
        super().__init__(); self.size, self.text, self.sub = size, text, sub

    def wrap(self, aw, ah):
        return self.size, self.size

    def draw(self):
        c = self.canv; r = self.size / 2
        c.setStrokeColor(colors.HexColor("#e3e9f2")); c.setLineWidth(13); c.circle(r, r, r - 8, stroke=1, fill=0)
        c.setFillColor(NAVY); c.setFont("FB", 17); c.drawCentredString(r, r + 2, self.text)
        c.setFillColor(MUTE); c.setFont("F", 6.4); c.drawCentredString(r, r - 11, self.sub)


class Bar(Flowable):
    def __init__(self, width, color):
        super().__init__(); self.width, self.color = width, color

    def wrap(self, aw, ah):
        return self.width, 18

    def draw(self):
        c = self.canv
        c.setFillColor(colors.HexColor("#e3e9f2")); c.roundRect(0, 9, self.width, 5, 2.5, stroke=0, fill=1)
        c.setFillColor(MUTE); c.setFont("F", 5.4)
        for i, t in enumerate(("0", "25", "50", "75", "100")):
            x = self.width * i / 4
            c.drawCentredString(min(max(x, 3), self.width - 4), 0, t)


class Logo(Flowable):
    def wrap(self, aw, ah):
        return 40, 30

    def draw(self):
        c = self.canv
        c.setFillColor(NAVY)
        p = c.beginPath(); p.moveTo(0, 22); p.lineTo(9, 22); p.lineTo(16, 7); p.lineTo(26, 22); p.lineTo(31, 22)
        p.lineTo(17, 0); p.lineTo(14, 0); p.close(); c.drawPath(p, stroke=0, fill=1)
        c.setFillColor(BLUE)
        c.rect(31, 22, 10, 3.6, stroke=0, fill=1); c.rect(34.2, 18.8, 3.6, 10, stroke=0, fill=1)


def card(title, inner, sub=None, pad=8, bg=CARD):
    head = Table([[Chip(), [Paragraph(f"<b>{esc(title)}</b>", ST["h"])] + ([Paragraph(esc(sub), ST["hs"])] if sub else [])]],
                 colWidths=[22, W - 2 * pad - 22], style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                                                        ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)])
    t = Table([[head], [inner]], colWidths=[W])
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), bg), ("BOX", (0, 0), (-1, -1), 0.6, LINE),
                           ("ROUNDEDCORNERS", [7, 7, 7, 7]), ("LINEBELOW", (0, 0), (-1, 0), 0.5, LINE),
                           ("LEFTPADDING", (0, 0), (-1, -1), pad), ("RIGHTPADDING", (0, 0), (-1, -1), pad),
                           ("TOPPADDING", (0, 0), (-1, 0), 8), ("BOTTOMPADDING", (0, 0), (-1, 0), 7),
                           ("TOPPADDING", (0, 1), (-1, 1), 8), ("BOTTOMPADDING", (0, 1), (-1, 1), 9), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    return t


def plain_table(rows, widths, head=True, extra=(), zebra=False, font_pad=3):
    t = Table(rows, colWidths=widths, repeatRows=1 if head else 0)
    cmds = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("GRID", (0, 0), (-1, -1), 0.4, LINE),
            ("TOPPADDING", (0, 0), (-1, -1), font_pad), ("BOTTOMPADDING", (0, 0), (-1, -1), font_pad),
            ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("BACKGROUND", (0, 0), (-1, -1), colors.white)]
    if head:
        cmds.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef3fa")))
    if zebra:
        cmds.append(("ROWBACKGROUNDS", (0, 1 if head else 0), (-1, -1), [colors.white, colors.HexColor("#fafcff")]))
    t.setStyle(TableStyle(cmds + list(extra)))
    return t


def kv(rows, widths):
    t = Table([[P(a, "k"), P(esc(b), "v")] for a, b in rows], colWidths=widths)
    t.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -2), 0.4, LINE), ("TOPPADDING", (0, 0), (-1, -1), 5),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 5), ("LEFTPADDING", (0, 0), (-1, -1), 2), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    return t


def metrics(items, width, big=ST["big"]):
    cw = width / len(items)
    cells = [[[P(l, "ctr"), Spacer(1, 4), Paragraph(esc(v), big), Spacer(1, 2), P(s, "ctr")] for l, v, s in items]]
    t = Table(cells, colWidths=[cw] * len(items))
    t.setStyle(TableStyle([("LINEAFTER", (0, 0), (-2, -1), 0.5, LINE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                           ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3)]))
    return t


def tile(label, value, sub, width, bg=colors.white):
    t = Table([[[P(label, "k"), Spacer(1, 3), Paragraph(esc(value), ParagraphStyle("t", parent=ST["big"], alignment=0, fontSize=14)), Spacer(1, 1), P(sub, "k")]]],
              colWidths=[width])
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), bg), ("BOX", (0, 0), (-1, -1), 0.5, LINE), ("ROUNDEDCORNERS", [5, 5, 5, 5]),
                           ("LEFTPADDING", (0, 0), (-1, -1), 7), ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    return t


def grid(tiles, widths, gap=5):
    t = Table([tiles], colWidths=widths)
    t.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), gap), ("TOPPADDING", (0, 0), (-1, -1), 0),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 0), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    return t


class SectionTag(Flowable):
    def __init__(self, no, label):
        super().__init__(); self.no, self.label = no, label

    def wrap(self, aw, ah):
        return aw, 16

    def draw(self):
        c = self.canv
        c.setFillColor(SOFT); c.roundRect(0, 0, 20, 13, 3, stroke=0, fill=1)
        c.setFillColor(BLUE); c.setFont("FB", 7); c.drawCentredString(10, 3.6, f"{self.no:02d}")
        c.setFillColor(MUTE); c.setFont("FM", 5.6)
        x = 26
        for ch in self.label.upper():
            c.drawString(x, 4, ch); x += pdfmetrics.stringWidth(ch, "FM", 5.6) + 0.9


def section(no, tag, title, lead=None):
    out = [SectionTag(no, tag), Spacer(1, 8), Paragraph(esc(title), ST["title"]), Spacer(1, 4)]
    if lead:
        out += [Paragraph(esc(lead), ST["lead"]), Spacer(1, 8)]
    return out


class Numbered(canvas.Canvas):
    def __init__(self, *a, **k):
        super().__init__(*a, **k); self._saved = []

    def showPage(self):
        self._saved.append(dict(self.__dict__)); self._startPage()

    def save(self):
        total = len(self._saved)
        for s in self._saved:
            self.__dict__.update(s)
            self.setFont("F", 6.4); self.setFillColor(MUTE)
            self.drawCentredString(PW * 0.43, 24, f"Page {self._pageNumber} of {total}")
            super().showPage()
        super().save()


def furniture(c, doc):
    c.saveState()
    lg = Logo(); lg.canv = c
    c.translate(MX, PH - 56); lg.draw()
    c.restoreState()
    c.setStrokeColor(LINE); c.setLineWidth(0.6)
    c.line(MX + 56, PH - 58, MX + 56, PH - 33)
    c.setFillColor(NAVY); c.setFont("FB", 7.6); c.drawString(MX + 66, PH - 44, "Vehicle Service History Report")
    c.setFillColor(MUTE); c.setFont("F", 5.6); c.drawString(MX + 66, PH - 52, "Trusted records. Clear insights. Informed decisions.")
    bx, bw = PW - MX - 118, 118
    c.setFillColor(CARD); c.setStrokeColor(LINE); c.roundRect(bx, PH - 58, bw, 26, 6, stroke=1, fill=1)
    c.setFillColor(MUTE); c.setFont("F", 5.4); c.drawString(bx + 10, PH - 43, "Report ID")
    c.setFillColor(NAVY); c.setFont("FB", 6.6); c.drawString(bx + 10, PH - 53, REPORT_ID)
    c.setStrokeColor(LINE); c.line(MX, PH - 66, PW - MX, PH - 66)
    c.line(MX, 38, PW - MX, 38)
    c.setFillColor(MUTE); c.setFont("F", 4.6)
    c.drawRightString(PW - MX, 28, "The Report is the aggregation of service records uploaded to our platform/service(s) and information")
    c.drawRightString(PW - MX, 22, f"available in them. Source: {data['documents'][0]['document']}. DRAFT generated {today:%d %b %Y}.")


doc = BaseDocTemplate(out_path, pagesize=A4, leftMargin=MX, rightMargin=MX, topMargin=78, bottomMargin=46,
                      title="Vehicle Service History Report", author="vehicle-service-history workflow")
doc.addPageTemplates([PageTemplate(id="p", frames=[Frame(MX, 46, W, PH - 124, id="f", leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)],
                                   onPage=furniture)])
story = []

# ================= 01 Vehicle overview =================
title_tbl = Table([[[Paragraph(f'<font size="27">{esc(veh["make"])}</font>', ParagraphStyle("m", fontName="FB", fontSize=27, leading=30, textColor=NAVY)),
                     Paragraph(f'<font color="#0a6cff">{esc(veh["model"])}</font>', ParagraphStyle("m2", fontName="FB", fontSize=27, leading=30)),
                     Spacer(1, 6),
                     Paragraph(f'{esc(val(veh["variant"]))}&nbsp;&nbsp;|&nbsp;&nbsp;{esc((veh["fuel_type"] or NA).title())}'
                               f'&nbsp;&nbsp;|&nbsp;&nbsp;{esc(val(veh["model_year"]))}', ParagraphStyle("sv", fontName="F", fontSize=8.4, leading=11)),
                     Spacer(1, 8),
                     Table([[P("IND", "k"), Paragraph(f"<b>{esc(val(veh['registration_number']))}</b>", ParagraphStyle("pl", fontName="FB", fontSize=11, leading=13, textColor=NAVY))]],
                           colWidths=[24, 118], style=[("BOX", (0, 0), (-1, -1), 0.8, NAVY), ("ROUNDEDCORNERS", [3, 3, 3, 3]), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                                       ("LEFTPADDING", (0, 0), (-1, -1), 4), ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]),
                     Spacer(1, 6), Pill(val(veh["vehicle_category"]) if veh["vehicle_category"] else "Vehicle category: " + NA, "#eceff4", "#5d6b82")],
                    Table([[P("Vehicle image not available", "ctr")]], colWidths=[W * .46], rowHeights=[130],
                          style=[("BACKGROUND", (0, 0), (-1, -1), CARD), ("ROUNDEDCORNERS", [8, 8, 8, 8]), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")])]],
                  colWidths=[W * .52, W * .48], style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)])
story += [SectionTag(1, "Vehicle Overview"), Spacer(1, 10), title_tbl, Spacer(1, 12)]
strip = Table([[[P("Body Type", "k"), P(esc(val(veh["body_type"])), "v")], [P("Fuel Type", "k"), P(esc((veh["fuel_type"] or NA).title()), "v")],
                [P("Transmission", "k"), P(esc(val(veh["transmission"])), "v")],
                [P("Engine Capacity", "k"), P(esc(NA if veh["engine_capacity_cc"] is None else f"{veh['engine_capacity_cc']} cc"), "v")],
                [P("Manufacture Year", "k"), P(esc(val(veh["model_year"])), "v")]]], colWidths=[W / 5] * 5)
strip.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.6, LINE), ("ROUNDEDCORNERS", [6, 6, 6, 6]), ("LINEAFTER", (0, 0), (-2, -1), 0.5, LINE),
                           ("LEFTPADDING", (0, 0), (-1, -1), 12), ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
story += [strip, Spacer(1, 12)]
cw3 = (W - 12) / 3
def small_card(title, rows):
    inner = kv(rows, [58, cw3 - 16 - 58])
    head = Table([[Chip(), Paragraph(f"<b>{esc(title)}</b>", ST["h"])]], colWidths=[22, cw3 - 38],
                 style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)])
    t = Table([[head], [inner]], colWidths=[cw3])
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), CARD), ("BOX", (0, 0), (-1, -1), 0.6, LINE), ("ROUNDEDCORNERS", [7, 7, 7, 7]),
                           ("LINEBELOW", (0, 0), (-1, 0), 0.5, LINE), ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                           ("TOPPADDING", (0, 0), (-1, 0), 8), ("BOTTOMPADDING", (0, 0), (-1, 0), 7), ("BOTTOMPADDING", (0, 1), (-1, 1), 10)]))
    return t


three = Table([[small_card("Ownership Details", [("Owner Name", mask(veh["customer_name"])), ("Number of Owners", val(veh["ownership_sequence"])),
                                                 ("Ownership Type", val(veh["ownership_type"]))]),
                small_card("Financer Details", [("Financer Name", val(veh["financer_name"])), ("Financing Status", val(veh["financing_status"])),
                                                ("Loan Type", val(veh["loan_type"]))]),
                small_card("Registration Details", [("Registration Number", val(veh["registration_number"])),
                                                    ("Registration Date", d(veh["registration_date"]) if veh["registration_date"] else NA),
                                                    ("State / RTO", NA if not (veh["registration_state"] or veh["rto"]) else f"{val(veh['registration_state'])} / {val(veh['rto'])}"),
                                                    ("RC Status", val(veh["rc_status"])),
                                                    ("First delivery to owner", d(veh["original_delivery_date"]))])]],
              colWidths=[cw3 + 6] * 3, style=[("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 6)])
story += [three, Spacer(1, 12)]
col = (W - 16) / 3
spec = Table([[kv([("Make", veh["make"]), ("Model", veh["model"]), ("Variant", val(veh["variant"])), ("Body Type", val(veh["body_type"]))], [44, col - 52]),
               kv([("Fuel Type", (veh["fuel_type"] or NA).title()), ("Transmission", val(veh["transmission"])),
                   ("Engine Capacity", NA if veh["engine_capacity_cc"] is None else f"{veh['engine_capacity_cc']} cc"), ("Seating Capacity", val(veh["seating_capacity"]))], [54, col - 62]),
               kv([("Manufacture Year", val(veh["model_year"])), ("Engine Number", val(veh["engine_number"])), ("Chassis / VIN Number", val(veh["vin"])),
                   ("Color", val(veh["color"]))], [56, col - 64])]], colWidths=[col + 2] * 3,
             style=[("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("LINEAFTER", (0, 0), (-2, -1), 0.5, LINE)])
story += [card("Key Specifications", spec, "Technical and physical details of the vehicle as per available records."), Spacer(1, 8),
          Paragraph("Registry details (registration date, RTO, RC status, owners, financer, body type, transmission, engine) are not printed on dealer "
                    "service files and need a Vahan/RTO lookup. Owner name is masked.", ST["note"]), PageBreak()]

# ================= 02 Service summary =================
story += section(2, "Service Summary & Intelligence", "Service Summary",
                 "Key metrics from the recorded service history, based on the uploaded dealer service records.")
iw = W - 16
story += [card("Service Overview", metrics([("Total Recorded Services", str(n), "Distinct service events"), ("First Recorded Odometer", km(first_odo), "Earliest valid reading"),
                                             ("Latest Recorded Odometer", km(last_odo), "Most recent valid reading"),
                                             ("Average Service Interval", km(round(sum(pairs_km) / len(pairs_km))), "Between consecutive readings"),
                                             ("Service History Span", ymd(dated[0]["service_date"], dated[-1]["service_date"]), "From first to latest service date")], iw),
                "Core metrics derived from available and validated service records."), Spacer(1, 8)]
lv = dated[-1]
left = kv([("Service Date", d(lv["service_date"])), ("Odometer Reading", km(lv["odometer_reading"])), ("Service Type", lv["service_type"]),
           ("Service Centre", lv["dealer_name"])], [60, 130])
work = Table([[P("Work Performed (as per records)", "v")]] + [[Paragraph("• " + esc(x), ST["body"])] for x in lv["key_work"]], colWidths=[iw - 205],
             style=[("BACKGROUND", (0, 0), (-1, -1), colors.white), ("BOX", (0, 0), (-1, -1), 0.5, LINE), ("LINEBELOW", (0, 0), (-1, -2), 0.4, LINE),
                    ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)])
story += [card("Latest Service Details", Table([[left, work]], colWidths=[200, iw - 200], style=[("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)])),
          Spacer(1, 8)]
hw = (iw - 8) / 2
q = (iw - 15) / 4
t3 = (iw - 10) / 3
types_tbl = Table([[P(t, "k"), P(f"<b>{c}</b>", "cell")] for t, c in by_type.items() if c], colWidths=[t3 - 40, 28])
types_tbl.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -2), 0.4, LINE), ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
types_box = Table([[[P("Service Types (by count)", "k"), Spacer(1, 3), types_tbl]]], colWidths=[t3 - 6],
                  style=[("BACKGROUND", (0, 0), (-1, -1), colors.white), ("BOX", (0, 0), (-1, -1), 0.5, LINE), ("ROUNDEDCORNERS", [5, 5, 5, 5]), ("LEFTPADDING", (0, 0), (-1, -1), 7),
                         ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6)])
add = [grid([tile("Average Service Cost", inr(total_cost / n), f"{inr(total_cost, 0)} ÷ {n} recorded services", hw - 5, SOFT),
             tile("Cost per km", (inr(total_cost / distance) + " / km" if HAS_COST else "Not recorded"), f"{inr(total_cost, 0)} ÷ {distance:,} km recorded distance", hw - 5, SOFT)], [hw, hw]),
       Spacer(1, 5),
       grid([tile("Total Distance Covered", km(distance), "Latest odometer − first odometer reading", q - 5),
             tile("Average Time Between Services", f"{round(sum(pairs_days) / len(pairs_days))} days", "Based on valid service dates", q - 5),
             tile("Total Parts Replaced", str(parts_replaced), "Replaced part lines, mapped components", q - 5),
             tile("Unique Components Replaced", str(unique_replaced), "Distinct components", q - 5)], [q] * 4),
       Spacer(1, 5),
       grid([tile("Total Recorded Service Cost", inr(total_cost), "Sum of listed timeline amounts", t3 - 5),
             tile("Distinct Service Centres", str(len(centres)), "Based on dealer code", t3 - 5), types_box], [t3] * 3)]
story += [card("Additional Service Metrics", add), PageBreak()]

# ================= 03 Timeline =================
story += section(3, "Service History Timeline", "Service History Timeline", "Chronological view of all available service records, based on the uploaded dealer file.")
cols = [34, 56, 50, 66, 128, 64, 62, 59]
rows = [[P("", "th"), P("Date (newest first)", "th"), P("Odometer Reading", "th"), P("Service Type", "th"), P("Key Work Performed", "th"),
         P("Service Centre", "th"), P("Billing Type", "th"), P("Amount (₹)", "th")]]
spans, yr_first = [], {}
for v in newest:
    y = v["service_date"][:4]
    rows.append([P(f"<b>{y}</b>", "cellb") if y not in yr_first else "", P(d(v["service_date"])), P(km(v["odometer_reading"])), pill(v["service_type"]),
                 [Paragraph("• " + esc(x), ST["cell"]) for x in (v["key_work"] or [])[:3]], P(esc(v["dealer_name"] or NA)),
                 P(f"<b>{esc((v['settlement_type'] or NA))}</b>"), P(num(v["total_invoice_amount"]))])
    yr_first.setdefault(y, []).append(len(rows) - 1)
rows.append([P("", "cell"), "", "", "", Paragraph("<b>Total Service Cost</b>", ParagraphStyle("cbr", parent=ST["cellb"], alignment=2)), "", "", P(f"<b>{inr(total_cost)}</b>", "cellb")])
ex = [("ALIGN", (7, 1), (7, -1), "RIGHT"), ("BACKGROUND", (0, len(rows) - 1), (-1, len(rows) - 1), CARD), ("SPAN", (0, len(rows) - 1), (3, len(rows) - 1)), ("SPAN", (4, len(rows) - 1), (6, len(rows) - 1)), ("ALIGN", (4, len(rows) - 1), (4, len(rows) - 1), "RIGHT"),
      ("VALIGN", (0, 1), (-1, -2), "MIDDLE")]
for y, rs in yr_first.items():
    if len(rs) > 1:
        ex.append(("SPAN", (0, rs[0]), (0, rs[-1])))
    ex += [("BACKGROUND", (0, rs[0]), (0, rs[-1]), colors.HexColor("#f1f6fd")), ("VALIGN", (0, rs[0]), (0, rs[0]), "MIDDLE")]
story += [plain_table(rows, cols, extra=ex, font_pad=2.6), Spacer(1, 6)]
legend = Table([[P("<b>Service Type Legend</b>", "cell")] + [pill(t) for t in ("Regular Service", "Free Service", "Major Repair", "Accident Repair", "Other")]],
               colWidths=[80] + [(W - 100) / 5] * 5, style=[("BACKGROUND", (0, 0), (-1, -1), CARD), ("BOX", (0, 0), (-1, -1), 0.5, LINE), ("ROUNDEDCORNERS", [5, 5, 5, 5]),
                                                       ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                                                       ("LEFTPADDING", (0, 0), (-1, -1), 8)])
story += [legend, Spacer(1, 4), Paragraph("Amounts are invoice totals including tax. Free-service visits would print “—”; none are recorded in this file.", ST["note"]), PageBreak()]

# ================= 04 Repair & component =================
story += section(4, "Repair & Component Intelligence", "Repair & Component Intelligence",
                 "Repairs, component replacements, repeat repairs, labour and parts expenditure where available, and unresolved evidence gaps.")
story += [card("A. Repair Overview", metrics([("Total Repair Events Recorded", str(len(repair_visits)), ""), ("Distinct Components with Intervention", str(len({k[0] for _, k, _ in interventions})), ""),
                                              ("Routine Maintenance Events", str(sum(1 for v in visits if v["service_type"] in ROUTINE_TYPES)), ""),
                                              ("Non-routine Repair Events", str(len(repair_visits)), ""),
                                              ("Events with Parts Records", str(sum(1 for v in visits if (v["total_parts_amount"] or 0) > 0)), ""),
                                              ("Events with Labour Records", str(sum(1 for v in visits if (v["total_labor_amount"] or 0) > 0)), "")], iw)), Spacer(1, 10)]
story += [Table([[Chip(), Paragraph("<b>B. Component Intervention Register</b>", ST["h"])]], colWidths=[22, W - 22],
                style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]),
          Paragraph("Source: service record for all listed interventions. The dealer file has no per-line amounts, so Parts / Labour / Total are not split by component (“—”); "
                    "visit totals are in section D and the timeline.", ST["note"]), Spacer(1, 4)]
rows = [[P(t, "th") for t in ("#", "Component / System", "Date", "Odometer", "Action", "Event Type", "Billing Type", "Source", "Parts (₹)", "Labour (₹)", "Total (₹)")]]
reg = sorted(interventions, key=lambda t: (t[0]["service_date"], t[1][0] or ""), reverse=True)
for i, (v, k, l) in enumerate(reg, 1):
    rows.append([P(str(i)), P(esc(comp_label(l))), P(d(v["service_date"])), P(km(v["odometer_reading"])), P(esc(l["action"])), P(esc(v["service_type"] or "Other")),
                 P(f"<b>{esc(v['settlement_type'] or NA)}</b>"), P("Service Record"), P("—"), P("—"), P("—")])
story += [plain_table(rows, [20, 80, 48, 44, 38, 46, 54, 40, 49, 50, 50], zebra=True, font_pad=2.2), Spacer(1, 10)]

story += [Table([[Chip(), Paragraph("<b>C. Repeat Repair Patterns</b>", ST["h"])]], colWidths=[22, W - 22], style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]), Spacer(1, 4)]
rows = [[P(t, "th") for t in ("Component / System", "Interventions", "Dates", "Mileage Between Events", "Actions", "Billing Type")]]
for k, g in repeats:
    odos = [v["odometer_reading"] for v, _ in g]
    rows.append([P(esc(comp_label(g[0][1]))), P(str(len(g))), P(", ".join(d(v["service_date"]) for v, _ in g)),
                 P("; ".join(km(b - a) for a, b in zip(odos, odos[1:]))), P(", ".join(l["action"] for _, l in g)),
                 P(f"<b>{esc(' / '.join(sorted({v['settlement_type'] for v, _ in g if v['settlement_type']})))}</b>")])
story += [plain_table(rows, [92, 48, 150, 92, 90, 47], zebra=True), Spacer(1, 10)]

story += [KeepTogether([Table([[Chip(), Paragraph("<b>D. Parts, Labour & Expenditure</b>", ST["h"])]], colWidths=[22, W - 22],
                              style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]), Spacer(1, 4),
                        grid(
                            [tile("Total Expenditure (Repairs Only)", inr(rep_total), f"Across {len(repair_visits)} repair events", 118, SOFT),
                             tile("Parts Cost", inr(rep_parts), f"({len(repair_visits)} events)", 96), tile("Labour Cost", inr(rep_lab), f"({len(repair_visits)} events)", 96),
                             tile("Average Repair Cost", inr(rep_total / max(1, sum(1 for v in repair_visits if v["total_invoice_amount"]))), "(per costed repair event)", 96),
                             tile("Highest Repair Event", inr(max((v["total_invoice_amount"] or 0) for v in repair_visits)),
                                  f"({d(max(repair_visits, key=lambda v: v['total_invoice_amount'] or 0)['service_date'])})", 96)],
                            [123, 101, 101, 101, 93]), Spacer(1, 5)])]
rows = [[P(t, "th") for t in ("Date", "Key Work", "Parts (₹)", "Labour (₹)", "Total incl. tax (₹)")]]
for v in sorted(repair_visits, key=lambda v: -(v["total_invoice_amount"] or 0)):
    rows.append([P(d(v["service_date"])), P(esc(", ".join(v["key_work"]))), P(num(v["total_parts_amount"])), P(num(v["total_labor_amount"])),
                 P(f"<b>{num(v['total_invoice_amount'])}</b>")])
story += [plain_table(rows, [58, 233, 60, 60, 108], zebra=True),
          Paragraph("Parts and labour are pre-tax subtotals; the total includes tax, so the three do not sum.", ST["note"]), PageBreak()]

# ================= 05 Accident & body =================
story += section(5, "Accident & Body Repair Assessment", "Accident & Body Repair Assessment", "Assessment based on documented service records, body repairs and related entries.")
n_body = len({v["repair_order_number"] for v, _ in body_work})
head_txt = f"{n_body} accident / body repair events recorded" if n_body else "No accident / body repair events recorded in available records"
views = OrderedDict((k, []) for k in ("front", "rear", "top", "left", "right"))
for v, l in body_work:
    views[l["view"] or "front"].append(f"{l['body_panel']} ({l['action']})")
vc = iw / 5
vrow = Table([[[Spacer(1, 38), Paragraph(f"<b>{k.title()} View</b>", ParagraphStyle("vv", fontName="FB", fontSize=6.8, alignment=1, textColor=NAVY)), Spacer(1, 3),
                Paragraph(esc(", ".join(p) if p else "No recorded body work"), ST["ctr"]), Spacer(1, 30)] for k, p in views.items()]], colWidths=[vc] * 5,
             style=[("LINEAFTER", (0, 0), (-2, -1), 0.5, LINE), ("VALIGN", (0, 0), (-1, -1), "TOP")])
banner = Table([[Paragraph(f"<b>{esc(head_txt)}</b>", ParagraphStyle("bn", fontName="FB", fontSize=9, textColor=NAVY))]], colWidths=[W])
story += [card("Accident / Body Repair Overview", [Paragraph("Body panels with a recorded repair, replacement or paint entry are listed per view. "
                                                          "“No recorded body work” means the uploaded file shows none; it does not state the vehicle is undamaged.", ST["hs"]),
                                                  Spacer(1, 6), Paragraph(f"<b>{esc(head_txt)}</b>", ParagraphStyle("bn", fontName="FB", fontSize=9, textColor=NAVY)),
                                                  Spacer(1, 8), vrow, Spacer(1, 4), Paragraph("Highlighted areas indicate recorded body work.", ParagraphStyle("hh", parent=ST["ctr"]))]),
          Spacer(1, 10)]
ev_rows = [[P(t, "th") for t in ("#", "Date", "Odometer Reading", "Area / Panel", "Action Recorded", "Service Centre", "Billing Type")]]
if body_work:
    for i, (v, l) in enumerate(sorted(body_work, key=lambda t: t[0]["service_date"], reverse=True), 1):
        ev_rows.append([P(str(i)), P(d(v["service_date"])), P(km(v["odometer_reading"])), P(esc(l["body_panel"])), P(esc(l["action"])), P(esc(v["dealer_name"])), P(f"<b>{esc(v['settlement_type'])}</b>")])
else:
    ev_rows.append([P("—"), P("—"), P("—"), P("No accident or body repair entries in the uploaded records"), P("—"), P("—"), P("—")])
story += [Table([[Chip(), Paragraph("<b>Accident / Body Repair Events</b>", ST["h"])]], colWidths=[22, W - 22], style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]),
          Spacer(1, 4), plain_table(ev_rows, [18, 60, 70, 110, 80, 100, 81]), Spacer(1, 10)]
held = [[P(t, "th") for t in ("Date", "Odometer", "Panel named by classifier", "Dealer wording", "Classifier action", "Why not counted")]]
for v, l in sorted(body_held, key=lambda t: t[0]["service_date"], reverse=True):
    held.append([P(d(v["service_date"])), P(km(v["odometer_reading"])), P(esc(l["body_panel"])), P(esc(l["operation_description"])), P(esc(l["action"])),
                 P("Inspection only, not a repair" if l["action"] == "Inspected" else "Dealer wording does not name a body panel")])
story += [Table([[Chip(), Paragraph("<b>Entries held for review (not counted as body repair)</b>", ST["h"])]], colWidths=[22, W - 22],
                style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]), Spacer(1, 4),
          plain_table(held, [52, 50, 90, 140, 70, 117]), PageBreak()]

# ================= 06 Health score =================
story += section(6, "Vehicle Health Score", "Vehicle Health Score", "A single score based on condition-related signals and maintenance patterns from available service records.")
ring_row = Table([[Ring(140, "Not scorable", "out of 100"),
                   Paragraph("A numeric score is withheld rather than invented. The three weights are fixed (40 / 25 / 35), but the OEM service schedule, overdue "
                             "penalties, odometer thresholds and repair-severity rules are not yet approved. It is not a mechanical inspection and does not predict future performance.",
                             ParagraphStyle("rt", fontName="F", fontSize=8, leading=11.5, textColor=NAVY)),
                   Table([[P(a, "k"), P(f"<b>{esc(b)}</b>", "cell")] for a, b in (("Make", veh["make"]), ("Model", veh["model"]), ("Variant", val(veh["variant"])),
                                                                                   ("Fuel Type", (veh["fuel_type"] or NA).title()),
                                                                                   ("Registration Year", d(veh["registration_date"]) if veh["registration_date"] else NA))],
                         colWidths=[52, 82], style=[("LINEBELOW", (0, 0), (-1, -2), 0.4, LINE), ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                                                    ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)])]],
                colWidths=[155, 170, iw - 325 + 0], style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE")])
story += [card("Overall Score", ring_row), Spacer(1, 10)]
dims = [("Maintenance consistency", "Recorded service intervals compared with an applicable maintenance schedule.", "40% weight", "#0a6cff", "Needs the OEM service schedule"),
        ("Odometer consistency", "Chronological consistency of recorded odometer readings, where verifiable.", "25% weight", "#12b39a", "Needs rollback / km-per-day thresholds"),
        ("Repair & component indicators", "Assessment of documented repair and component interventions based on defined rules.", "35% weight", "#f5a623", "Needs severity map and repeat window")]
dim_rows = []
for t, desc, wt, colr, why in dims:
    left_c = [Paragraph(f"<b>{esc(t)}</b>&nbsp;&nbsp;<font size=5.6 color='{colr}'>{wt}</font>", ST["h"]), Paragraph(esc(desc), ST["hs"])]
    right_c = [Paragraph(f"<font size=15><b>—</b></font> <font size=7 color='#6c7a91'>/ 100</font>", ST["h"]), Bar(190, colr), Paragraph(esc(why), ST["hs"])]
    dim_rows.append([left_c, right_c])
dim_t = Table(dim_rows, colWidths=[iw * .5, iw * .5 - 6], style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                                                              ("BOX", (0, 0), (-1, -1), 0.5, LINE), ("LINEBELOW", (0, 0), (-1, -2), 0.5, LINE),
                                                              ("TOPPADDING", (0, 0), (-1, -1), 9), ("BOTTOMPADDING", (0, 0), (-1, -1), 9), ("LEFTPADDING", (0, 0), (-1, -1), 8)])
story += [card("Dimension Scores", dim_t, "The overall score is a weighted average of the assessed dimensions."), Spacer(1, 10)]
ev = Table([[P(a, "cell"), P(b, "cellb")] for a, b in (("Dated visits with odometer", f"{sum(1 for v in visits if v['odometer_reading'] is not None)} of {n}"),
                                                       ("Odometer decreases between visits", str(odo_decreases)), ("Largest gap between readings", km(max(pairs_km))),
                                                       ("Repair visits", f"{len(repair_visits)} of {n}"), ("OEM service schedule for this model", NA))],
           colWidths=[iw * .3, iw * .17], style=[("LINEBELOW", (0, 0), (-1, -2), 0.4, LINE), ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)])
bul = [Paragraph("• " + esc(t), ST["body"]) for t in
       ("The score is derived from available service records using defined and versioned rules.", "It is not a mechanical inspection, diagnostic or a prediction that the vehicle will fail.",
        "Missing records do not automatically result in a lower score. Only supported indicators, as per defined rules, are considered.")]
story += [card("About the Vehicle Health Score", Table([[bul, [P("<b>Evidence available in this file</b>", "cell"), Spacer(1, 2), ev]]], colWidths=[iw / 2, iw / 2 - 4],
                                                         style=[("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)])), PageBreak()]

# ================= 07 Methodology =================
story += section(7, "Score Methodology", "How the Vehicle Health Score is Calculated",
                 "The score is based on defined rules applied to available service records. It reflects condition-related signals and maintenance patterns from the records and is not a mechanical inspection.")
mk = Table([[P(a, "k"), P(f"<b>{esc(b)}</b>", "cell")] for a, b in (("Make", veh["make"]), ("Model", veh["model"]), ("Variant", val(veh["variant"])), ("Fuel Type", (veh["fuel_type"] or NA).title()))],
           colWidths=[60, 140], style=[("LINEBELOW", (0, 0), (-1, -2), 0.4, LINE), ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)])
story += [Table([[Table([[P("Vehicle image not available", "ctr")]], colWidths=[W * .4], rowHeights=[70], style=[("BACKGROUND", (0, 0), (-1, -1), CARD), ("ROUNDEDCORNERS", [8, 8, 8, 8]), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]), mk]],
                colWidths=[W * .45, W * .55], style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]), Spacer(1, 10)]
fw = Table([[[P("Overall", "ctr"), P("Vehicle Health Score", "ctr"), Paragraph("Not scorable", ST["big"])], P("<b>=</b>", "ctr"),
             [Paragraph("<b>40%</b>", ST["big"]), P("Maintenance consistency", "ctr")], P("<b>+</b>", "ctr"),
             [Paragraph("<b>25%</b>", ST["big"]), P("Odometer consistency", "ctr")], P("<b>+</b>", "ctr"),
             [Paragraph("<b>35%</b>", ST["big"]), P("Repair & component indicators", "ctr")]]],
           colWidths=[100, 18, 90, 18, 90, 18, iw - 334], style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE")])
story += [card("1  Scoring Framework", fw, "The overall score is a weighted average of the three assessed dimensions."), Spacer(1, 8)]
dt = [[P(t, "th") for t in ("Dimension", "Weight", "What it measures", "Key data used", "High-level scoring approach")],
      [P("<b>Maintenance consistency</b>"), P("<b>40%</b>"), P("Recorded service intervals compared with an applicable maintenance schedule."),
       P("Service event dates; odometer readings; service type / package; model-specific service schedule"), P("Score based on adherence to expected service intervals, with tolerance for minor deviations.")],
      [P("<b>Odometer consistency</b>"), P("<b>25%</b>"), P("Chronological consistency of recorded odometer readings, where verifiable."),
       P("Odometer readings from service events; event dates; source and workshop details"), P("Score based on logical progression of readings over time, with checks for significant anomalies.")],
      [P("<b>Repair & component indicators</b>"), P("<b>35%</b>"), P("Assessment of documented repair and component interventions based on defined rules."),
       P("Component / system; repair / replacement action; event date and odometer reading; classified repair type"), P("Score based on nature, frequency and pattern of component interventions, using rule-based classification.")]]
story += [card("2  Dimension Details & Scoring Rules", plain_table(dt, [76, 32, 102, 108, iw - 318], font_pad=5)), Spacer(1, 8)]
ill = Table([[[P("Maintenance consistency", "k"), Paragraph("<b>—</b> / 100", ST["h"]), P("Weight: 40%", "k"), P("Weighted score: —", "k")], P("+", "ctr"),
              [P("Odometer consistency", "k"), Paragraph("<b>—</b> / 100", ST["h"]), P("Weight: 25%", "k"), P("Weighted score: —", "k")], P("+", "ctr"),
              [P("Repair & component indicators", "k"), Paragraph("<b>—</b> / 100", ST["h"]), P("Weight: 35%", "k"), P("Weighted score: —", "k")], P("=", "ctr"),
              [P("Overall Vehicle Health Score", "k"), Paragraph("<b>Not scorable</b>", ST["h"])]]],
           colWidths=[92, 14, 92, 14, 100, 14, iw - 326], style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE")])
story += [card("3  Score Calculation Illustration", ill, "Values appear once the scoring rules and OEM schedule are approved."), Spacer(1, 8)]
notes4 = Table([[[P("<b>Service history-based score</b>", "cell"), P("The score is derived from available, recorded service history using defined rules. It is not a mechanical inspection.", "hs")],
                 [P("<b>Data availability</b>", "cell"), P("The score is subject to the accuracy, completeness and consistency of the available records.", "hs")],
                 [P("<b>No prediction</b>", "cell"), P("The score does not predict future performance or guarantee that the vehicle will not fail.", "hs")],
                 [P("<b>Versioned methodology</b>", "cell"), P("The scoring methodology, rules and weights are subject to calibration and validation.", "hs")]]],
               colWidths=[iw / 4] * 4, style=[("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEAFTER", (0, 0), (-2, -1), 0.5, LINE), ("LEFTPADDING", (0, 0), (-1, -1), 6)])
story += [card("4  Important Notes", notes4), PageBreak()]

# ================= 08 Data notes =================
story += section(8, "Data Notes", "Data Notes & Review Flags", "How this report was produced from the uploaded dealer file.")
codes = {}
for r in review:
    codes.setdefault((r["severity"], r["code"]), []).append(r["message"])
rows = [[P(t, "th") for t in ("Severity", "Check", "Count", "Message")]]
for (sev, code), msgs in sorted(codes.items(), key=lambda kv_: ({"error": 0, "warning": 1, "info": 2}[kv_[0][0]], kv_[0][1])):
    rows.append([P(sev.title()), P(code), P(str(len(msgs))), P(esc(msgs[0]) + (" …" if len(msgs) > 1 else ""))])
story += [plain_table(rows, [48, 118, 34, W - 200], zebra=True, font_pad=4), Spacer(1, 10)]
for t in ("Amounts: the dealer file gives pre-tax parts and labour per visit; tax was added by the workflow to reach each invoice total. Line-level amounts are absent, so costs are not split by component.",
          "Counts of replaced parts and components depend on how workshop lines were classified; consumables such as paste, lubricant and water are classified “Other” and excluded.",
          "Service centres are counted by dealer code, or by dealer name where no code is given.",
          "Odometer figures are shown exactly as recorded; first and latest readings follow service-date order.",
          "Registry details (registration date, RTO, RC status, owners, financer) need a Vahan/RTO lookup and are not in this file.",
          "Vehicle photographs and body-view illustrations of the template are omitted because no model-specific images are available."):
    story += [Paragraph("• " + esc(t), ST["body"]), Spacer(1, 3)]

doc.build(story, canvasmaker=Numbered)
print("wrote", out_path)
