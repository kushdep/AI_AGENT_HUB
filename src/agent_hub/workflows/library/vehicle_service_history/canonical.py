"""The canonical field dictionary shared by every format profile (``canonical.yaml``).

Built by ``scripts/build_format_profile.py --canonical`` from the service-history data dictionary workbook:

- the master sheet ("Parameters - Data Dictionry"): the 42 canonical fields, each with its raw OEM spellings,
  data type, validation rules, priority tier (1 core, 2 diagnostic, 3 value-add) and where the Vahan report
  shows it;
- sheet 1 ("OEM Data Intelligence Report"), sections 1 and 2 only: the 7 cross-brand categories and, for the
  18 fields found in at least 70% of brands, their presence rate. Its section 3 ("brand-exclusive"
  parameters) is left out: most of those parameters appear in no brand sheet.

Planned users: step T4 (the allowed list a model maps unknown columns to), E2 (tiers), E3 / E8 (rules).
The canonical names are the contract's field names (``columns.py`` fields, the MongoDB schema).
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

CANONICAL_PATH = Path(__file__).with_name("canonical.yaml")


class Category(BaseModel):
    """One of sheet 1's cross-brand categories (section 1)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    entity: str = ""
    oem_sections: str = ""  # the brand sheets' own section names merged into this category, as written
    scope: str = ""
    presence: float | None = Field(default=None, ge=0, le=1)  # share of the 20 brands that carry it
    breadth: str = ""


class Universal(BaseModel):
    """Sheet 1 section 2: a field present in at least 70% of brands."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)  # sheet 1's own name for it, e.g. "Odometer Reading In (Mileage)"
    category: str = ""
    data_type: str = ""
    presence: float = Field(ge=0, le=1)
    oems: str = ""
    rules: str = ""


class CanonicalField(BaseModel):
    """One canonical field of the master sheet."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=r"^[a-z0-9_]+$")
    category: str = ""
    raw_variations: tuple[str, ...] = ()
    data_type: str = ""
    rules: str = ""
    tier: int = Field(ge=1, le=3)
    report_section: str = ""
    universal: Universal | None = None


class CanonicalDictionary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str = ""
    description: str = ""
    source: str = ""
    tiers: dict[int, str] = Field(default_factory=dict)
    categories: tuple[Category, ...] = ()
    fields: tuple[CanonicalField, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _consistent(self) -> CanonicalDictionary:
        names = [f.name for f in self.fields]
        if len(set(names)) != len(names):
            raise ValueError("a canonical field is listed twice")
        unknown_tiers = {f.tier for f in self.fields} - set(self.tiers)
        if self.tiers and unknown_tiers:
            raise ValueError(f"tiers without a label: {sorted(unknown_tiers)}")
        categories = {c.name for c in self.categories}
        for f in self.fields:
            if f.universal and categories and f.universal.category not in categories:
                raise ValueError(f"{f.name}: universal category {f.universal.category!r} is not listed")
        return self

    @property
    def names(self) -> frozenset[str]:
        return frozenset(f.name for f in self.fields)

    def field(self, name: str) -> CanonicalField | None:
        return next((f for f in self.fields if f.name == name), None)

    def tier(self, tier: int) -> list[CanonicalField]:
        return [f for f in self.fields if f.tier == tier]


def load_canonical(path: Path = CANONICAL_PATH) -> CanonicalDictionary:
    """The canonical dictionary, validated; an invalid file is an error."""
    return _load(path.resolve())


@lru_cache(maxsize=2)
def _load(path: Path) -> CanonicalDictionary:
    try:
        return CanonicalDictionary.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except Exception as exc:
        raise ValueError(f"{path.name} is invalid: {exc}") from exc
