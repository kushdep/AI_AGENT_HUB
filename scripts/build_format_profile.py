"""Build format profiles (step T3 registry) from the service-history data dictionary workbook.

Usage:
    uv run python scripts/build_format_profile.py "<Service History data_Organized.xlsx>" --brand Audi
    uv run python scripts/build_format_profile.py "<...xlsx>" --all --out "$PKG/formats" \
        --canonical "$PKG/canonical.yaml"

($PKG = src/agent_hub/workflows/library/vehicle_service_history)

Each brand sheet becomes one YAML profile holding everything the sheet says: title, source, sections and,
per parameter, its section, data type, validation rules, description and extraction note (word for word),
the raw header names quoted in the note, the canonical field and tier from the master sheet ("Parameters -
Data Dictionry") and the contract field from ``columns.py``. ``targets`` gives each raw name its own
``role.field`` (step T5 reads profile-first): its own ``columns.py`` target (null when it has none), unless
``TARGET_OVERRIDES`` names it (a brand that means something else by a header, or a header to add).

The signature (what step T3 matches) is every raw name, marked ``signature_checked: false``. Once it has
been trimmed against a real export, set ``signature_checked: true``: a rebuild then keeps that signature.
A rebuild also keeps ``value_maps`` (step T10: workshop words -> contract values) and ``document`` (step P0:
where a visit starts in a PDF's text), which are written by hand.
Every profile is validated with ``FormatProfile`` (the same check the Hub applies when loading) before it
is written.

``--canonical`` writes ``canonical.yaml``: the master sheet's 42 canonical fields (raw variations, type,
rules, tier, report section) plus sheet 1's categories and universal-field presence (sections 1 and 2),
validated with ``CanonicalDictionary``.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import openpyxl
import yaml

from agent_hub.workflows.library.vehicle_service_history.canonical import CanonicalDictionary
from agent_hub.workflows.library.vehicle_service_history.columns import normalise_header, role_of
from agent_hub.workflows.library.vehicle_service_history.formats import FormatProfile

MASTER_SHEET = "parameters - data dictionry"
INTELLIGENCE_SHEET = "oem data intelligence report"
NOT_BRANDS = {MASTER_SHEET, INTELLIGENCE_SHEET}
# Sheet 1 section 2 names its 18 universal fields in words; the canonical field each one is. A new name in
# the workbook stops the build rather than being guessed.
UNIVERSAL = {
    "VIN Unique Identifier": "vin",
    "Registration / License Plate Number": "registration_number",
    "Vehicle Model & Trim Variant": "model",
    "Fuel / Powertrain Type": "fuel_type",
    "Repair Order (RO) / Job Card #": "repair_order_number",
    "RO Creation / Check-In Date": "service_date",
    "RO Closed / Sign-Off Date": "delivery_date",
    "Odometer Reading In (Mileage)": "odometer_reading",
    "Servicing Dealership / Outlet Name": "dealer_name",
    "Service Advisor Name": "service_advisor",
    "Customer Concern / Intake Symptom": "customer_complaint",
    "Labour Operation Description": "operation_description",
    "OEM Genuine Part Number": "part_number",
    "Part Name & Technical Description": "part_description",
    "Part Quantity Consumed": "part_quantity",
    "Commercial Invoice Number": "invoice_number",
    "Total Labour Cost / Amount": "total_labor_amount",
    "Total Bill Amount / Net Payable": "total_invoice_amount",
}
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
TIER = re.compile(r"Tier\s*(\d)\s*:?\s*([^|]*)")
LIST_SEP = re.compile(r",\s*(?![^()]*\))")  # commas outside parentheses
PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*%")
HEADER_ROWS = 4  # title, source line, totals line, column titles
# (profile id stem, raw name) -> role.field or None: where a brand means something else by a header than
# columns.py does. Empty until a real export shows such a case; a rebuild applies it.
TARGET_OVERRIDES: dict[tuple[str, str], str | None] = {}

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


def split_list(text: str) -> list[str]:
    return [p.strip() for p in LIST_SEP.split(text) if p.strip()]


def master_fields(rows: list[Row]) -> list[dict[str, Any]]:
    """The master sheet's canonical fields, every column kept."""
    out = []
    for row in rows[HEADER_ROWS:]:
        cells = ([_text(c) for c in row[:7]] + [""] * 7)[:7]
        if not re.fullmatch(r"[a-z0-9_]+", cells[2]):
            continue  # the summary row
        tier = TIER.search(cells[5])
        out.append(
            {
                "name": cells[2],
                "category": cells[0],
                "raw_variations": split_list(cells[1]),
                "data_type": cells[3],
                "rules": cells[4],
                "tier": int(tier.group(1)) if tier else None,
                "report_section": cells[6],
            }
        )
    return out


def master_index(rows: list[Row]) -> dict[str, tuple[str, int | None]]:
    """Normalised raw variation (and canonical name) -> (canonical name, tier), from the master sheet."""
    index: dict[str, tuple[str, int | None]] = {}
    for f in master_fields(rows):
        for variation in [f["name"], *f["raw_variations"]]:
            if key := normalise_header(variation):
                index.setdefault(key, (f["name"], f["tier"]))
    return index


