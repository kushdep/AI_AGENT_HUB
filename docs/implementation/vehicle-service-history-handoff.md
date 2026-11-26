# Vehicle service history: handoff context

For anyone (another Claude login or a developer) picking up the vehicle-service-history work. Read this first,
then the three docs it points to. State as of 2026-11-26, branch `feature/vehicle-service-history`, last commit
`f08de5f` ("T1 is done", which also contains T2).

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
| `config/workflows/vehicle-service-history.yaml` | The DAG: `tables` → `parse` → `vision` → `visits` (LLM) → `batches` → `classify` (LLM) → `checks` |
| `src/agent_hub/documents/extract.py` | T1: reads sheets as text cells (`_take_rows`, `_sheet`, `_xls_row`), 2,000 data rows per sheet |
| `src/agent_hub/documents/filetypes.py` | S2: file type by magic bytes |
| `.../vehicle_service_history/tool.py` | Tools `vehicle.read_table`, `vehicle.plan_classification`, `vehicle.assemble_history`; **every step's monitor fields go into `ctx.report(...)` in `read_table`** |
| `.../vehicle_service_history/table.py` | T2–T11: `find_header`, `_columns`, `_visit_key`, `_build_visit`, `pair`, `_taxes`, `_vehicle`, `read_sheets` |
| `.../vehicle_service_history/formats.py`, `formats/*.yaml` | T3: format registry and `detect_format` |
| `.../vehicle_service_history/columns.py` | The dictionary: header spelling → (role, field). `role_of`, `normalise_header`, `VISIT_KEYS`, `WMI_MAKES` |
| `.../vehicle_service_history/rules.py` | Code-first line labels (component/action) before the classify LLM |
| `.../vehicle_service_history/batches.py` | Splits visits into small classify batches |
| `.../vehicle_service_history/assemble.py` | `combine` / `assemble`: merge, checks, review entries (`DOCUMENT_TRUNCATED`, `TABLE_READ`, …) |
| `tests/unit/workflows/test_vehicle_service_history_table.py`, `tests/unit/documents/test_documents.py` | Tests for T steps |

`...` = `src/agent_hub/workflows/library`.

## 4. Status

Built: S1, S2, T1, T2, T3, T5–T9, T11 (partly), D1–D3, rule labels + classify, assemble.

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
  Signatures: only Audi is `signature_checked: true` (16 headers trimmed against Audi.xlsx; a rebuild keeps
  it). The other 19 hold every raw name the sheet quotes, so they only match an export carrying ~all of
  them: trim each against a real export, then set `signature_checked: true`. Audi.xlsx: Audi 1.0,
  runner-up BYD 0.23. openpyxl, not pandas (pandas is not installed).

**Next: T4 (unknown format → LLM column mapping → draft profile pending approval).** Profiles hold only a
signature so far; T5 (column map), T10 (value maps) and E2 (required fields) add their parts to the same
YAML. After that: T10, finish T11, then stage E (central evaluator).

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

Baseline: 952 passed, 1 skipped.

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
