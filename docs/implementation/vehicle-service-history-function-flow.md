# Vehicle service history: function flow

Which function calls which, from the HTTP request to the JSON (or PDF) response. Drawn from the code on
branch `feature/vehicle-service-history` on 2026-11-28 with an AST call graph of
`src/agent_hub/workflows/library/vehicle_service_history/`, plus the router, the runner and the workflow
YAML. Step IDs (S, T, D, C, E, A) follow the [steps doc](vehicle-service-history-steps.md); the diagrams are
in [vehicle-service-history-uml](vehicle-service-history-uml/README.md).

Notation: `a → b` means `a` calls `b`. Indentation is the call depth. Private helpers start with `_`.
**LLM** marks a workflow step the model runs (no Python of ours runs for it apart from the prompt text).

## 1. The whole request

```text
POST /v1/workflows/vehicle-service-history/invoke[?format=pdf]
api/routers/workflows.py · invoke_workflow
├─ _multipart_input                      S1–S2: per upload detect kind (magic bytes), sha256,
│   ├─ documents.filetypes.detect        _unusable (empty / encrypted / unreadable), duplicates,
│   ├─ _unusable                         services.files.put (MongoDB files, TTL 24 h),
│   └─ services.files.put                skipped uploads → input.skipped_uploads
├─ WorkflowRunner.invoke                 workflows/runner.py: runs the YAML DAG
│   └─ _run → _step → _step_body → _once      waves of ready steps, max_parallel, for_each, if, when
│        tool steps → DirectToolService (grants, policy, audit) → the @hub_tool function
│        llm steps  → model client (aliases fast / vision) with the step's prompt and output schema
│   ├─ _finish                           output template, run status
│   └─ _audit_invoked                    audit event workflow.invoked (status, step statuses, time)
└─ format=pdf: ServiceHistory.model_validate(output) → report.render_service_history → PDF
   else:       JSON (status, steps, output)
```

## 2. Steps and the functions behind them

| # | YAML step | Kind | Entry function | Step IDs |
|---|---|---|---|---|
| 1 | `tables` | tool, for_each document | `tool.read_table` | S2, T1–T11 |
| 2 | `columns` | LLM, if column_maps | prompt text from `mapping.request_text` | T4 |
| 3 | `maps` | tool, `when: always` | `tool.apply_column_maps` | T4 draft, re-read |
| 4 | `parse` | tool, for_each non-table document | `doc.parse` (Docling, outside this package) | D1–D2 |
| 5 | `vision` | LLM, for_each poor page | — | D3 |
| 6 | `split` | tool | `tool.split_documents` | D2b, P1, D5a |
| 7 | `vehicle` | LLM, for_each document header | prompt text from `pieces.vehicle_text` | D5b |
| 8 | `visits` | LLM, for_each piece | prompt note from `pieces.note` | D5b |
| 9 | `batches` | tool | `tool.plan_classification` | C1–C4 |
| 10 | `classify` | LLM, for_each batch | prompt text from `batches.visit_text` | C5–C7 |
| 11 | `repairs` | tool | `tool.plan_repairs` | E1–E8 |
| 12 | `repair` | LLM, for_each request | prompt text from `repair.repair_requests` | E8 |
| 13 | `checks` | tool, `when: always` | `tool.assemble_history` | E9, E1–E6, A1–A5 |

Workflow output = `steps.checks.result` (a `models.ServiceHistory`).

## 3. Step by step

### 3.1 `tables` · `tool.read_table` (S2, T1–T11)

