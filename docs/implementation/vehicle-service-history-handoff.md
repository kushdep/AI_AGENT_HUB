# Vehicle service history: handoff context

> **Superseded (2026-12-05):** the current state is in the root `HANDOFF-vehicle-service-history.md` and the
> [HLD](../hld/vehicle-service-history-hld.md). This file is the 2026-11-26 snapshot, kept for history.

For anyone (another Claude login or a developer) picking up the vehicle-service-history work. Read this first,
then the three docs it points to. State as of 2026-11-26, branch `feature/vehicle-service-history`, last commit
`5e8dfb6` ("T3 implemented"; `f08de5f` holds T1 and T2). Docs replanned after T3, `canonical.yaml` built and T4 (draft store, admin API) and T5 profile-first implemented: not committed.

## 1. The product in one paragraph

A dealer's service-history file (DMS export as XLSX/XLS/CSV, or invoices and job cards as PDF/DOCX/images) is
uploaded to the **Agent Hub workflow** `vehicle-service-history`. The workflow returns one JSON in the shape of
the backend MongoDB schema, which is saved and later rendered into the **Vahan Service History report**
(template PDF). So: file → AI workflow → MongoDB → template report. This repo owns the middle part.

Reference inputs (on the user's machine, not in the repo):
- `~/Downloads/Audi.xlsx`: the main test file (1 sheet, 21 visits, 248 lines, header at row 0, 32 known columns)
- `~/Downloads/Vahan_Service_History_Final 1.pdf`: the report template
- `~/Downloads/Service History data_Organized.xlsx`: the data dictionary (raw OEM field variations + one sheet per brand)

## 2. Docs to read, in order

| Doc | What it holds |
|---|---|
| [HLD](../hld/vehicle-service-history-hld.md) | Design: current workflow (§4), target flow with format registry + central evaluator (§5), response contract (§8), roadmap (§14) |
| [Steps](vehicle-service-history-steps.md) | **The work list.** Every step (S, T, D, E, C, A) with logic, output, decision and monitor fields. ✅ = built |
| [Intake plan](vehicle-service-history-intake-plan.md) | How stage S was planned and built: the pattern to follow for a stage |
| [Field mapping](vahan-report-field-mapping.md) | Template field ↔ contract field |
| [ER diagram](service-history-db/er-diagram.mmd) | The MongoDB shape the response must end up in |

## 3. Code map

| File | Role |
|---|---|
| `config/workflows/vehicle-service-history.yaml` | The DAG (2026-11-26): `tables` → [`columns` (LLM, T4) → `maps`] → `parse` → `vision` → `visits` (LLM) → `batches` → `classify` (LLM) → `checks` (today also `split`, `vehicle`, `repairs`, `repair`); `batches` / `checks` take `maps.result.tables ?? tables.result` |
| `src/agent_hub/documents/extract.py` | T1: reads sheets as text cells (`_take_rows`, `_sheet`, `_xls_row`), 2,000 data rows per sheet |
| `src/agent_hub/documents/filetypes.py` | S2: file type by magic bytes |
| `.../vehicle_service_history/tool.py` | Tools `vehicle.read_table` (body in `_read_document`), `vehicle.apply_column_maps` (T4), `vehicle.plan_classification`, `vehicle.assemble_history`; **every step's monitor fields go into `ctx.report(...)`** (`read_table`; T4 also in `apply_column_maps`) |
| `.../vehicle_service_history/mapping.py` | T4: `request_text` (what the model reads), `check_answer` (the guard), `draft_profile`, `draft_id` |
| `src/agent_hub/store/format_profiles.py` | T4 drafts per tenant (`format_profiles` collection): `save_draft`, `list`, `get`, `review`; `ctx.format_profiles` in tools |
| `src/agent_hub/api/routers/format_profiles.py` | Admin review: `GET /v1/format-profiles[?approval=]`, `GET …/{id}`, `POST …/{id}/approve`, `POST …/{id}/reject` |
| `.../vehicle_service_history/table.py` | T2–T11: `find_header`, `_columns`, `_visit_key`, `_build_visit`, `pair`, `_taxes`, `_vehicle`, `read_sheets` |
| `.../vehicle_service_history/formats.py`, `formats/*.yaml` | T3: format registry and `detect_format` |
| `.../vehicle_service_history/canonical.py`, `canonical.yaml` | The 42 canonical fields (tiers, rules, variations, report section) + categories; `load_canonical()` |
| `scripts/build_format_profile.py` | Builds `formats/*.yaml` and `canonical.yaml` from the data dictionary workbook |
| `.../vehicle_service_history/columns.py` | The dictionary: header spelling → (role, field). `role_of`, `normalise_header`, `VISIT_KEYS`, `WMI_MAKES` |
| `.../vehicle_service_history/rules.py` | Code-first line labels (component/action) before the classify LLM |
| `.../vehicle_service_history/batches.py` | Splits visits into small classify batches |
| `.../vehicle_service_history/assemble.py` | `combine` / `assemble`: merge, review entries (`DOCUMENT_TRUNCATED`, `TABLE_READ`, …), E9 fixes, A5 |
| `.../vehicle_service_history/normalise.py`, `required.py`, `checks.py`, `repair.py` | Central evaluator E1, E2, E3–E7, E8–E9 |
| `tests/unit/workflows/test_vehicle_service_history_table.py`, `…_formats.py`, `…_canonical.py`, `…_mapping.py`, `tests/unit/api/test_format_profiles_api.py`, `tests/unit/documents/test_documents.py` | Tests for T steps (live Mongo: `test_format_profile_store_review_and_isolation` in `tests/integration/test_store_live.py`) |

`...` = `src/agent_hub/workflows/library`.

## 4. Status

Built: S1, S2, T1–T11 (T4, T10, T11 marked **to reconsider**; T5 profile-first), D1–D3, C1–C7 (C2–C4 to reconsider), E1–E9 (to reconsider), A1–A5 (A5 to reconsider).

Recently built:
- **T1**: per-sheet `rows_read` / `truncated` / `hidden`; blank rows not counted toward the limit; CSV
  off-by-one fixed; XLS dates read as dates; `sheet_reads` in the result; cut sheet → `DOCUMENT_TRUNCATED`
  warning naming it.
- **T2**: `find_header()` returns `HeaderFind(row, known, anchors, reason)`; skipped sheets carry a reason
  (also a `TABLE_READ` review note when other sheets were used); repeated header rows are dropped;
  `headers` / `skipped_sheets` in the result.

- **T3**: format registry = one YAML profile per brand in `vehicle_service_history/formats/` (package data,
  so Docker finds it; `config/` is not copied there). **20 profiles**, one per brand sheet of the data
  dictionary, built with `uv run python scripts/build_format_profile.py "<dictionary.xlsx>" --all --out
  src/agent_hub/workflows/library/vehicle_service_history/formats` (rebuild, don't hand-edit `fields`).
  A profile keeps everything the sheet says: title, source + `source_kind` (spreadsheet / pdf / word /
  document), sections, and per parameter `name, section, data_type, rules, description, extraction_note`
  word for word, plus `raw_names` (quoted header spellings), `canonical` + `tier` (master sheet; falls back
  to the `columns.py` field when the master lists no matching spelling) and `maps_to` (`columns.py`
  `role.field`). Meant also as context for a model (T4).
  `formats.py`: `FormatProfile` / `ProfileField`, `load_profiles()` (cached; rejects broken or duplicate
  profiles; the build script validates with the same model), `detect_format(header)` →
  `FormatMatch(profile, brand, score, candidates)`. Score = share of the signature found; ≥ 0.8 → known.
  Unknown → still read with `columns.py` plus a `TABLE_READ` note naming the closest format. Monitor
  `format_profiles`, `format_scores`, `format_runner_up`.
  **Brand hint** (⚠ to reconsider): optional workflow input `brand` → `read_table(brand=)`, else the VIN's
  make (`table.vin_brand`). Best ≥ 0.8 wins; else the hinted brand's best ≥ 0.6 (`HINT_THRESHOLD`); else
  unknown → T4 (hinted profile = model context, hint = draft brand). A hinted match under 0.8 also sends
  its unknown columns to T4 (`reason: weak_match`, monitor `column_map_reasons`); its draft (whole header)
  then wins at 1.0 next time. `same_brand` matches loosely. Notes on
  disagreement or a sub-0.8 hinted match; monitor `format_brand_hint`, `format_hint_source`,
  `format_hint_matched`. Invoke with the multipart part `input={"brand":"Audi"}` next to the `documents` parts.
  Signatures: only Audi is `signature_checked: true` (16 headers trimmed against Audi.xlsx; a rebuild keeps
  it). The other 19 hold every raw name the sheet quotes, so they only match an export carrying ~all of
  them: trim each against a real export, then set `signature_checked: true`. Audi.xlsx: Audi 1.0,
  runner-up BYD 0.23. openpyxl, not pandas (pandas is not installed).

**Next (replanned after T3; full table in the steps doc, "Remaining work after T3"):**
1. ✅ `canonical.yaml` + `canonical.py` (`load_canonical()`, `CanonicalDictionary`: `names`, `field()`,
   `tier()`): 42 fields with variations, type, rules, tier, report section, and `universal` (sheet 1 section 2
   presence) on 18 of them; 7 categories (sheet 1 section 1). Sheet 1 section 3 left out (mostly not in the
   brand sheets). Tiers from the rows: 21 / 16 / 5; the sheet's summary line (18 / 15 / 9) is wrong. Rebuild:
   `uv run python scripts/build_format_profile.py "<dictionary.xlsx>" --all --out $PKG/formats --canonical
   $PKG/canonical.yaml` (`$PKG` = `src/agent_hub/workflows/library/vehicle_service_history`).
2. ✅ ⚠ **T4** (to reconsider; decisions table in the steps doc). Flow: `read_table` → `column_maps` (sheets of
   unknown format with unknown columns that hold data; text file per sheet) → `columns` llm step (enum of the
   56 `columns.TARGETS` + `none`) → `vehicle.apply_column_maps` (`when: always`): guard → pending draft
   `t4_<hash>` stored per tenant → file read again with it + review notes. Later uploads use the stored draft
   (approved or pending). Admins: `/v1/format-profiles`. `FormatProfile.approval` (packaged = approved).
   Known gaps: a failed model call still marks the workflow `failed`; approve/reject not audited; WRITE tool
   (needs a grant; approval under strict autonomy); T2-skipped sheets never reach T4. Deploy: `agent-hub
   migrate` (collection, indexes, DB role, tool spec), restart API + executor. **Not run against LM Studio or
   live Mongo yet** — the user runs the curl calls.
3. ✅ **T5** profile-first: `_columns(header, profile)` takes the profile's `column_map` (each raw name's own
   target, `fields[].targets`), then `columns.py`. Built per raw name, not from the field's `maps_to` (Audi
   groups "Service Dealer Name" and "Service Dealer" = code in one field). Rebuilt all 20 profiles (only
   `targets` added). Brand-specific readings go in `TARGET_OVERRIDES` (build script; empty for now).
