"""Step T3: the format registry and format detection."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_hub.workflows.library.vehicle_service_history.formats import (
    MATCH_THRESHOLD,
    FormatProfile,
    detect_format,
    load_profiles,
)
from agent_hub.workflows.library.vehicle_service_history.table import read_sheets
from unit.workflows.test_vehicle_service_history_table import AUDI_HEADER, AUDI_ROWS

MARUTI = FormatProfile(
    id="maruti_dms_v1",
    brand="Maruti Suzuki",
    signature=("Registration Number", "JC Number", "JC Date", "Mileage", "Bill Date", "Bill Amount"),
)


def test_shipped_profiles_load() -> None:
    loaded = load_profiles()
    # Hand-written profiles (Citroën, Jeep, Porsche, a brand's other prints) have no dictionary fields: each
    # was written from a real print, so its signature is checked.
    profiles = [p for p in loaded if p.fields]
    assert all(p.signature_checked for p in loaded if not p.fields)
    assert len(profiles) == 20  # one per brand sheet of the data dictionary
    citroen = next(p for p in loaded if p.id == "citroen_pdf_v1")
    assert citroen.document is not None and "dealer_name" in citroen.document.summary_fields
    for p in profiles:
        assert p.fields and p.parameter_count == len(p.fields), p.id
        assert all(f.tier is not None for f in p.fields if f.canonical), p.id
    audi = next(p for p in profiles if p.id == "audi_dms_v1")
    assert audi.brand == "Audi" and audi.source_kind == "spreadsheet" and "ro no" in audi.keys
    assert audi.signature_checked and len(audi.signature) == 16  # trimmed against a real export
    # Every data point of the brand sheet is kept, plus the canonical field, tier and contract field.
    vin = audi.fields[0]
    assert (vin.name, vin.section, vin.data_type) == (
        "Vehicle Identification Number (VIN)",
        "Vehicle & Ownership Details",
        "Alphanumeric",
    )
    assert "17 characters" in vin.rules and vin.description and "'VIN'" in vin.extraction_note
    assert (vin.raw_names, vin.canonical, vin.tier, vin.maps_to) == (("VIN",), "vin", 1, "vehicle.vin")
    mileage = next(f for f in audi.fields if "Mileage In" in f.raw_names)
    assert (mileage.canonical, mileage.maps_to) == ("odometer_reading", "visit.odometer_reading")


def test_audi_header_is_detected_with_spelling_differences() -> None:
    match = detect_format(AUDI_HEADER)
    assert (match.profile, match.brand, match.score) == ("audi_dms_v1", "Audi", 1.0)
    # Case, punctuation and spacing do not matter (same rule as columns.normalise_header).
    loose = [h.upper().replace(".", "") + " " for h in AUDI_HEADER]
    assert detect_format(loose).profile == "audi_dms_v1"


def test_threshold_and_candidates() -> None:
    audi = next(p for p in load_profiles() if p.id == "audi_dms_v1")
    profiles = [audi, MARUTI]
    needed = -(-len(audi.signature) * 8 // 10)  # smallest count reaching 80 %
    enough = detect_format(audi.signature[:needed], profiles)
    assert enough.profile == "audi_dms_v1" and enough.score >= MATCH_THRESHOLD
    short = detect_format(audi.signature[: needed - 1], profiles)
    assert short.profile is None and short.score < MATCH_THRESHOLD
    assert short.candidates[0]["profile"] == "audi_dms_v1"  # still reported as the closest
    # A Maruti header picks Maruti; Audi shows up as the runner-up through a shared column.
    maruti = detect_format([*MARUTI.signature, "VIN"], [MARUTI, audi])
    assert maruti.profile == "maruti_dms_v1" and maruti.score == 1.0
    assert [c["profile"] for c in maruti.candidates] == ["maruti_dms_v1", "audi_dms_v1"]
    # Nothing in common: unknown, no candidates.
    assert detect_format(["Foo", "Bar"], profiles) == detect_format([], profiles)
    assert detect_format(["Foo"], profiles).candidates == []


def test_broken_profiles_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        FormatProfile(id="x", brand="X", signature=("RO No", "ro-no"))  # same header twice
    with pytest.raises(ValidationError):
        FormatProfile(id="Bad Id", brand="X", signature=("RO No",))
    (tmp_path / "a.yaml").write_text("id: dup\nbrand: A\nsignature: [RO No]\n")
    (tmp_path / "b.yaml").write_text("id: dup\nbrand: B\nsignature: [Job No]\n")
    with pytest.raises(ValueError, match="used twice"):
        load_profiles(tmp_path)
    unknown_key = tmp_path / "unknown_key"
    unknown_key.mkdir()
    (unknown_key / "b.yaml").write_text("id: b\nbrand: B\nsignature: [Job No]\ncolour: red\n")
    with pytest.raises(ValueError, match=r"b\.yaml is invalid"):
        load_profiles(unknown_key)


def test_read_sheets_records_the_format_per_sheet() -> None:
    other = {
        "name": "Other",
        "rows": [["RO No", "Service Date", "KM", "Amount"], ["R1", "01/01/2024", "5", "9"]],
    }
    reading = read_sheets([{"name": "Sheet1", "rows": [AUDI_HEADER, *AUDI_ROWS]}, other])
    assert [(f["sheet"], f["profile"]) for f in reading.formats] == [
        ("Sheet1", "audi_dms_v1"),
        ("Other", None),
    ]
    assert reading.formats[1]["score"] < MATCH_THRESHOLD
    assert reading.visits == 3  # an unknown format is still read with the general column list


def test_t5_targets_give_each_raw_name_its_own_field() -> None:
    from agent_hub.workflows.library.vehicle_service_history.columns import role_of

    audi = next(p for p in load_profiles() if p.id == "audi_dms_v1")
    dealer = next(f for f in audi.fields if "Service Dealer" in f.raw_names)
    # One field groups the dealer's name and code; each raw name keeps its own target.
    assert dealer.maps_to == "visit.dealer_name"
    assert dealer.targets == {
        "Service Dealer Name": "visit.dealer_name",
        "Service Dealer": "visit.dealer_code",
    }
    assert audi.column_map["service dealer"] == ("visit", "dealer_code")
    assert "mileage out" not in audi.column_map  # not inherited from the "Mileage In" field
    # Shipped targets are each raw name's columns.py target (TARGET_OVERRIDES is empty).
    for profile in load_profiles():
        for f in profile.fields:
            for raw, target in f.targets.items():
                found = role_of(raw)
                assert target == (f"{found[0]}.{found[1]}" if found else None), (profile.id, raw)


def test_t5_reads_profile_first() -> None:
    header = ["RO No", "Service Date", "Reg No", "Amount", "Odo Kms"]
    rows = [header, ["R1", "01/01/2024", "KA01AB1234", "900", "5000"]]
    plain = read_sheets([{"name": "Sheet1", "rows": rows}], [])
    assert plain.mapped["Amount"] == "total_invoice_amount" and "Odo Kms" not in plain.mapped
    # A brand whose "Amount" is the parts total and whose "Odo Kms" is the odometer: the profile wins.
    brand = FormatProfile.model_validate(
        {
            "id": "acme_dms_v1",
            "brand": "Acme",
            "signature": header,
            "fields": [
                {"name": "Parts", "raw_names": ["Amount"], "targets": {"Amount": "visit.total_parts_amount"}},
                {"name": "Km", "raw_names": ["Odo Kms"], "maps_to": "visit.odometer_reading"},
            ],
        }
    )
    reading = read_sheets([{"name": "Sheet1", "rows": rows}], [brand])
    assert reading.formats[0]["profile"] == "acme_dms_v1"
    assert (
        reading.mapped["Amount"] == "total_parts_amount" and reading.mapped["Odo Kms"] == "odometer_reading"
    )
    assert reading.mapped["RO No"] == "repair_order_number"  # not in the profile: columns.py


def test_t5_targets_are_checked() -> None:
    field = {"name": "Km", "raw_names": ["Odo Kms"]}
    with pytest.raises(ValidationError, match=r"not a columns\.py target"):
        FormatProfile.model_validate(
            {"id": "x", "brand": "X", "signature": ["a"], "fields": [{**field, "targets": {"Odo Kms": "km"}}]}
        )
    with pytest.raises(ValidationError, match="not in raw_names"):
        FormatProfile.model_validate(
            {"id": "x", "brand": "X", "signature": ["a"], "fields": [{**field, "targets": {"Kms": None}}]}
        )
    with pytest.raises(ValidationError, match=r"not a columns\.py target"):
        FormatProfile.model_validate(
            {"id": "x", "brand": "X", "signature": ["a"], "fields": [{**field, "maps_to": "visit.km"}]}
        )


# 11 of the Audi profile's 16 signature headers: score 0.69, under 0.8 but over the 0.6 a hint needs.
AUDI_PART = [
    "VIN", "Reg. No.", "RO No", "RO Type", "RO Creation Date", "Mileage In", "Customer Voice",
    "Labor Description", "Part Description", "Labor Amount", "Item Amount",
]  # fmt: skip


def test_brand_names_match_loosely() -> None:
    from agent_hub.workflows.library.vehicle_service_history.formats import same_brand

    assert same_brand("Tata", "Tata Motors") and same_brand("Land Rover", "Jaguar Land Rover")
    assert (
        same_brand("VW", "Volkswagen")
        and same_brand("nissan", "Nissan & Datsun")
        and same_brand("MG", "MG Motor")
    )
    assert not same_brand("Audi", "BMW") and not same_brand("Motors", "Tata Motors")


def test_brand_hint_lets_that_brand_match_lower() -> None:
    plain = detect_format(AUDI_PART)
    assert plain.profile is None and plain.score == 0.69 and plain.hint is None
    hinted = detect_format(AUDI_PART, hint="audi")
    assert (hinted.profile, hinted.score, hinted.hint, hinted.hint_matched) == (
        "audi_dms_v1",
        0.69,
        "audi",
        True,
    )
    assert hinted.candidates[0]["profile"] == "audi_dms_v1"
    # Under the hint threshold it stays unknown, and the hinted brand's best profile is still reported.
    weak = detect_format(AUDI_PART[:8], hint="Audi")
    assert weak.profile is None and weak.hinted == {"profile": "audi_dms_v1", "brand": "Audi", "score": 0.5}
    # A hint for a brand without profiles changes nothing.
    assert detect_format(AUDI_PART, hint="Porsche").profile is None


def test_brand_hint_never_overrides_a_strong_match() -> None:
    match = detect_format(AUDI_HEADER, hint="Maruti Suzuki")
    assert (match.profile, match.score, match.hint_matched) == ("audi_dms_v1", 1.0, False)
    assert match.hinted is not None and match.hinted["brand"] == "Maruti Suzuki"


def test_brand_hint_breaks_ties() -> None:
    twin = MARUTI.model_copy(update={"id": "suzuki_dms_v1", "brand": "Suzuki Clone"})
    header = list(MARUTI.signature)
    assert detect_format(header, [twin, MARUTI]).profile == "maruti_dms_v1"  # same size: by id
    assert detect_format(header, [twin, MARUTI], hint="Suzuki Clone").profile == "suzuki_dms_v1"


def test_read_sheets_takes_the_hint_from_the_vin() -> None:
    columns = [AUDI_HEADER.index(h) for h in AUDI_PART]
    rows = [[row[i] for i in columns] for row in AUDI_ROWS]
    reading = read_sheets([{"name": "Sheet1", "rows": [AUDI_PART, *rows]}])
    (found,) = reading.formats
    assert (found["profile"], found["hint"], found["hint_source"], found["hint_matched"]) == (
        "audi_dms_v1",
        "Audi",  # WAU... is Audi's manufacturer code
        "vin",
        True,
    )
    given = read_sheets([{"name": "Sheet1", "rows": [AUDI_PART, *rows]}], brand="BMW")
    assert given.formats[0]["profile"] is None and given.formats[0]["hint_source"] == "input"


def test_t10_value_maps_are_checked_and_cover_their_words() -> None:
    from agent_hub.workflows.library.vehicle_service_history.formats import VALUE_TARGETS, ValueMap

    audi = next(p for p in load_profiles() if p.id == "audi_dms_v1")
    vm = audi.value_lookup["ro type"]
    assert vm.lookup("pdi") == (True, "Other") and vm.lookup("  MAINTENANCE ") == (True, "Regular Service")
    assert vm.lookup("Others") == (True, None) and vm.lookup("Bodyshop") == (False, None)
    # Every seeded map lists exactly its field's dictionary words, with values the classify enums allow.
    fields = {(p.id, f.name): f for p in load_profiles() for f in p.fields}
    seeded = [(p.id, m) for p in load_profiles() for m in p.value_maps]
    assert len(seeded) == 16
    for pid, m in seeded:
        assert set(m.values) == {w.strip() for w in fields[(pid, m.field)].rules.split("|")}
        assert {v for v in m.values.values() if v} <= set(VALUE_TARGETS[m.target])
    base = {"field": "RO Type", "target": "visit.service_type", "values": {"PDI": "Other"}}
    with pytest.raises(ValidationError, match="not a value-map target"):
        ValueMap.model_validate({**base, "target": "visit.dealer_name"})
    with pytest.raises(ValidationError, match="not allowed"):
        ValueMap.model_validate({**base, "values": {"PDI": "Pre Delivery"}})
    with pytest.raises(ValidationError, match="listed twice"):
        ValueMap.model_validate({**base, "values": {"PDI": "Other", "pdi": "Other"}})
    with pytest.raises(ValidationError, match="no such field"):
        FormatProfile.model_validate({"id": "x", "brand": "X", "signature": ["a"], "value_maps": [base]})


def test_t11_profile_brand_as_make() -> None:
    makes = {p.brand: p.make for p in load_profiles()}
    assert makes["Audi"] == "Audi" and makes["Tata Motors"] == "Tata Motors"
    assert makes["Jaguar Land Rover"] is None and makes["Nissan & Datsun"] is None
    unknown = FormatProfile.model_validate({"id": "t4_x", "brand": "Unknown", "signature": ["a"]})
    assert unknown.make is None


def test_a_checked_profile_beats_a_tenant_draft_on_a_tie() -> None:
    skoda = next(p for p in load_profiles() if p.id == "skoda_dms_v1")
    header = [*skoda.signature, "Sold Dealer Name"]
    # A draft made from the whole header before the profile existed: same score, larger signature.
    draft = skoda.model_copy(update={"id": "a_draft", "signature": header, "signature_checked": False})
    assert detect_format(header, [draft, skoda]).profile == "skoda_dms_v1"
