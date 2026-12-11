"""Step T3: the format registry and format detection for spreadsheet exports.

The registry is one YAML profile per known export format in ``formats/`` next to this module (shipped with
the package, so the tool finds it wherever the Hub runs). A profile names the brand and the **signature**:
the header spellings that identify that export, plus every parameter the data dictionary's brand sheet lists
for it (section, type, validation rules, description, raw names, canonical field and tier). Profiles are
built with ``scripts/build_format_profile.py``. Later steps add the rest (column map, layout, value maps;
see the HLD section 5.2).

Detection scores a sheet's header row against every profile: the share of the profile's signature found in
the header (spellings compared as ``columns.normalise_header`` does). A score of at least
``MATCH_THRESHOLD`` selects the format; otherwise the format is unknown and the sheet is read with the
general column dictionary (``columns.py``), as before.

A **brand hint** (the brand the caller gives, or the make the sheet's VIN names) lets that brand's profiles
match from ``HINT_THRESHOLD``: 19 of the 20 signatures still hold every raw name of their brand sheet, so a
real export of that brand may score well under 0.8. The hint never overrides: another brand scoring at least
``MATCH_THRESHOLD`` and higher still wins, and the answer says the hint did not match (a review note).

Step T10: a profile's ``value_maps`` turn the workshop's own words in a list column (Audi "RO Type":
Maintenance, PDI, ...) into contract values (service type, settlement type), so a visit the map covers needs
no model to say what kind of visit it was. Step T11 takes the vehicle's make from the profile's brand when the
sheet has no make column (``FormatProfile.make``; the reader decides when the brand can be trusted).

Step T4 drafts a profile for a sheet whose format is unknown (a model maps its unknown columns); drafts are
stored per tenant (``store.format_profiles``) with ``approval: pending`` and passed to ``detect_format`` with
the packaged ones. Step T5 reads a matched sheet **profile-first**: a header a profile field lists in
``raw_names`` takes that raw name's own target (``fields[].targets``); any other header falls back to
``columns.py``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_hub.workflows.library.vehicle_service_history.columns import (
    normalise_header,
    parse_target,
)
from agent_hub.workflows.library.vehicle_service_history.taxonomy import BILLING_TYPES, SERVICE_TYPES

FORMATS_DIR = Path(__file__).with_name("formats")
MATCH_THRESHOLD = 0.8
# TO RECONSIDER once each brand has a real export: the score a hinted brand's profile needs.
HINT_THRESHOLD = 0.6
CANDIDATES = 3
# Brand words that say nothing about the brand, and short names people use for a brand.
BRAND_NOISE = {"motor", "motors", "india", "ltd", "limited", "cars", "auto", "automobiles", "and"}
BRAND_ALIASES = {
    "vw": "volkswagen",
    "merc": "mercedes",
    "jlr": "jaguar land rover",
    "maruti": "maruti suzuki",
}

# Step T10: the contract fields a value map may fill, with the values each allows (the classify step's enums).
VALUE_TARGETS: dict[str, tuple[str, ...]] = {
    "visit.service_type": SERVICE_TYPES,
    "visit.settlement_type": BILLING_TYPES,
}
# Step T11: brands that cover more than one make, so the brand alone does not name the vehicle's make.
MULTI_MAKE_BRANDS = {"jaguar land rover"}

SourceKind = Literal["spreadsheet", "pdf", "word", "document", "unknown"]
# Packaged profiles are approved; T4 drafts start pending until an admin approves or rejects them.
Approval = Literal["approved", "pending", "rejected"]


class ProfileSection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    parameters: int | None = None


class ProfileField(BaseModel):
    """One parameter of a brand's export, as the data dictionary's brand sheet describes it.

    ``section`` to ``extraction_note`` are the sheet's own columns, kept word for word (also for a model
    that reads the profile, e.g. step T4). ``raw_names`` are the header spellings quoted in the note.
    ``canonical`` / ``tier`` come from the dictionary's master sheet, ``maps_to`` from ``columns.py``
    (``role.field``); each is null when the raw name is not listed there.

    ``targets`` (step T5) gives each raw name its own ``role.field`` (null: not read). One field may group
    headers that hold different things (Audi "Service Dealer Name" and "Service Dealer", the dealer's code),
    so the field-level ``maps_to`` is not enough to read a sheet profile-first. Without ``targets`` every
    raw name takes ``maps_to``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    section: str = ""
    data_type: str = ""
    rules: str = ""
    description: str = ""
    extraction_note: str = ""
    raw_names: tuple[str, ...] = ()
    canonical: str | None = None
    tier: int | None = Field(default=None, ge=1, le=3)
    maps_to: str | None = None
    targets: dict[str, str | None] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _targets(self) -> ProfileField:
        for target in (self.maps_to, *self.targets.values()):
            if target is not None and parse_target(target) is None:
                raise ValueError(f"{self.name}: {target!r} is not a columns.py target (role.field)")
        if extra := set(self.targets) - set(self.raw_names):
            raise ValueError(f"{self.name}: targets for names not in raw_names: {sorted(extra)}")
        return self


class ValueMap(BaseModel):
    """Step T10: one profile field's workshop words -> a contract value.

    ``values`` keys are the words the export writes (compared as ``columns.normalise_header`` does, so case
    and punctuation do not matter); a null value is a known word that says nothing certain (Audi "Others",
    "Warranty" as a visit type), left to the classifier. A word not listed is new: it stays a hint for the
    classifier and is reported, to be added. ``headers`` defaults to the field's ``raw_names``; a T4 draft
    copies its closest profile's maps with the headers it actually has.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str = Field(min_length=1)
    target: str
    headers: tuple[str, ...] = ()
    values: dict[str, str | None] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> ValueMap:
        allowed = VALUE_TARGETS.get(self.target)
        if allowed is None:
            raise ValueError(
                f"{self.field}: {self.target!r} is not a value-map target {sorted(VALUE_TARGETS)}"
            )
        if bad := sorted(v for v in self.values.values() if v is not None and v not in allowed):
            raise ValueError(f"{self.field}: {bad} not allowed for {self.target} (allowed: {list(allowed)})")
        words = [normalise_header(w) for w in self.values]
        if not all(words) or len(set(words)) != len(words):
            raise ValueError(f"{self.field}: a word is empty or listed twice")
        return self

    def lookup(self, word: str) -> tuple[bool, str | None]:
        """``(known, value)`` for one cell; known with a null value = left to the classifier."""
        key = normalise_header(word)
        for listed, value in self.values.items():
            if normalise_header(listed) == key:
                return True, value
        return False, None


# Step P4: visit fields a document's summary table may give, and the shape a value must have to be taken.
# workshop_service_type: the workshop's own visit category words (RO Type, RO Sub Type), for the visit rules.
SUMMARY_FIELDS = (
    "service_date",
    "delivery_date",
    "odometer_reading",
    "dealer_name",
    "dealer_city",
    "workshop_service_type",
)


class DocumentLayout(BaseModel):
    """Step P0: where a visit starts in this format's document (PDF) text, for ``split.split_visits``.

    ``summary_key`` names the column of the document's summary table whose values identify each visit (BYD
    "RO Number"); each value's first appearance after the summary starts that visit. ``summary_with`` names
    other columns only the summary has (MG's detail tables also have "RO Num", not "Visit num."). Header
    cells match a label exactly or ending with it (Docling writes "Summary - RO Num."). ``visit_start`` holds
    regular expressions (case-insensitive, matched against one Markdown line with runs of spaces squeezed);
    a matching line starts a visit. The summary is tried first, then the patterns.

    Step P4: ``summary_fields`` names, per visit field, the summary columns that print it (BYD
    ``odometer_reading: [KM Reading]``); the split reads them in code, and they replace what the model read.
    ``visit_fields`` does the same for the table a visit starts with, its header and first row (TATA's
    "| SH # | Service Date | Servicing Dealer | Kms |"). Only for formats whose table Docling keeps whole.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    summary_key: tuple[str, ...] = ()
    summary_with: tuple[str, ...] = ()
    summary_fields: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    visit_start: tuple[str, ...] = ()
    visit_fields: dict[str, tuple[str, ...]] = Field(default_factory=dict)

    @field_validator("summary_fields", "visit_fields")
    @classmethod
    def _fields(cls, value: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
        if unknown := set(value) - set(SUMMARY_FIELDS):
            raise ValueError(
                f"summary_fields can name {', '.join(SUMMARY_FIELDS)}, not {', '.join(sorted(unknown))}"
            )
        return value

    @field_validator("visit_start")
    @classmethod
    def _patterns(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for pattern in value:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"visit_start {pattern!r} is not a regular expression: {exc}") from exc
        return value


class FormatProfile(BaseModel):
    """One export format: who produces it, the headers that identify it and every parameter it carries."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z0-9_]+$")
    brand: str = Field(min_length=1)
    title: str = ""
    source: str = ""
    source_kind: SourceKind = "unknown"
    standard: str = ""
    status: str = ""
    parameter_count: int | None = None
    sections: tuple[ProfileSection, ...] = ()
    summary: str = ""
    # True once the signature was trimmed against a real export; false = every raw name the dictionary
    # quotes, which only matches an export carrying nearly all of them.
    signature_checked: bool = False
    signature: tuple[str, ...] = Field(min_length=1)
    fields: tuple[ProfileField, ...] = ()
    approval: Approval = "approved"
    value_maps: tuple[ValueMap, ...] = ()  # step T10
    document: DocumentLayout | None = None  # step P0: visit starts in document text

    @field_validator("signature")
    @classmethod
    def _distinct(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        keys = [normalise_header(h) for h in value]
        if not all(keys):
            raise ValueError("a signature header is empty")
        if len(set(keys)) != len(keys):
            raise ValueError("the signature repeats a header")
        return value

    @model_validator(mode="after")
    def _value_maps(self) -> FormatProfile:
        names = {f.name for f in self.fields}
        for vm in self.value_maps:
            if not vm.headers and vm.field not in names:
                raise ValueError(f"value map {vm.field!r}: no such field and no headers")
        return self

    @property
    def value_lookup(self) -> dict[str, ValueMap]:
        """Step T10: normalised header -> its value map (first wins)."""
        raw = {f.name: f.raw_names for f in self.fields}
        found: dict[str, ValueMap] = {}
        for vm in self.value_maps:
            for header in vm.headers or raw.get(vm.field, ()):
                found.setdefault(normalise_header(header), vm)
        return found

    @property
    def make(self) -> str | None:
        """Step T11: the brand as a vehicle make; None for "Unknown" or a brand of several makes."""
        if self.brand == "Unknown" or "&" in self.brand or normalise_header(self.brand) in MULTI_MAKE_BRANDS:
            return None
        return self.brand

    @property
    def keys(self) -> frozenset[str]:
        return frozenset(normalise_header(h) for h in self.signature)

    @property
    def column_map(self) -> dict[str, tuple[str, str]]:
        """Step T5: normalised header -> ``(role, field)`` for every raw name with a target (first wins)."""
        found: dict[str, tuple[str, str]] = {}
        for f in self.fields:
            for raw in f.raw_names:
                name = f.targets.get(raw, f.maps_to)
                if name is not None and (target := parse_target(name)) is not None:
                    found.setdefault(normalise_header(raw), target)
        return found


@dataclass(frozen=True)
class FormatMatch:
    """Step T3's answer for one header row."""

    profile: str | None  # the chosen profile's id; None = unknown format
    brand: str | None
    score: float  # the chosen profile's score; when none is chosen, the best score
    candidates: list[dict[str, Any]] = field(default_factory=list)  # chosen first: {profile, brand, score}
    hint: str | None = None  # the brand hint used, if any
    # True: the chosen profile is the hinted brand's; False: another brand's; None: no hint or no format.
    hint_matched: bool | None = None
    hinted: dict[str, Any] | None = None  # the hinted brand's best profile, chosen or not


def _brand_words(text: str) -> frozenset[str]:
    key = normalise_header(text.replace("&", " "))
    key = BRAND_ALIASES.get(key, key)
    words = set(key.split())
    return frozenset(words - BRAND_NOISE or words)


def same_brand(hint: str, brand: str) -> bool:
    """ "Tata" and "Tata Motors", "Jaguar" and "Jaguar Land Rover", "VW" and "Volkswagen" are one brand."""
    a, b = _brand_words(hint), _brand_words(brand)
    return bool(a and b) and (a <= b or b <= a)


def load_profiles(directory: Path = FORMATS_DIR) -> tuple[FormatProfile, ...]:
    """Every ``*.yaml`` profile in ``directory``, by id. A broken or duplicate profile is an error."""
    return _load(directory.resolve())


@lru_cache(maxsize=4)
def _load(directory: Path) -> tuple[FormatProfile, ...]:
    profiles: dict[str, FormatProfile] = {}
    for path in sorted(directory.glob("*.yaml")):
        try:
            profile = FormatProfile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        except Exception as exc:
            raise ValueError(f"Format profile {path.name} is invalid: {exc}") from exc
        if profile.id in profiles:
            raise ValueError(f"Format profile id {profile.id!r} is used twice ({path.name})")
        profiles[profile.id] = profile
    return tuple(profiles.values())


def detect_format(
    header: Sequence[str], profiles: Sequence[FormatProfile] | None = None, hint: str | None = None
) -> FormatMatch:
    """Score ``header`` against every profile and choose its format.

    1. the best profile at or above ``MATCH_THRESHOLD``;
    2. else, with a ``hint``, the hinted brand's best profile at or above ``HINT_THRESHOLD``;
    3. else unknown (step T4).

    Ties go to the hinted brand, then to a checked signature (a shipped profile over a tenant draft drafted
    from the same export before the profile existed: Skoda), then to the larger signature (more evidence),
    then to the id. Scores are
    rounded to 2 decimals before they are compared, as they are reported.
    """
    found = {normalise_header(h) for h in header if h}
    hint = (hint or "").strip() or None
    scored = []
    for profile in load_profiles() if profiles is None else profiles:
        keys = profile.keys
        hits = len(keys & found)
        hinted = hint is not None and same_brand(hint, profile.brand)
        if hits or hinted:  # the hinted brand's profiles are kept even at 0 (reported, and T4's context)
            scored.append((round(hits / len(keys), 2), hinted, len(keys), profile))
    scored.sort(key=lambda s: (-s[0], not s[1], not s[3].signature_checked, -s[2], s[3].id))
    view = lambda s: {"profile": s[3].id, "brand": s[3].brand, "score": s[0]}  # noqa: E731
    best_hinted = next((s for s in scored if s[1]), None)
    chosen = scored[0] if scored and scored[0][0] >= MATCH_THRESHOLD else None
    if chosen is None and best_hinted is not None and best_hinted[0] >= HINT_THRESHOLD:
        chosen = best_hinted
    order = ([chosen] if chosen else []) + [s for s in scored if s is not chosen and s[0] > 0]
    candidates = [view(s) for s in order[:CANDIDATES]]
    hinted_view = view(best_hinted) if best_hinted else None
    if chosen is None:
        best = max((s[0] for s in scored), default=0.0)
        return FormatMatch(None, None, best, candidates, hint, None, hinted_view)
    matched = chosen[1] if hint is not None else None
    profile = chosen[3]
    return FormatMatch(profile.id, profile.brand, chosen[0], candidates, hint, matched, hinted_view)