4. ✅ **T10** value maps: `FormatProfile.value_maps` (`formats.ValueMap`), seeded by hand for 13 profiles /
   16 fields (service type, settlement type); null = left to the classifier; new words → note +
   `values_unmapped`. Assemble: the mapped value wins over the classifier. Drafts copy the closest maps.
5. ✅ **T11** make: column → trusted profile brand (`hint_matched` not false, `FormatProfile.make`; the VIN's
   name when it agrees) → VIN; conflict note. Fuel from the model name (`table.fuel_of`). Monitor
   `vehicle_make_source`, `vehicle_make_conflict`, `vehicle_fuel_source`.
6. ✅ **C2–C4** (to reconsider): `rules.visit_rules` (warranty > 0 → Warranty, free service → Free, package → type;
   weak `billed` → Customer Paid), `rules.key_work_by_rule`, `rules.leftovers`; `batches.plan` sends only
   visits with leftovers; `plan_classification` returns `code` (`CodeDecisions`) and reports the counts.
   Audi.xlsx: 17 / 21 visits sent, 6 batches.
7. ✅ **E1** normalise (`normalise.py`, to reconsider): kind per field from the contract annotation + `canonical.yaml`
   `data_type`; dates per document's day/month order, T6's number parser on every path, enums + aliases;
   status ok / missing / invalid → `DATE_UNREADABLE` / `VALUE_UNREADABLE`. Monitor on `assemble_history`.