```text
tool.read_table
├─ _profiles                             20 packaged formats/*.yaml + tenant drafts (approved, pending)
│   └─ formats.load_profiles → formats._load
└─ _read_document                        one upload
    ├─ _read_file                        file store
    ├─ filetypes.detect                  S2 kind; PDF / DOCX / image / text → result.parse = [{file_id}]
    ├─ documents.extract.extract         T1 every sheet as text cells (≤ MAX_ROWS)
    ├─ table.read_sheets                 T2–T11, per sheet
    │   ├─ find_header → _known_fields → columns.role_of → columns.normalise_header      T2
    │   ├─ vin_brand                     T3 brand hint from the VIN column (WMI)
    │   ├─ formats.detect_format         T3 score header vs every profile (≥ 0.8, hinted ≥ 0.6)
    │   │   └─ formats.same_brand → _brand_words
    │   ├─ _columns                      T5 profile column_map first, then columns.role_of
    │   │   └─ FormatProfile.column_map → columns.parse_target
    │   ├─ _is_header_again              repeated header rows (printed pages) are skipped
    │   ├─ _row_values → clean           T6 cell cleaning
    │   ├─ _group → _visit_key → _norm_key                         T7 rows → visits (RO → invoice → date+km → row)
    │   ├─ _per_line_columns → _taxes, number                      T8/T9 which amounts are per line
    │   ├─ _build_visit                  T8 lines, T9 amounts and tax
    │   │   ├─ _row_line → _line_type, number                      line-per-row sheets
    │   │   ├─ _list_lines → split_items, split_codes, pair        comma-list sheets
    │   │   ├─ _per_line_amounts, _taxes, _close
    │   ├─ _apply_value_maps → FormatProfile.value_lookup → ValueMap.lookup          T10
    │   ├─ _vehicle → fuel_of, formats.same_brand, FormatProfile.make                T11
    │   └─ _unmapped                     T4 queue: unknown columns that hold data, with samples
    ├─ _column_maps → mapping.request_text → mapping._closest, columns.target_examples
    │                                    T4 prompt text saved to the file store (when unknown columns)
    ├─ _draft_note, _unknown_format_note, _hint_note               review notes
    └─ _save                             extraction JSON → file store (TTL 1 h), extraction_file_id
```

### 3.2 `columns` (LLM, T4) and `maps` · `tool.apply_column_maps`

```text
columns (LLM)                            reads the request_text file, answers header → target
tool.apply_column_maps
├─ mapping.check_answer → columns.parse_target                     (mapped, unmapped, rejected)
├─ mapping.draft_profile                 a pending FormatProfile for this header
│   ├─ draft_id → columns.normalise_header                         same header → same draft id
│   ├─ _field → canonical.load_canonical, formats.ProfileField
│   └─ _value_maps → _closest            value maps carried over from the closest profile
├─ ctx.format_profiles.save_draft        MongoDB format_profiles, approval pending
├─ _profiles → _read_document            the sheet is read again with the draft (as 3.1)
└─ _mapped_note
```

### 3.3 Document path: `parse`, `vision`, `split`, `vehicle`, `visits`

```text
doc.parse (Docling)                      D1–D2 Markdown per page; low_quality pages listed
└─ documents/layout.page_form, sections  D2a page form + sections (docling.page_stats, pdfium text layer)
vision (LLM)                             D3 transcript of each poor page image
vehicle (LLM)                            D5b vehicle details from pieces.vehicle_text (main section's header + first visit)
visits (LLM)                             D5b one visit + lines per piece, as the extraction schema
```

With `debug: true`, `doc.parse` and `split` add a `trace` to their results (`scripts/vsh_run_viewer.html`).

No function of this package runs in `parse` and `vision`. Between them and `visits`, `vehicle.split_visits` runs:

```text
tool.split_documents
├─ split.vehicle_ids                     D2b: two VINs / registrations → ToolFailure MULTIPLE_VEHICLES
└─ split.split_sections                  P1: per doc.parse section
    ├─ split.detect_document             format profile per section
    └─ split.split_visits                summary → patterns → _repeat_starts (_shape, _counter, _distinct) → windows
pdf_tables.read                          D5a: tables read by code (read_by table / cells / model)
```

Apart from that, their results are read later by `assemble.document_inputs` and
`repair.page_texts` / `repair.vision_texts`.

### 3.4 `batches` · `tool.plan_classification` (C1–C4)

```text
tool.plan_classification
├─ _table_extractions → _read_json → _read_file                    spreadsheet extractions
├─ batches.plan                          ≤ 4 visits, ≈ 48 lines per batch, one document per batch
│   ├─ rules.leftovers                   C4: a visit with nothing left is not sent
│   │   ├─ rules.visit_rules → _amount   C2 service / settlement type from the record
│   │   └─ rules.rule_label → _description               C1 line wording rules
│   └─ _batch → visit_text
│       ├─ rules.visit_rules             strong C2 values shown as "known"
│       └─ _line_text → _short, rules.rule_label, rules.describe    "(labelled: …)" lines
├─ _save                                 each batch text → file store (text_file_id)
├─ _code_decisions                       counts for monitors
│   └─ rules.rule_label, rules.visit_rules, rules.key_work_by_rule, rules.leftovers
└─ ctx.report                            visits, decided, leftover_visits, leftover_lines, rules
```

### 3.5 `classify` (LLM, C5–C7)

