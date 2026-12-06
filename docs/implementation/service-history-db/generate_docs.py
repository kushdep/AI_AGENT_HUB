"""Generate data-dictionary.md, er-diagram.mmd and er-diagram.svg from schema.js.

schema.js is the single source of truth; run this after every schema change (needs node, stdlib only):

    python3 docs/implementation/service-history-db/generate_docs.py
"""

from __future__ import annotations

import json
import subprocess
from html import escape
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
LONG_ENUM = 6  # longer value lists go to the Enums section

# Embedded objects drawn as their own boxes: (path in the parent, box name, parent collection).
EMBEDDED = [
    ("lines", "service_line", "service_visits"),
    ("extras", "visit_extra", "service_visits"),
    ("sources", "source_ref", "service_visits"),
    ("review", "review_item", "source_documents"),
]
KEYS = {  # field -> PK / FK / UK marker on the diagram
    "_id": "PK",
    "vehicle_id": "FK",
    "document_id": "FK",
    "visit_ids": "FK",
    "report_id": "UK",
    "vin": "UK",
}


def load() -> dict[str, Any]:
    out = subprocess.run(["node", str(HERE / "schema.js")], check=True, capture_output=True, text=True)
    return json.loads(out.stdout)


def types(schema: dict[str, Any]) -> tuple[str, bool]:
    raw = schema.get("bsonType", "any")
    names = raw if isinstance(raw, list) else [raw]
    nullable = "null" in names
    names = [n for n in names if n != "null"]
    if "string" in names and len(names) > 1:
        names = ["mixed"]
    elif set(names) >= {"decimal", "double"}:
        names = ["decimal"]
    if set(names) == {"int", "long"}:
        names = ["int"]
    if "enum" in schema:
        names = ["enum"]
    if names == ["array"] and isinstance(schema.get("items"), dict):
        inner, _ = types(schema["items"])
        names = [f"array<{inner}>"]
    return " / ".join(names) or "any", nullable


def rules(schema: dict[str, Any], path: str, enums: dict[str, list[str]]) -> str:
    parts = []
    if "enum" in schema:
        values = [v for v in schema["enum"] if v is not None]
        if len(values) > LONG_ENUM:
            enums[path] = values
            parts.append(f"one of {len(values)} values ([Enums](#enums))")
        else:
            parts.append("one of " + ", ".join(f"`{v}`" for v in values))
    if "maxLength" in schema:
        parts.append(f"max {schema['maxLength']} chars")
    if "pattern" in schema:
        parts.append(f"pattern `{schema['pattern']}`")
    low, high = schema.get("minimum"), schema.get("maximum")
    if low is not None and high is not None:
        parts.append(f"{low:g}–{high:g}")
    elif low is not None:
        parts.append(f"≥ {low:g}")
    if "maxItems" in schema:
        parts.append(f"max {schema['maxItems']} items")
    return "; ".join(parts)


def table(obj: dict[str, Any], prefix: str, coll: str, enums: dict[str, list[str]], nested: list[tuple[str, dict[str, Any]]]) -> list[str]:
    rows = [
        "| Field | Type | Required | Rules | Description | Defined by | Written by |",
        "|---|---|---|---|---|---|---|",
    ]
    required = set(obj.get("required", []))
    for name, schema in obj.get("properties", {}).items():
        path = f"{prefix}{name}"
        kind, nullable = types(schema)
        need = "yes" if name in required else ""
        rows.append(
            f"| `{name}` | {kind}{'?' if nullable else ''} | {need} | {rules(schema, coll + '.' + path, enums)} | "
            f"{schema.get('description', '')} | {schema.get('x_spec', '')} | {schema.get('x_from', '')} |"
        )
        target = schema.get("items") if schema.get("bsonType") == "array" or "array" in str(schema.get("bsonType")) else schema
        if isinstance(target, dict) and target.get("properties") and name != "source":
            suffix = "[]" if target is not schema else ""
            nested.append((f"{path}{suffix}", target))
    return rows


