"""Build format profiles (step T3 registry) from the service-history data dictionary workbook.

Usage:
    uv run python scripts/build_format_profile.py "<Service History data_Organized.xlsx>" --brand Audi
    uv run python scripts/build_format_profile.py "<...xlsx>" --all --out "$FORMATS"

($FORMATS = src/agent_hub/workflows/library/vehicle_service_history/formats)

Each brand sheet becomes one YAML profile holding everything the sheet says: title, source, sections and,
per parameter, its section, data type, validation rules, description and extraction note (word for word),
the raw header names quoted in the note, the canonical field and tier from the master sheet ("Parameters -
Data Dictionry") and the contract field from ``columns.py``.

The signature (what step T3 matches) is every raw name, marked ``signature_checked: false``. Once it has
been trimmed against a real export, set ``signature_checked: true``: a rebuild then keeps that signature.
Every profile is validated with ``FormatProfile`` (the same check the Hub applies when loading) before it
is written.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import openpyxl
import yaml

from agent_hub.workflows.library.vehicle_service_history.columns import normalise_header, role_of
from agent_hub.workflows.library.vehicle_service_history.formats import FormatProfile

MASTER_SHEET = "parameters - data dictionry"
NOT_BRANDS = {MASTER_SHEET, "oem data intelligence report"}
# Sheet title -> (profile id stem, brand). Sheet titles in the workbook are inconsistent ("benz", "kia").
SHEETS = {
    "volkswagon": ("volkswagen", "Volkswagen"),
    "volvo": ("volvo", "Volvo"),
    "toyota": ("toyota", "Toyota"),
    "tata": ("tata", "Tata Motors"),
    "skoda": ("skoda", "Skoda"),
    "renault": ("renault", "Renault"),
    "nissan & datsun": ("nissan_datsun", "Nissan & Datsun"),
    "mg motors": ("mg", "MG Motor"),
    "mahindra": ("mahindra", "Mahindra"),
    "jaguar & landrover": ("jaguar_land_rover", "Jaguar Land Rover"),
    "isuzu": ("isuzu", "Isuzu"),
    "hyundai": ("hyundai", "Hyundai"),
    "honda": ("honda", "Honda"),
    "kia": ("kia", "Kia"),
    "audi": ("audi", "Audi"),
    "byd": ("byd", "BYD"),
    "bmw": ("bmw", "BMW"),
    "benz": ("mercedes_benz", "Mercedes-Benz"),
    "ford": ("ford", "Ford"),
    "maruti": ("maruti_suzuki", "Maruti Suzuki"),
}
KIND_SUFFIX = {"spreadsheet": "dms", "pdf": "pdf", "word": "doc", "document": "doc", "unknown": "raw"}
QUOTED = re.compile(r"'([^']+)'")
SECTION = re.compile(r"^\s*\d+\.\s*(.+?)\s*\((\d+)\)\s*$")
TIER = re.compile(r"Tier\s*(\d)")
HEADER_ROWS = 4  # title, source line, totals line, column titles

Row = tuple[Any, ...]


def _text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value)).strip() if value is not None else ""


def _rows(sheet: Any) -> list[Row]:
    return [tuple(r) for r in sheet.iter_rows(values_only=True) if any(c is not None for c in r)]


def source_kind(source: str) -> str:
    text = source.lower()
    for word, kind in (("excel", "spreadsheet"), ("pdf", "pdf"), ("word", "word"), ("document", "document")):
        if word in text:
            return kind
    return "unknown"


def raw_names(note: str) -> list[str]:
    """Header spellings quoted in an extraction note; value lists and file-type notes are not headers."""
    out: list[str] = []
    for name in QUOTED.findall(note):
        name = _text(name).rstrip(":").strip()
        if "," in name or name.lower().startswith("file type") or not normalise_header(name):
            continue
        if normalise_header(name) not in {normalise_header(n) for n in out}:
            out.append(name)
    return out


def master_index(rows: list[Row]) -> dict[str, tuple[str, int | None]]:
    """Normalised raw variation (and canonical name) -> (canonical name, tier), from the master sheet."""
    index: dict[str, tuple[str, int | None]] = {}
    for row in rows[HEADER_ROWS:]:
        cells = [_text(c) for c in row[:7]]
        if len(cells) < 6 or not cells[2] or not re.fullmatch(r"[a-z0-9_]+", cells[2]):
            continue  # the summary row
        tier = TIER.search(cells[5])
        entry = (cells[2], int(tier.group(1)) if tier else None)
        for variation in [cells[2], *cells[1].split(",")]:
            if key := normalise_header(variation):
                index.setdefault(key, entry)
    return index


def _field(row: Row, master: dict[str, tuple[str, int | None]]) -> dict[str, Any]:
    section, name, data_type, rules, description, note = ([_text(c) for c in row[:6]] + [""] * 6)[:6]
    names = raw_names(note)
    canonical, tier = next(
        (master[k] for k in map(normalise_header, [*names, name]) if k in master), (None, None)
    )
    roles = [r for r in map(role_of, names) if r is not None]
    if canonical is None and roles and (key := normalise_header(roles[0][1])) in master:
        # The master sheet lists few spellings ("Regn No", not "Reg. No."); columns.py knows more, and its
        # field names are the canonical names.
        canonical, tier = master[key]
    return {
        "name": name,
        "section": section,
        "data_type": data_type,
        "rules": rules,
        "description": description,
        "extraction_note": note,
        "raw_names": names,
        "canonical": canonical,
        "tier": tier,
        "maps_to": f"{roles[0][0]}.{roles[0][1]}" if roles else None,
    }


def build(sheet_title: str, rows: list[Row], master: dict[str, tuple[str, int | None]]) -> dict[str, Any]:
    stem, brand = SHEETS.get(sheet_title.strip().lower(), (None, None))
    meta = dict(
        part.split(":", 1)
        for part in (_text(c) for c in rows[1] if c)
        for part in part.split("|")
        if ":" in part
    )
    meta = {k.strip().lower(): v.strip() for k, v in meta.items()}
    totals = [_text(c) for c in rows[2] if c is not None]
    brand = brand or meta.get("brand") or sheet_title.strip()
    stem = stem or re.sub(r"[^a-z0-9]+", "_", brand.lower()).strip("_")
    source = meta.get("source", "")
    kind = source_kind(source)
    fields, summary = [], ""
    for row in rows[HEADER_ROWS:]:
        if _text(row[0]).lower() == "report summary":
            summary = " | ".join(_text(c) for c in row[1:] if c is not None)
            continue
        if _text(row[1] if len(row) > 1 else None):
            fields.append(_field(row, master))
    count = next((t for t in totals if t.lower().startswith("total parameters")), "")
    status = next((t for t in totals if t.lower().startswith("status")), "")
    signature: list[str] = []
    for f in fields:
        signature.extend(
            n for n in f["raw_names"] if normalise_header(n) not in map(normalise_header, signature)
        )
    return {
        "id": f"{stem}_{KIND_SUFFIX[kind]}_v1",
        "brand": brand,
        "title": _text(rows[0][0]),
        "source": source,
        "source_kind": kind,
        "standard": meta.get("standard", ""),
        "status": status.split(":", 1)[-1].strip(),
        "parameter_count": int(re.sub(r"\D", "", count)) if re.search(r"\d", count) else None,
        "sections": [
            {"name": m.group(1), "parameters": int(m.group(2))} for t in totals if (m := SECTION.match(t))
        ],
        "summary": summary,
        "signature_checked": False,
        "signature": signature,
        "fields": fields,
    }


def write(profile: dict[str, Any], out: Path, sheet_title: str) -> Path:
    path = out / f"{profile['id'].rsplit('_', 2)[0]}.yaml"
    if path.exists():
        old = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if old.get("signature_checked"):
            profile["signature_checked"] = True
            profile["signature"] = old["signature"]
    FormatProfile.model_validate(profile)  # the same check the Hub applies when it loads the registry
    head = (
        f"# Format profile for {profile['brand']}: built by scripts/build_format_profile.py from the\n"
        f'# "{sheet_title.strip()}" sheet of the service-history data dictionary. Rebuild instead of\n'
        "# editing fields by hand; only the signature is curated (signature_checked: true keeps it).\n"
    )
    body = yaml.safe_dump(profile, sort_keys=False, allow_unicode=True, width=110)
    path.write_text(head + body, encoding="utf-8")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("dictionary", help="path to Service History data_Organized.xlsx")
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--brand", help="one brand sheet, e.g. Audi")
    which.add_argument("--all", action="store_true", help="every brand sheet")
    parser.add_argument("--out", type=Path, help="write <brand>.yaml files here (default: print one)")
    args = parser.parse_args()
    book = openpyxl.load_workbook(args.dictionary, read_only=True, data_only=True)
    sheets = {ws.title.strip().lower(): ws for ws in book.worksheets}
    master = master_index(_rows(sheets[MASTER_SHEET])) if MASTER_SHEET in sheets else {}
    if args.all:
        chosen = [ws for key, ws in sheets.items() if key not in NOT_BRANDS]
    elif (ws := sheets.get(args.brand.strip().lower())) is not None:
        chosen = [ws]
    else:
        print(f"No sheet {args.brand!r}; sheets: {', '.join(ws.title.strip() for ws in book.worksheets)}")
        return 1
    if args.out is None:
        if len(chosen) != 1:
            print("--all needs --out")
            return 1
        profile = build(chosen[0].title, _rows(chosen[0]), master)
        FormatProfile.model_validate(profile)
        yaml.safe_dump(profile, sys.stdout, sort_keys=False, allow_unicode=True, width=110)
        return 0
    args.out.mkdir(parents=True, exist_ok=True)
    for ws in chosen:
        profile = build(ws.title, _rows(ws), master)
        path = write(profile, args.out, ws.title)
        mapped = sum(f["canonical"] is not None for f in profile["fields"])
        print(
            f"{path.name:28} {profile['id']:26} {profile['source_kind']:11} "
            f"fields={len(profile['fields']):3} canonical={mapped:3} signature={len(profile['signature']):3}"
            f"{' (checked)' if profile['signature_checked'] else ''}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