8. ✅ **E2** required fields (`required.py`, to reconsider): Tier 1 from `canonical.yaml`; one-of (VIN /
   registration, RO / invoice), line-type applicability, classified fields checked after classify, and
   format-aware gaps (`combine` passes each table's T3 profiles: carried → `FORMAT_FIELD_ABSENT`, not carried →
   monitor only, no profile → `MISSING_FIELD`). Old per-field MISSING_FIELD checks moved out of `_check_*`.
   Audi.xlsx: 4 warnings; `model_year`, `part_quantity` not in the format.
9. ✅ **E3–E9 + A5** (all to reconsider). `checks.py`: E3 bounds / lengths read from `canonical.yaml` rules
   (`bounds`), VIN, registration; E4 allowed values + make lookup; E5 totals, dates (turnaround ≤ 180 days,
   next service after the visit), part quantity × price; E6 odometer + identity conflicts on merge; E7
   `decide` (Tier 1 unreadable / out of format / not allowed, or missed on some records of a document).
   `repair.py`: E8 requests (≤ 6 records, ≤ 8 requests, page text), E9 `recheck`. New tool
   `vehicle.plan_repairs` (step `repairs`), llm step `repair` (skipped when nothing to repair), `checks` takes
   `repairs` + `repair_answers` and is `when: always`. E1–E4 run per record on the document's own paths;
   E9's accepted values are written into the records before they are built. A5: review sorted by severity,
   `vehicle.field_origins`. Audi.xlsx: data unchanged, 0 repairs, 3 `DATE_ORDER` (next service = visit date).
   Deploy: `make up` (rebuilds the image, runs migrate: `vehicle.plan_repairs` v1), then grant it per tenant
   (`POST /v1/tool-grants`, role `hub.tool_invoker`, callers direct + agent; done for `acme`, also
   `vehicle.apply_column_maps`). **Live run 2026-11-27 (LM Studio, Audi.xlsx): succeeded in 250 s**: 6
   classify calls, `repairs` 270 records passed / 0 to repair, `repair` skipped, 12 review items (3
   `DATE_ORDER`, 2 `MISSING_FIELD`, 1 `CLASSIFICATION_LINE_UNKNOWN`, 6 `TABLE_READ`). Without the grant the
   `repairs` step fails with TOOL_FORBIDDEN and the run is `failed` (the output still comes from `checks`).
   Ideas: `model_year` from the VIN's 10th character.