One call per batch with the batch text; the answer is `{service_visits: [{visit_index, service_type,
settlement_type, service_package, key_work, components: [{lines, component, action, body_panel}]}]}`.
It is read back by `assemble.labels_for` (3.7).

### 3.6 `repairs` · `tool.plan_repairs` (E1–E8)

```text
tool.plan_repairs
├─ _table_extractions
├─ assemble.document_inputs              (name, spreadsheet, parse result, extraction) per document
├─ assemble.combine(evaluation=Evaluation())      the full assembly of 3.7, used only for its findings
├─ checks.decide → _record, required.tier1        E7: pass / repair / review per record
├─ _pages → repair.page_texts            Docling text per page
├─ repair.vision_texts                   vision transcripts per page
├─ repair.repair_requests                E8: ≤ 6 records per request, ≤ 8 requests
│   └─ _record_text → checks.locate, _known, expected
│       └─ expected → canonical.load_canonical, normalise.kind_of
├─ _save                                 request texts → file store
└─ ctx.report                            format_failures, records_to_repair, repair_requests, …
```

### 3.7 `repair` (LLM) and `checks` · `tool.assemble_history` (E9, A1–A5)

```text
repair (LLM)                             per request: {fixes: [{path, value}]}
tool.assemble_history
├─ repair.recheck                        E9: asked? once? readable? passes E3/E4?
│   └─ checks.split_path, normalise.normalise_value, normalise.kind_of, checks.check_value
├─ _table_extractions
├─ assemble.combine                      per-document results back in upload order
│   ├─ labels_for → _number              classify answers per document and visit
│   └─ assemble                          (below)
├─ REPAIR_UNANSWERED review items
└─ ctx.report                            E1–E9 monitors (format_failures, repair_fields_fixed, …)
```

`assemble.assemble`, the core (A1–A5 with the evaluator inside):

```text
assemble.assemble
├─ _apply_fixes → checks.split_path, checks.locate                 E9 accepted values into copies
├─ _order → normalise.date_order, normalise.document_dates         E1 day/month order per document
├─ _vehicle                              A2 one vehicle over all documents, field_origins
│   ├─ normalise.normalise → kind_of, normalise_value              E1
│   │   └─ normalise_value → parse_date, enum_value, table.clean, table.number
│   ├─ _report_invalid → _found          E1 unreadable values
│   └─ _check_values → checks.check_value                         E3 bounds / format, E4 allowed values
│       └─ check_value → bounds, known_makes, vin_check_digit, formats.same_brand
├─ _build_visit                          per visit of each document
│   ├─ normalise.normalise, _report_invalid, _check_values         E1, E3, E4 on the visit
│   ├─ rules.visit_rules                 C2 values
│   ├─ _apply_classes → _classified      classify answer checked against the fixed lists
│   ├─ _check_line_labels                model labels naming missing lines
│   ├─ _build_line                       per line
│   │   ├─ normalise.normalise, _report_invalid, _check_values
│   │   ├─ rules.rule_label (rule label wins over the model), rules.position_of
│   │   └─ _apply_classes, _line_type
│   ├─ _share_positions                  Front / Rear / LH / RH shared within a component
│   ├─ _key_work, rules.key_work_by_rule                           C3 when the model gave none
│   └─ _service_number → service_number_of
├─ _visit_keys, _merge                   A1 merge visits from several documents
│   └─ checks.identity_conflicts, checks.close                     E6 VALUE_CONFLICT
├─ checks.check_visit                    E5 per merged visit
│   └─ check_totals, check_dates, check_lines → close
├─ checks.check_odometer                 E6 odometer over time
├─ _check_lines_present                  NO_LINES, lines without description
├─ required.check_required               E2 Tier 1 gaps
│   └─ tier1, _grouped, _record_checks, _carried, _report_gap, formats.load_profiles
├─ _coverage, _skipped                   A4 coverage rows, skipped uploads
└─ models.ServiceHistory                 A3 sorted visits, A5 review sorted by severity
```

## 4. Outside the workflow run

| Function | Called from | What it does |
|---|---|---|
| `report.render_service_history` | `invoke_workflow` with `?format=pdf`; `scripts/download_vehicle_service_history.py` | Vahan PDF (reportlab): `_vehicle_page`, `_summary`, `_timeline`, `_repair_register`, `_repair_patterns`, `_body_repairs`, `_chrome`; owner name masked by `_masked_owner` |
| `evaluation.report` | `agent_hub.cli eval-extraction` | Scores saved responses against a labelled dataset: `score_case → _pair, _score_fields → same`, `_timings` |
| Format draft review | `api/routers/format_profiles.py` | `GET /v1/format-profiles`, `POST …/approve`, `POST …/reject` on the drafts `maps` saved |

