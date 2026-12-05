"""Phase 0 spike of docs/implementation/vehicle-service-history-pdf-tables-plan.md.

Can Docling's JSON tables be read by the spreadsheet code (T2-T11) instead of the model?

For each PDF: convert with docling-serve (the same options as ``doc.parse``) or load a saved response, turn
every ``json_content.tables[]`` into rows, join tables cut by a page break, and run ``read_sheets``.
Prints counts, header rows and per-visit RO / date / km only: no names or contact details.

    uv run python scripts/docling_tables.py --url http://<docling-host>:5001 --save out/ TATA.pdf
    uv run python scripts/docling_tables.py --from-json out/*.json

``--url`` defaults to $DOCLING_URL; an API key is read from $DOCLING_API_KEY. Saved responses hold customer
data: keep them out of git.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

from agent_hub.documents.docling import request_body
from agent_hub.workflows.library.vehicle_service_history.columns import normalise_header
from agent_hub.workflows.library.vehicle_service_history.table import find_header, read_sheets


def convert(url: str, pdf: Path) -> dict[str, Any]:
    body = request_body(pdf.read_bytes(), pdf.name, do_ocr=True, force_ocr=False, ocr_lang=[])
    key = os.environ.get("DOCLING_API_KEY")
    headers = {"X-Api-Key": key} if key else {}
    response = httpx.post(f"{url.rstrip('/')}/v1/convert/source", json=body, headers=headers, timeout=900)
    response.raise_for_status()
    return response.json()


def tables_as_rows(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Each table as ``{"name", "page", "rows"}``: ``data.grid`` when present, else ``data.table_cells``."""
    out = []
    for n, table in enumerate(document.get("tables") or [], 1):
        data = table.get("data") or {}
        if data.get("grid"):
            rows = [[str(c.get("text") or "").strip() for c in row] for row in data["grid"]]
        else:
            cells = data.get("table_cells") or []
            width = max((c.get("end_col_offset_idx") or 0 for c in cells), default=0)
            height = max((c.get("end_row_offset_idx") or 0 for c in cells), default=0)
            rows = [[""] * width for _ in range(height)]
            for c in cells:
                rows[c["start_row_offset_idx"]][c["start_col_offset_idx"]] = str(c.get("text") or "").strip()
        pages = sorted({p["page_no"] for p in table.get("prov") or [] if isinstance(p.get("page_no"), int)})
        out.append({"name": f"table {n}", "page": pages[0] if pages else None, "rows": rows})
    return out


def join_continuations(tables: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A table with the same width as the previous one and no header of its own continues it."""
    joined: list[dict[str, Any]] = []
    for t in tables:
        prev = joined[-1] if joined else None
        width = len(t["rows"][0]) if t["rows"] else 0
        prev_width = len(prev["rows"][0]) if prev and prev["rows"] else -1
        own_header = find_header(t["rows"]).row is not None
        same_header = (
            prev is not None
            and t["rows"]
            and prev["rows"]
            and [normalise_header(c) for c in t["rows"][0]] == [normalise_header(c) for c in prev["rows"][0]]
        )
        if prev is not None and width == prev_width and (not own_header or same_header):
            prev["rows"].extend(t["rows"])  # a repeated header row is dropped later by T2
            prev["name"] += f"+{t['name'].split()[-1]}"
        else:
            joined.append({**t, "rows": list(t["rows"])})
    return joined


def report(name: str, response: dict[str, Any], brand: str | None) -> None:
    document = (response.get("document") or {}).get("json_content") or {}
    tables = tables_as_rows(document)
    print(f"\n===== {name}: {len(tables)} tables")
    for t in tables:
        found = find_header(t["rows"])
        width = len(t["rows"][0]) if t["rows"] else 0
        head = f"header row {found.row}, {found.known} known" if found.row is not None else "no header"
        print(f"  {t['name']} p{t['page']}: {len(t['rows'])}x{width}, {head}")
        if found.row is not None:
            print("    header:", [c[:20] for c in t["rows"][found.row]])
            for row in t["rows"][found.row + 1 : found.row + 3]:
                print("    row:   ", [c[:20] for c in row])
    joined = join_continuations(tables)
    reading = read_sheets(joined, brand=brand)
    print(
        f"  joined: {len(joined)}, tabular={reading.tabular}, visits={reading.visits}, lines={reading.lines}"
    )
    print("  formats:", [(f.get("sheet"), f.get("profile"), f.get("score")) for f in reading.formats])
    print("  mapped:", reading.mapped)
    print("  skipped:", [(s["sheet"], s["reason"][:60]) for s in reading.skipped])
    for v in (reading.extraction or {}).get("service_visits") or []:
        print(
            "   visit:", v.get("repair_order_number"), v.get("invoice_number"), v.get("service_date"),
            v.get("odometer_reading"), f"lines={len(v.get('lines') or [])}",
        )  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--url", default=os.environ.get("DOCLING_URL"))
    parser.add_argument("--save", type=Path, help="folder to save docling-serve responses in")
    parser.add_argument("--from-json", action="store_true", help="files are saved responses, not PDFs")
    parser.add_argument("--brand", help="brand hint, as the workflow's input.brand")
    args = parser.parse_args()
    for f in args.files:
        if args.from_json:
            response = json.loads(f.read_text())
        else:
            if not args.url:
                sys.exit("--url or $DOCLING_URL is needed to convert PDFs")
            response = convert(args.url, f)
            if args.save:
                args.save.mkdir(parents=True, exist_ok=True)
                (args.save / f"{f.stem}.json").write_text(json.dumps(response))
        report(f.stem, response, args.brand)


if __name__ == "__main__":
    main()
