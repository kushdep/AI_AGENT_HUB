"""Step T4: a model maps the unknown columns of an unknown export format; code checks it and drafts a profile.

``read_sheets`` lists, per sheet whose format no profile matched, the columns ``columns.py`` does not know
that hold data (``TableReading.unmapped``). ``request_text`` writes what the model sees: the known columns,
each unknown column with sample values, the closest profile's mappings and the allowed targets. The model
answers ``{"columns": [{"header", "target"}]}`` (the ``columns`` workflow step). ``check_answer`` keeps only
answers that are safe to apply; ``draft_profile`` turns the result into a pending ``FormatProfile`` whose
signature is the sheet's whole header, so the next export with the same header is detected (T3) and read
profile-first (T5) without asking the model again.

TO RECONSIDER (decided for now, open for review):
- the targets are ``columns.py`` roles (``role.field``), not the canonical dictionary's 42 fields, so a
  mapped column is read by the existing code; canonical name and tier are attached where they exist;
- a draft is used before review (the sheet is read with it at once, with a note saying so);
- sheets that step T2 skipped (no header row with 3 known columns) never reach T4;
- a format the brand hint chose under 0.8 (``reason: weak_match``) also goes to T4; its draft (whole header,
  so it scores 1.0 next time) then replaces that packaged profile for this export. The draft copies the
  closest profile's value maps (T10) for the headers it has; later changes to those maps do not reach it;
- a draft is made only when the sheet has unknown columns with data.
"""

from __future__ import annotations

import hashlib
from typing import Any

from agent_hub.workflows.library.vehicle_service_history.canonical import load_canonical
from agent_hub.workflows.library.vehicle_service_history.columns import (
    IGNORE,
    NO_TARGET,
    TARGETS,
    normalise_header,
    parse_target,
    target_examples,
)
from agent_hub.workflows.library.vehicle_service_history.formats import (
    FormatProfile,
    ProfileField,
    ValueMap,
    load_profiles,
)

DRAFT_PREFIX = "t4_"
CLOSEST_FIELDS = 30


def draft_id(header: list[str]) -> str:
    """Same header (as T3 compares it) -> same id, so one export format has one draft per tenant."""
    keys = sorted({k for h in header if (k := normalise_header(h))})
    return DRAFT_PREFIX + hashlib.sha256("\n".join(keys).encode()).hexdigest()[:12]


def _closest(request: dict[str, Any]) -> FormatProfile | None:
    closest = request.get("closest") or {}
    return next((p for p in load_profiles() if p.id == closest.get("profile")), None)


def request_text(document: str, request: dict[str, Any]) -> str:
    """The text file the ``columns`` step appends to its prompt."""
    out = [f"Spreadsheet: {document}, sheet {request['sheet']}", ""]
    if request.get("reason") == "weak_match" and (closest := request.get("closest")):
        out += [
            f"This sheet was read as {closest['brand']}'s export format (score {closest['score']}), but "
            "these columns are not in that format.",
            "",
        ]
    out.append("Columns already understood (do not map these again):")
    out.extend(f'- "{header}" -> {target}' for header, target in request["known"].items())
    out += ["", "Columns to map (header: sample values):"]
    out.extend(f'- "{c["header"]}": ' + " | ".join(c["samples"]) for c in request["columns"])
    if (profile := _closest(request)) is not None:
        score = request["closest"].get("score")
        out += ["", f"Closest known export format: {profile.brand} (score {score}). How it names its fields:"]
        mapped = [f for f in profile.fields if f.maps_to][:CLOSEST_FIELDS]
        out.extend(f"- {f.name} ({', '.join(f.raw_names)}) -> {f.maps_to}: {f.description}" for f in mapped)
    out += ["", f'Allowed targets ("{NO_TARGET}" when no target fits):']
    out.extend(f"- {t}: e.g. " + ", ".join(f'"{e}"' for e in target_examples(t)) for t in TARGETS)
    return "\n".join(out) + "\n"