## 5. Shared building blocks

| Module | Used by | Holds |
|---|---|---|
| `models.py` | every step | Pydantic contract: `ServiceHistory`, `Vehicle`, `ServiceVisit`, `ServiceLine`, `ReviewItem`, `Source`, `DocumentCoverage`, `Extra` |
| `taxonomy.py` | `assemble`, prompts | Fixed report values: `SERVICE_TYPES`, `BILLING_TYPES`, `COMPONENTS`, `ACTIONS`, `PANELS`, `PANEL_VIEWS` |
| `canonical.py` + `canonical.yaml` | `checks`, `required`, `normalise`, `mapping`, `repair` | Field dictionary: tiers, types, rules (`load_canonical`) |
| `columns.py` | `table`, `formats`, `mapping`, `checks` | Header normalising, known spellings, `role_of`, `parse_target`, `TARGETS` |
| `formats.py` + `formats/*.yaml` | `table`, `tool`, `required`, `checks`, `mapping` | Format profiles: `detect_format`, `column_map`, `value_lookup`, `make`, `same_brand` |
| `rules.py` | `batches`, `assemble`, `tool` | C1 `rule_label`, `position_of`; C2 `visit_rules`; C3 `key_work_by_rule`; C4 `leftovers` |
| `normalise.py` | `assemble`, `repair` | E1: `kind_of`, `normalise_value`, `parse_date`, `date_order`, `enum_value` |
| `required.py` | `assemble`, `checks` | E2: `tier1`, `check_required` |
| `checks.py` | `assemble`, `tool`, `repair` | E3–E7: `check_value`, `check_visit`, `check_odometer`, `identity_conflicts`, `Evaluation`, `decide`, `locate`, `split_path` |
| `repair.py` | `tool` | E8 `repair_requests`, E9 `recheck`, `page_texts`, `vision_texts` |
| `mapping.py` | `tool` | T4 prompt text, answer check, draft profile |
| `batches.py` | `tool` | Classification batches and their text |

## 6. Module dependencies (who imports whom)

```text
tool ──► table ──► columns, formats
     ──► mapping ──► columns, formats, canonical
     ──► batches ──► rules
     ──► assemble ──► normalise, checks, required, rules, taxonomy, models
     ──► checks ──► canonical, normalise, required, columns, formats
     ──► repair ──► checks, normalise, canonical
table ──► columns, formats
formats ──► columns, taxonomy
normalise ──► canonical, columns, taxonomy, table (clean, number)
required ──► canonical, formats, models
report ──► models          (PDF only)
evaluation ──► models      (offline scoring)
columns                    (imports nothing of the package)
```

`normalise` imports `table.clean` / `table.number`, so the evaluator depends on the spreadsheet module for
cell cleaning (TO RECONSIDER: move both to a small shared module).

## 7. Where a value can come from

Vehicle make and fuel type carry `Vehicle.field_origins`; `table._vehicle` records the source in
`vehicle_read` (`make_source`, `fuel_source`) and `assemble` maps it with `VEHICLE_ORIGINS`.

| Origin | Function that sets it | Shown as |
|---|---|---|
| A column or a document's own text | `table.read_sheets` (T5), `visits` (D5b) | `service_record` (the default) |
| Format profile brand | `table.read_sheets` (`FormatProfile.make`) → `table._vehicle` (T11) | `format_profile` |
| VIN manufacturer code | `table.vin_brand` → `table._vehicle` | `vin_decode` |
| Model or variant name ("Q3 35 TDI" → DIESEL) | `table.fuel_of` → `table._vehicle` | `model_name` |
| Model repair | `repair` → `repair.recheck` → `assemble._apply_fixes` | `model_repair`, review `MODEL_REPAIRED` |

Visit and line classes have no origin field; where they come from:

| Source | Function |
|---|---|
| Workshop word → template value | `table._apply_value_maps` (T10) |
| Code rules | `rules.visit_rules` (C2), `rules.rule_label` (C1, wins over the model), `rules.key_work_by_rule` (C3) |
| Model classification | `classify` → `assemble.labels_for` → `assemble._apply_classes` |