def intelligence(rows: list[Row]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Sheet 1: section 1 categories, section 2 universal fields by canonical name; section 3 is skipped."""
    categories: list[dict[str, Any]] = []
    universal: dict[str, dict[str, Any]] = {}
    section, titles_next = 0, False
    for row in rows:
        cells = ([_text(c) for c in row[:6]] + [""] * 6)[:6]
        if cells[0].upper().startswith("SECTION"):
            section, titles_next = int(re.sub(r"\D", "", cells[0].split(":")[0]) or 0), True
            continue
        if titles_next:  # the column titles under each section heading
            titles_next = False
            continue
        if section == 1 and cells[1]:
            share = PERCENT.search(cells[4])
            categories.append(
                {
                    "name": re.sub(r"^\d+\.\s*", "", cells[0]),
                    "entity": cells[1],
                    "oem_sections": cells[2],
                    "scope": cells[3],
                    "presence": float(share.group(1)) / 100 if share else None,
                    "breadth": cells[4],
                }
            )
        elif section == 2 and cells[1]:
            if cells[0] not in UNIVERSAL:
                raise SystemExit(f"Sheet 1 universal field {cells[0]!r} has no canonical name in UNIVERSAL")
            universal[UNIVERSAL[cells[0]]] = {
                "name": cells[0],
                "category": cells[1],
                "data_type": cells[2],
                "presence": float(cells[3]),
                "oems": cells[4],
                "rules": cells[5],
            }
    return categories, universal


def build_canonical(master: list[Row], intel: list[Row]) -> dict[str, Any]:
    fields = master_fields(master)
    categories, universal = intelligence(intel)
    missing = set(universal) - {f["name"] for f in fields}
    if missing:
        raise SystemExit(f"Universal fields not in the master sheet: {sorted(missing)}")
    tiers: dict[int, str] = {}
    for row in master[HEADER_ROWS:]:
        for cell in row:
            for m in TIER.finditer(_text(cell)):
                if m.group(2).strip() and not m.group(2).strip()[0].isdigit():
                    tiers.setdefault(int(m.group(1)), m.group(2).strip())
    return {
        "title": _text(master[0][0]),
        "description": ". ".join(_text(r[0]) for r in master[1:3] if r and r[0]),
        "source": (
            'Service History data_Organized.xlsx: "Parameters - Data Dictionry" (fields) and '
            '"OEM Data Intelligence Report" sections 1-2 (categories, universal presence)'
        ),
        "tiers": dict(sorted(tiers.items())),
        "categories": categories,
        "fields": [{**f, "universal": universal.get(f["name"])} for f in fields],
    }


def write_canonical(data: dict[str, Any], path: Path) -> None:
    CanonicalDictionary.model_validate(data)  # the same check the Hub applies when it loads it
    head = (
        "# Canonical fields shared by every format profile: built by scripts/build_format_profile.py\n"
        "# --canonical from the service-history data dictionary. Rebuild instead of editing by hand.\n"
    )
    path.write_text(
        head + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110), encoding="utf-8"
    )


def _target(found: tuple[str, str] | None) -> str | None:
    return f"{found[0]}.{found[1]}" if found else None


def _field(row: Row, master: dict[str, tuple[str, int | None]], stem: str = "") -> dict[str, Any]:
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
    maps_to = _target(roles[0]) if roles else None
    # Each raw name only its own columns.py target: inheriting the field's maps_to would read Audi "Mileage
    # Out" as the odometer and Kia "Labour Status Flag" as the labour total.
    targets = {n: TARGET_OVERRIDES.get((stem, n), _target(role_of(n))) for n in names}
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
        "maps_to": maps_to,
        "targets": targets,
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
            fields.append(_field(row, master, stem))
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
        if old.get("value_maps"):  # step T10: written by hand (or approved), never derived
            profile["value_maps"] = old["value_maps"]
        if old.get("document"):  # step P0: visit starts in document text, written by hand
            profile["document"] = old["document"]
    FormatProfile.model_validate(profile)  # the same check the Hub applies when it loads the registry
    head = (
        f"# Format profile for {profile['brand']}: built by scripts/build_format_profile.py from the\n"
        f'# "{sheet_title.strip()}" sheet of the service-history data dictionary. Rebuild instead of\n'
        "# editing fields by hand; the signature (signature_checked: true), value_maps and document are\n"
        "# curated.\n"
    )
    body = yaml.safe_dump(profile, sort_keys=False, allow_unicode=True, width=110)
    path.write_text(head + body, encoding="utf-8")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("dictionary", help="path to Service History data_Organized.xlsx")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--brand", help="one brand sheet, e.g. Audi")
    which.add_argument("--all", action="store_true", help="every brand sheet")
    parser.add_argument("--out", type=Path, help="write <brand>.yaml files here (default: print one)")
    parser.add_argument("--canonical", type=Path, help="also write canonical.yaml to this path")
    args = parser.parse_args()
    if not (args.brand or args.all or args.canonical):
        parser.error("give --brand, --all or --canonical")
    book = openpyxl.load_workbook(args.dictionary, read_only=True, data_only=True)
    sheets = {ws.title.strip().lower(): ws for ws in book.worksheets}
    master = master_index(_rows(sheets[MASTER_SHEET])) if MASTER_SHEET in sheets else {}
    if args.canonical:
        data = build_canonical(_rows(sheets[MASTER_SHEET]), _rows(sheets[INTELLIGENCE_SHEET]))
        write_canonical(data, args.canonical)
        counts = {t: sum(f["tier"] == t for f in data["fields"]) for t in data["tiers"]}
        universal = sum(f["universal"] is not None for f in data["fields"])
        print(
            f"{args.canonical.name}: fields={len(data['fields'])} tiers={counts} "
            f"categories={len(data['categories'])} universal={universal}"
        )
        if not (args.brand or args.all):
            return 0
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