def dictionary(collections: dict[str, Any]) -> str:
    enums: dict[str, list[str]] = {}
    out = [
        "# Data dictionary",
        "",
        "Generated from [schema.js](schema.js) by `generate_docs.py`; do not edit by hand.",
        "",
        "- **Type**: BSON type; `?` = may be null. Money is `decimal` (write Decimal128, INR).",
        "- **Defined by**: `Dictionary T1/T2/T3` = the field and its tier in the Service History data dictionary;",
        "  `Template` = needed by the Vahan report template only; `System` = bookkeeping.",
        "- **Written by**: `AI` = AI service output; `Vahan` = Vahan/RTO lookup; `Backend` = backend code;",
        "  `Manual` = a person; `Upload` = the upload request.",
        "- Every collection also has `_id` (ObjectId, primary key).",
        "",
    ]
    for name, spec in collections.items():
        schema = spec["schema"]
        out += [f"## `{name}`", "", schema.get("description", ""), ""]
        nested: list[tuple[str, dict[str, Any]]] = []
        out += table(schema, "", name, enums, nested)
        out.append("")
        while nested:
            path, sub = nested.pop(0)
            out += [f"### `{name}.{path}`", "", sub.get("description", ""), ""]
            out += table(sub, f"{path}.", name, enums, nested)
            out.append("")
        out += ["Indexes:", "", "| Name | Keys | Options |", "|---|---|---|"]
        for keys, options in spec["indexes"]:
            key_text = ", ".join(f"{k} {'↑' if v == 1 else '↓'}" for k, v in keys.items())
            extra = ", ".join(
                f"{k}: {json.dumps(v)}" for k, v in options.items() if k != "name"
            )
            out.append(f"| `{options['name']}` | {key_text} | {extra} |")
        out.append("")
    out += ["## Enums", "", "Value lists longer than six entries. `null` is always allowed.", ""]
    for path, values in enums.items():
        out += [f"**`{path}`**: " + ", ".join(f"`{v}`" for v in values), ""]
    return "\n".join(out)


# --- ER diagram ---------------------------------------------------------------------------------------
def entities(collections: dict[str, Any]) -> dict[str, list[tuple[str, str, str]]]:
    """Box name -> [(field, type, key marker)]."""

    def fields(obj: dict[str, Any], skip: set[str]) -> list[tuple[str, str, str]]:
        rows = []
        for name, schema in obj.get("properties", {}).items():
            if name in skip:
                continue
            kind, _ = types(schema)
            kind = kind.replace("array<object>", "array").split(" / ")[0]
            rows.append((name, kind, KEYS.get(name, "")))
        return rows

    boxes: dict[str, list[tuple[str, str, str]]] = {}
    for name, spec in collections.items():
        schema = spec["schema"]
        boxes[name] = [("_id", "objectId", "PK"), *fields(schema, set())]
        for path, box, parent in EMBEDDED:
            if parent != name:
                continue
            sub = schema["properties"][path]
            sub = sub.get("items", sub) if "array" in str(sub.get("bsonType")) else sub
            boxes[box] = fields(sub, {"source"})
    return boxes


RELATIONS = [  # (from, to, from-card, to-card, label, embedded?)
    ("vehicles", "service_visits", "1", "N", "vehicle_id", False),
    ("vehicles", "source_documents", "1", "N", "vehicle_id", False),
    ("vehicles", "vehicle_reports", "1", "N", "vehicle_id", False),
    ("vehicle_reports", "service_visits", "N", "N", "visit_ids", False),
    ("service_visits", "source_documents", "N", "N", "sources[].document_id", False),
    ("service_schedules", "vehicles", "1", "N", "make + model + fuel_type (lookup)", False),
    ("service_visits", "service_line", "1", "N", "embeds lines[]", True),
    ("service_visits", "visit_extra", "1", "N", "embeds extras[]", True),
    ("service_visits", "source_ref", "1", "N", "embeds sources[]", True),
    ("source_documents", "review_item", "1", "N", "embeds review[]", True),
]