10. Trim the 19 unchecked signatures once real exports arrive. 11. D4/D5a document layouts (and D5b's
   closest-profile prompt) once real documents arrive (14 document profiles exist, untrimmed).

Later, not started: HLD roadmap phases 1–5 (response = DB shape, registry, evaluator, reliability, backend
handoff). pandas: decided against for T1; use only from T2 onward if it really simplifies.

## 5. How each step is implemented (the routine that has worked)

1. Explain the step first if the user asks ("senior to junior": function, logic, call chain, worked example,
   gotchas).
2. Implement in the smallest place: no pandas, no new layers unless needed.
3. Add the step's **monitor fields** to `ctx.report(...)` in `read_table`, under a `# Tn event:` comment.
4. Surface anything a reviewer must know as a review entry (warning) or a `notes` line (becomes `TABLE_READ`
   info).
5. Tests: unit tests for the logic + one `read_table` test asserting the `ctx.audit_details` fields.
6. Run checks (section 6). Format only the changed files: `ruff format` on `src tests` reflows files you did
   not touch; revert those.
7. Update the step's row in the steps doc (mark ✅, real output/monitor names) and the Audi example.
8. Don't commit unless the user says so.

## 6. Commands

The `.venv/bin/*` scripts point at a different copy of the repo (`~/Desktop/Agentic_AI/agent-hub`), so always
go through `uv run python -m ...`:

```bash
uv run python -m pytest tests/unit -q
uv run ruff check <changed files>
uv run ruff format <changed files>
uv run python -m mypy src
uv run python .venv/bin/lint-imports
```

Already broken before this work (not ours): lint-imports "Only the storage layer talks to MongoDB"
(`common/jsonutil` imports `bson`); ruff errors in `operations/migrate_ids.py`, `store/migrate.py`,
`tests/integration/test_store_live.py`.

Baseline: 1051 passed, 1 skipped (the live-Mongo store test needs `HUB_TEST_MONGO_URL`).

## 7. Running the workflow locally

- LM Studio, model `qwen/qwen3.5-9b` on a 16 GB Mac (~18 tok/s; it unloads under memory pressure).
- Qwen 3.5 needs `reasoning_effort: none`, or the JSON lands in `reasoning_content`.
- Header `X-Tenant-Id: acme` (the external ref, not the `ten_…` id, which gives 403 TENANT_NOT_PROVISIONED).
- **The user runs the curl calls** (admin roles + gateway token). Claude must not read the token file or call
  the Hub with admin roles; ask the user to run it and paste the result. The token was once pasted in chat:
  never repeat it; it should be rotated.
- For a quick check without the Hub:

```bash
uv run python -c "from agent_hub.documents.extract import extract; from agent_hub.workflows.library.vehicle_service_history.table import read_sheets; r=read_sheets(extract(open('$HOME/Downloads/Audi.xlsx','rb').read(),'xlsx').sheets); print(r.headers, r.skipped, r.visits)"
```

## 8. Known open issues

- LM Studio "Model unloaded" (HTTP 400) is treated as permanent: no retry (`client.py` ~375; backoff 0.5/1.5 s).
- One failed `for_each` item fails the whole step (`runner.py` ~355), so `checks` never runs. Idea:
  `when: always` + per-item null results.
- T2 does not handle two-row headers or header spellings missing from `columns.py`.

## 9. Working with this user

- Short, crisp answers; diagrams and tables welcome. Hinglish with analogies when asked.
- Output limited to what the Vahan template and the Mongo schema need; `document-fields` is the wrong
  workflow for this.
- The user goes step by step ("implement T2", then "T3 explain"): one step per turn, monitor fields always.
