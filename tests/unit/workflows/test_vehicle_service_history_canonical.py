"""The canonical field dictionary (canonical.yaml) and its agreement with the format profiles."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_hub.workflows.library.vehicle_service_history.canonical import (
    CanonicalDictionary,
    load_canonical,
)
from agent_hub.workflows.library.vehicle_service_history.formats import load_profiles


def test_shipped_dictionary_holds_every_master_field() -> None:
    canon = load_canonical()
    assert len(canon.fields) == 42 and len(canon.categories) == 7
    assert canon.tiers == {1: "Core Essential", 2: "Diagnostic/Work Detail", 3: "Value-Add Innovation"}
    # Counted from the master sheet's rows; its own summary line says 18 / 15 / 9, which they do not bear out.
    assert [len(canon.tier(t)) for t in (1, 2, 3)] == [21, 16, 5]
    odometer = canon.field("odometer_reading")
    assert odometer is not None and odometer.tier == 1 and "Kms In" in odometer.raw_variations
    assert "non-decreasing" in odometer.rules and odometer.report_section
    assert odometer.universal is not None and odometer.universal.presence == 1.0
    assert canon.field("nope") is None


def test_universal_fields_and_categories_come_from_sheet_one() -> None:
    canon = load_canonical()
    universal = {f.name: f.universal.presence for f in canon.fields if f.universal}
    assert len(universal) == 18 and universal["part_quantity"] == 0.8 and universal["vin"] == 1.0
    assert canon.field("battery_state_of_health").universal is None  # type: ignore[union-attr]
    telematics = next(c for c in canon.categories if c.name.startswith("Connected Telematics"))
    assert telematics.presence == 0.4 and telematics.entity
    # Commas inside parentheses do not split a raw variation.
    assert all("(" not in v or ")" in v for f in canon.fields for v in f.raw_variations)


def test_profiles_only_use_canonical_names_with_the_dictionary_tier() -> None:
    canon = load_canonical()
    for profile in load_profiles():
        for f in profile.fields:
            if f.canonical is None:
                continue
            entry = canon.field(f.canonical)
            assert entry is not None, (profile.id, f.name, f.canonical)
            assert f.tier == entry.tier, (profile.id, f.name)


def test_broken_dictionary_is_rejected(tmp_path: Path) -> None:
    field = {"name": "vin", "tier": 1}
    with pytest.raises(ValidationError, match="listed twice"):
        CanonicalDictionary.model_validate({"fields": [field, field]})
    with pytest.raises(ValidationError, match="without a label"):
        CanonicalDictionary.model_validate({"tiers": {2: "Diagnostic"}, "fields": [field]})
    universal = {"name": "VIN", "category": "Elsewhere", "presence": 1.0}
    with pytest.raises(ValidationError, match="not listed"):
        CanonicalDictionary.model_validate(
            {"categories": [{"name": "Vehicle"}], "fields": [{**field, "universal": universal}]}
        )
    path = tmp_path / "canonical.yaml"
    path.write_text("fields: []\n")
    with pytest.raises(ValueError, match=r"canonical\.yaml is invalid"):
        load_canonical(path)
