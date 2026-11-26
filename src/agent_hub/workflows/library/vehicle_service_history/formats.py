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

Step T4 drafts a profile for a sheet whose format is unknown (a model maps its unknown columns); drafts are
stored per tenant (``store.format_profiles``) with ``approval: pending`` and passed to ``detect_format`` with
the packaged ones. Step T5 reads a matched sheet **profile-first**: a header a profile field lists in
``raw_names`` takes that raw name's own target (``fields[].targets``); any other header falls back to
``columns.py``.
"""

from __future__ import annotations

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

FORMATS_DIR = Path(__file__).with_name("formats")
MATCH_THRESHOLD = 0.8
CANDIDATES = 3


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

    @field_validator("signature")
    @classmethod
    def _distinct(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        keys = [normalise_header(h) for h in value]
        if not all(keys):
            raise ValueError("a signature header is empty")
        if len(set(keys)) != len(keys):
            raise ValueError("the signature repeats a header")
        return value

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
    score: float  # the best profile's score, chosen or not
    candidates: list[dict[str, Any]] = field(default_factory=list)  # best first: {profile, brand, score}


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


def detect_format(header: Sequence[str], profiles: Sequence[FormatProfile] | None = None) -> FormatMatch:
    """Score ``header`` against every profile; the best one at or above ``MATCH_THRESHOLD`` is chosen.

    Ties go to the profile with the larger signature (more evidence), then to the id.
    """
    found = {normalise_header(h) for h in header if h}
    scored = []
    for profile in load_profiles() if profiles is None else profiles:
        keys = profile.keys
        hits = len(keys & found)
        if hits:
            scored.append((hits / len(keys), len(keys), profile))
    scored.sort(key=lambda s: (-s[0], -s[1], s[2].id))
    candidates = [
        {"profile": p.id, "brand": p.brand, "score": round(s, 2)} for s, _, p in scored[:CANDIDATES]
    ]
    if not scored:
        return FormatMatch(None, None, 0.0)
    score, best = round(scored[0][0], 2), scored[0][2]  # decided on the score that is reported
    if score < MATCH_THRESHOLD:
        return FormatMatch(None, None, score, candidates)
    return FormatMatch(best.id, best.brand, score, candidates)