def mermaid(boxes: dict[str, list[tuple[str, str, str]]]) -> str:
    cards = {("1", "N"): "||--o{", ("N", "1"): "}o--||", ("N", "N"): "}o--o{", ("1", "1"): "||--||"}
    out = ["erDiagram"]
    for a, b, ca, cb, label, embedded in RELATIONS:
        link = cards[(ca, cb)].replace("--", "..") if embedded else cards[(ca, cb)]
        out.append(f'    {a} {link} {b} : "{label}"')
    for box, rows in boxes.items():
        out.append(f"    {box} {{")
        for name, kind, key in rows:
            kind = kind.replace("<", "_").replace(">", "").replace(" ", "")
            out.append(f"        {kind} {name}{' ' + key if key else ''}")
        out.append("    }")
    return "\n".join(out) + "\n"


LAYOUT = {  # box -> (column, order in column)
    "source_documents": (0, 0), "review_item": (0, 1),
    "vehicles": (1, 0), "service_schedules": (1, 1),
    "service_visits": (2, 0),
    "service_line": (3, 0), "visit_extra": (3, 1), "source_ref": (3, 2),
    "vehicle_reports": (4, 0), "counters": (4, 1),
}
COLLECTIONS = {"source_documents", "vehicles", "service_schedules", "service_visits", "vehicle_reports", "counters"}
BOX_W, ROW_H, HEAD_H, GAP_X, GAP_Y, TOP = 270, 17, 30, 80, 46, 150