def check_answer(
    request: dict[str, Any], answer: Any
) -> tuple[dict[str, str], list[str], list[dict[str, str]]]:
    """``(mapped, left_unmapped, rejected)`` from the model's answer for one sheet.

    Kept: a header that was asked about, mapped once, to an allowed target that no known column and no
    earlier answer already uses (``ignore.contact`` may repeat). Everything else is rejected with a reason;
    a column the model did not answer, or answered ``none``, stays unmapped.
    """
    asked = [c["header"] for c in request["columns"]]
    used = {target: header for header, target in request["known"].items()}
    mapped: dict[str, str] = {}
    rejected: list[dict[str, str]] = []
    answered: set[str] = set()
    rows = answer.get("columns") if isinstance(answer, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        header, target = str(row.get("header") or ""), str(row.get("target") or "")
        reason = None
        if header not in asked:
            reason = "not one of the columns asked about"
        elif header in answered:
            reason = "answered twice; the first answer was kept"
        elif target == NO_TARGET:
            answered.add(header)
            continue
        elif (found := parse_target(target)) is None:
            reason = "not an allowed target"
        elif found[0] != IGNORE and target in used:
            reason = f'already read from column "{used[target]}"'
        if reason is not None:
            rejected.append({"header": header, "target": target, "reason": reason})
            if header in asked:
                answered.add(header)
            continue
        answered.add(header)
        mapped[header] = target
        used.setdefault(target, header)
    unmapped = [h for h in asked if h not in mapped]
    return mapped, unmapped, rejected


def _field(header: str, target: str | None, note: str) -> ProfileField:
    canon = load_canonical()
    name = target.split(".", 1)[1] if target else None
    entry = canon.field(name) if name else None
    return ProfileField(
        name=header,
        section=target.split(".", 1)[0] if target else "",
        raw_names=(header,),
        canonical=entry.name if entry else None,
        tier=entry.tier if entry else None,
        maps_to=target,
        targets={header: target},
        extraction_note=note,
    )


def _value_maps(request: dict[str, Any]) -> tuple[ValueMap, ...]:
    """Step T10: the closest profile's value maps for the headers this sheet has (its words carry over)."""
    profile = _closest(request)
    if profile is None:
        return ()
    have = {normalise_header(h): h for h in request["header"]}
    raw = {f.name: f.raw_names for f in profile.fields}
    maps = []
    for vm in profile.value_maps:
        headers = tuple(
            have[k] for h in vm.headers or raw.get(vm.field, ()) if (k := normalise_header(h)) in have
        )
        if headers:
            maps.append(vm.model_copy(update={"headers": headers}))
    return tuple(maps)


def draft_profile(
    document: str, request: dict[str, Any], mapped: dict[str, str], unmapped: list[str]
) -> FormatProfile:
    """A pending profile: the sheet's whole header as signature, every column with its mapping."""
    signature: list[str] = []
    seen: set[str] = set()
    for header in request["header"]:
        if (key := normalise_header(header)) and key not in seen:
            seen.add(key)
            signature.append(header)
    fields = [_field(h, t, "known to the general column list") for h, t in request["known"].items()]
    fields += [_field(h, t, "mapped by the model (step T4)") for h, t in mapped.items()]
    fields += [_field(h, None, "left unmapped by the model (step T4)") for h in unmapped]
    closest = request.get("closest") or {}
    return FormatProfile(
        id=draft_id(request["header"]),
        brand=str(
            request.get("brand")  # the T3 brand hint (given, or the VIN's make)
            or (closest.get("brand") if (closest.get("score") or 0) >= 0.5 else None)
            or "Unknown"
        ),
        title=f"Drafted from {document}, sheet {request['sheet']}",
        source=document,
        source_kind="spreadsheet",
        summary=(
            f"{len(mapped)} column(s) mapped by the model, {len(unmapped)} left unmapped; "
            f"closest packaged format: {closest.get('profile') or 'none'} (score {closest.get('score', 0)})."
        ),
        signature=tuple(signature),
        fields=tuple(fields),
        approval="pending",
        value_maps=_value_maps(request),
    )