def svg(boxes: dict[str, list[tuple[str, str, str]]]) -> str:
    pos: dict[str, tuple[float, float, float]] = {}  # box -> x, y, height
    columns: dict[int, float] = {}
    for box, (col, _) in sorted(LAYOUT.items(), key=lambda kv: kv[1]):
        x = 30 + col * (BOX_W + GAP_X)
        y = columns.get(col, TOP)
        h = HEAD_H + ROW_H * len(boxes[box]) + 8
        pos[box] = (x, y, h)
        columns[col] = y + h + GAP_Y
    width = 30 + 5 * (BOX_W + GAP_X) - GAP_X + 30
    height = max(columns.values()) + 40

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        'font-family="-apple-system, Segoe UI, Helvetica, Arial, sans-serif" font-size="12">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        '<defs><marker id="many" viewBox="0 0 12 12" refX="11" refY="6" markerWidth="12" markerHeight="12" '
        'orient="auto"><path d="M0,0 L11,6 L0,12 M11,0 L11,12" fill="none" stroke="#475569" stroke-width="1.2"/>'
        '</marker><marker id="one" viewBox="0 0 12 12" refX="11" refY="6" markerWidth="12" markerHeight="12" '
        'orient="auto"><path d="M8,0 L8,12" stroke="#475569" stroke-width="1.4"/></marker></defs>',
        f'<text x="30" y="36" font-size="20" font-weight="600" fill="#0f172a">Service history database — ER diagram</text>',
        '<text x="30" y="58" fill="#475569">Solid boxes: collections. Dashed boxes: documents embedded inside '
        "a collection. Solid lines: references by id. Dashed lines: embedding. Crow's foot = many.</text>",
    ]

    # Relations first, so boxes sit on top of them.
    lane = 0
    for a, b, ca, cb, label, embedded in RELATIONS:
        ax, ay, ah = pos[a]
        bx, by, bh = pos[b]
        dash = ' stroke-dasharray="6 4"' if embedded else ""
        start_marker = "many" if ca == "N" else "one"
        end_marker = "many" if cb == "N" else "one"
        acol, bcol = LAYOUT[a][0], LAYOUT[b][0]
        if acol == bcol:  # same column: down the left side, label in the gap above the lower box
            x0 = ax
            y0, y1 = ay + HEAD_H / 2, by + HEAD_H / 2
            xs = x0 - 16
            d = f"M{x0},{y0} H{xs} V{y1} H{x0}"
            lx, ly = x0 + 4, max(ay, by) - 12
            anchor = "start"
        elif abs(acol - bcol) == 1:  # neighbours: straight across with one bend
            left, right = (a, b) if acol < bcol else (b, a)
            lx0 = pos[left][0] + BOX_W
            rx0 = pos[right][0]
            ly0 = pos[left][1] + HEAD_H / 2 + (12 if left == a else 0)
            ry0 = pos[right][1] + HEAD_H / 2 + (0 if left == a else 12)
            mid = (lx0 + rx0) / 2
            if acol < bcol:
                d = f"M{lx0},{ly0} H{mid} V{ry0} H{rx0}"
            else:
                d = f"M{rx0},{ry0} H{mid} V{ly0} H{lx0}"
            lx, ly = pos[b][0] + 2, pos[b][1] - 7  # in the gap above the target box
            anchor = "start"
        else:  # far apart: over the top lane
            lane += 1
            top = TOP - 8 - lane * 11
            ax0, bx0 = ax + BOX_W / 2 + lane * 14, bx + BOX_W / 2 - lane * 14
            d = f"M{ax0},{ay} V{top} H{bx0} V{by}"
            lx, ly = (ax0 + bx0) / 2, top - 3
            anchor = "middle"
        parts.append(
            f'<path d="{d}" fill="none" stroke="#475569" stroke-width="1.3"{dash} '
            f'marker-start="url(#{start_marker})" marker-end="url(#{end_marker})"/>'
        )
        parts.append(
            f'<text x="{lx}" y="{ly}" text-anchor="{anchor}" font-size="11" fill="#334155" '
            f'paint-order="stroke" stroke="#ffffff" stroke-width="3">{escape(label)} ({ca}:{cb})</text>'
        )

    for box, rows in boxes.items():
        x, y, h = pos[box]
        collection = box in COLLECTIONS
        head = "#1e3a8a" if collection else "#475569"
        dash = "" if collection else ' stroke-dasharray="5 3"'
        parts.append(f'<rect x="{x}" y="{y}" width="{BOX_W}" height="{h}" rx="6" fill="#ffffff" stroke="{head}" stroke-width="1.4"{dash}/>')
        parts.append(f'<path d="M{x},{y + 6} a6,6 0 0 1 6,-6 h{BOX_W - 12} a6,6 0 0 1 6,6 v{HEAD_H - 6} h-{BOX_W} z" fill="{head}"/>')
        title = box if collection else f"{box}  (embedded)"
        parts.append(f'<text x="{x + 10}" y="{y + 20}" fill="#ffffff" font-weight="600" font-size="13">{escape(title)}</text>')
        for i, (name, kind, key) in enumerate(rows):
            ry = y + HEAD_H + 13 + i * ROW_H
            if i % 2:
                parts.append(f'<rect x="{x + 1}" y="{ry - 12}" width="{BOX_W - 2}" height="{ROW_H}" fill="#f1f5f9"/>')
            weight = ' font-weight="600"' if key else ""
            parts.append(f'<text x="{x + 10}" y="{ry}" fill="#0f172a"{weight}>{escape(name)}</text>')
            marker = f"{key} " if key else ""
            parts.append(f'<text x="{x + BOX_W - 10}" y="{ry}" text-anchor="end" fill="#64748b">{escape(marker + kind)}</text>')
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def main() -> None:
    collections = load()
    boxes = entities(collections)
    (HERE / "data-dictionary.md").write_text(dictionary(collections))
    (HERE / "er-diagram.mmd").write_text(mermaid(boxes))
    (HERE / "er-diagram.svg").write_text(svg(boxes))
    # The service reads this copy (no node in the image): store/service_history.py applies it in migrate.
    (HERE.parents[2] / "src/agent_hub/store/service_history_schema.json").write_text(
        json.dumps(collections, indent=1) + "\n"
    )
    print("wrote data-dictionary.md, er-diagram.mmd, er-diagram.svg, src/agent_hub/store/service_history_schema.json")


if __name__ == "__main__":
    main()
