# Plan: the whole VSH journey inside the AI service (store → metrics → PDF)

Status: plan, not built. Written 2026-12-05 on `feat/Vision_Model_Integration`.

## 1. Goal

For now the AI service also acts as the VSH backend. The front end makes **one call** and gets back the history,
the report numbers and a link to the PDF. Each step of the journey is a step in
`config/workflows/vehicle-service-history.yaml`, so it is all set up in this service.

```
FE ── POST /v1/workflows/vehicle-service-history/invoke (multipart upload)
        │
        ├─ existing steps: tables … parse … split … vehicle … visits … classify … repair … checks
        │                                   (output today = ServiceHistory JSON)
        ├─ NEW step store   : vehicle.save_history   → writes to the separate `service_history` Mongo DB
        ├─ NEW step report  : vehicle.build_report   → reads ALL of the vehicle's visits back from that DB,
        │                                               computes the metrics, saves a vehicle_reports snapshot
        ▼
response: { history, report: { report_id, metrics, pdf_url } }

FE ── GET /v1/service-history/reports/{report_id}/pdf  → application/pdf, rendered from the snapshot
FE ── GET /v1/service-history/reports/{report_id}      → the snapshot JSON (metrics), to re-open later
```

How I read "response (metrics) → save → calculate → PDF": the extraction result is saved first. The metrics are
then worked out from the database, not from this one upload, so a second file for the same car adds to its
history. The single response carries the metrics and the PDF link.

## 2. What already exists (reuse, do not rewrite)

| Need | Already in the repo |
|---|---|
| Upload + run | `api/routers/workflows.py` `invoke_workflow` (multipart, Idempotency-Key) and `workflows/runner.py` |
| Extraction output | `ServiceHistory` (`library/vehicle_service_history/models.py`): vehicle, service_visits, review, documents |
| DB design | `docs/implementation/service-history-db/schema.js` (source of truth: 5 collections, validators, indexes, `ro_unique`, `vin_unique`) |
| Metric rules | `service-history-db/report-queries.md` + the "numbers" block of `scripts/make_vsh_report.py` (lines 95–143) |
| PDF layout | `scripts/make_vsh_report.py` (reportlab, Vahan template, 8 sections) |
| Store wiring pattern | `FormatProfileStore` → `ToolExecContext.format_profiles` (`tools/context.py:75`), wired in `tools/executor/main.py:164`, `tools/executor/runner.py:297` and `api/main.py:236` |
| Mongo client | `store/db.py` `MongoDatabase` (only `agent_hub.store` may import pymongo: import-linter contract) |

## 3. Decisions (my defaults; change them before building)

| # | Decision | Default | Why |
|---|---|---|---|
| D1 | Where the "other DB" lives | Same Mongo cluster, its own **database** `service_history` (setting `HUB_SERVICE_HISTORY_DATABASE`, default `service_history`) | Separate data and roles, no new server, and transactions still work (same replica set). A separate cluster later is only a URL change: add `HUB_SERVICE_HISTORY_MONGO_URL`. |
| D2 | Save and compute: workflow steps or router code | **Workflow steps** (native tools) | You asked for the journey to be set up in this service. It also gets the run tree, audit, retries and `when:` rules for free. |
| D3 | Metrics in Python or Mongo pipelines | **Python**, a rulebook engine (§7) that runs over the vehicle's visits | The SHMS Rulebook v1.1 is the spec. A car has a few dozen visits, and the engine can be tested without Mongo against the rulebook's Worked Calculator and QA sheets. `report-queries.js` stays as the ad-hoc / reference version. |
| D4 | How the PDF reaches the FE | **URL in the response**; the PDF is rendered from the stored snapshot on each GET | No blob storage, no TTL, and the PDF always matches the stored numbers (the rule in report-queries.md). Base64 inline was rejected: a tool result is capped at 64 KB and the PDF is bigger. |
| D5 | Files with review errors | Save anyway; `source_documents.status = needs_review`; still build the report; the response carries `needs_review: true` | The FE can show the report together with a warning. Say if you would rather block the report. |
| D6 | Health score | Built as the rulebook's score engine (SC-01…17). Until DEC-02…07 are closed, the dimensions come out **NOT_SCORABLE** and the overall score is suppressed (CFG-005 `SUPPRESS`) | Every penalty and threshold in Configuration Master is TBD. Once they are filled in the config file, the score turns on with no code change (§7.4). |
| D7 | Re-uploading the same file | Upsert: vehicle by VIN (else registration); visit by `(vehicle_id, repair_order_number)` (`ro_unique`); a visit with no RO by `(vehicle_id, service_date, odometer_reading)` | No duplicate visits; the newest extraction wins. |

## 4. Build steps

### Step 1. The `service_history` database and its store

- `docs/implementation/service-history-db/schema.json`: generated from `schema.js` by `generate_docs.py` (it
  already runs `node schema.js`) and committed, so Python can read it without node.
- `store/migrate.py`: a new `ensure_service_history(db)` that reads `schema.json`, runs `createCollection` or
  `collMod` with each validator, and creates each index. `ensure_roles` gives the app and executor users
  `readWrite` on `service_history`.
- `store/service_history.py`: `ServiceHistoryStore`, with every query filtered by `tenant_id`:
  - `save(tenant_id, history, source) -> {vehicle_id, visit_ids, document_id}`: one transaction; upserts the
    vehicle, upserts the visits (D7), inserts `source_documents` with the review items.
  - `visits(tenant_id, vehicle_id)`, `vehicle(tenant_id, vehicle_id)`.
  - `insert_report(tenant_id, snapshot)`: `report_id` = `VHP-YYYYMMDD-NNN`, with NNN from a per-day counter
    (`findOneAndUpdate $inc` on a `counters` doc).
  - `report(tenant_id, report_id)`.
- Mapping from the AI output to the collections: field names already match (schema.js was written that way),
  so this is mostly `_id`/`vehicle_id`/`tenant_id`/timestamps and the `sources[]` link.

### Step 2. Wire the store into tools and API

- `tools/context.py`: `ServiceHistoryAccess` Protocol and `ToolExecContext.service_history`.
- `tools/executor/main.py`, `tools/executor/runner.py`, `api/main.py`: build `ServiceHistoryStore` the same way
  as `FormatProfileStore`. `common/settings.py`: `service_history_database`.

### Step 3. `vehicle.save_history` tool + workflow step `store`

- The checks result is passed straight in as `history`: a tool result is never larger than the 64 KB inline
  limit (a larger one fails with TOOL_RESULT_TOO_LARGE while artifacts are off), so no `history_file_id` is
  needed.
- `vehicle.save_history(history, uploads)` gives every visit its rulebook event key and calls
  `ctx.service_history.save(...)`. It returns `{vehicle_id, visit_ids, document_ids, dropped, needs_review}`;
  `dropped` lists values the DB schema could not take (left out, not a failed save).
- A history with no vehicle id (no VIN and no registration) is not saved. The step fails with `NO_VEHICLE_ID`
  and the output still holds the history.

### Step 4. Rulebook engine: calculate everything as the SHMS Rulebook v1.1 says

The full design is in §7. In short:

- `library/vehicle_service_history/rulebook/`:
  - `prepare.py`: the DP rules
  - `metrics.py`: DM-001…046
  - `score.py`: DM-047…054 and SC-01…17
  - `rulebook.yaml` (next to the code): Configuration Master, CFG-001…042
- Entry point: `evaluate(vehicle, visits, config, cutoff) -> Snapshot`.
- `vehicle.build_report(vehicle_id)` tool:
  1. Loads the vehicle and **all** its visits from the DB.
  2. Runs `evaluate`.
  3. Saves the `vehicle_reports` snapshot: every metric result, the coverage, the warnings, `rule_version`,
     `config_version` and `visit_ids`.
  4. Returns `{report_id, status, metrics: <page-2 summary>, warnings, pdf_url}`.

  Only the summary goes back inline. The full snapshot is read through the GET route, which keeps the result
  under 64 KB.

### Step 5. PDF renderer: `src/agent_hub/reports/vsh_pdf.py`

- Turn `make_vsh_report.py` from a top-level script into `render(snapshot) -> bytes`. Its section code stays.
  It reads the numbers from the snapshot instead of computing them again.
- Fixes needed on the way:
  - The hard-coded `today = date(2026, 11, 28)` and `REPORT_ID` come from the snapshot instead.
  - The macOS font path `/System/Library/Fonts/HelveticaNeue.ttc` does not exist in Docker. Bundle a TTF
    that has the ₹ glyph (Noto Sans or DejaVu Sans, both under open licences) in the package.
- Add `reportlab` to `pyproject.toml` dependencies.
- Keep `scripts/make_vsh_report.py` as a thin CLI that calls `compute` and then `render`, so the local
  JSON → PDF workflow still works.

### Step 6. Routes: `api/routers/service_history.py`

- `GET /v1/service-history/reports/{report_id}` returns the snapshot JSON.
- `GET /v1/service-history/reports/{report_id}/pdf` returns `render(snapshot)` as `application/pdf` with
  `Content-Disposition: inline`.
- Both need the same role as invoke and are tenant-scoped through the store.

### Step 7. Workflow YAML

```yaml
    - id: store
      tool: vehicle.save_history
      depends_on: [checks]
      args: {history: "${steps.checks.result}", uploads: "${input.documents}"}
    - id: report
      tool: vehicle.build_report
      depends_on: [store]
      args: {vehicle_id: "${steps.store.result.vehicle_id}"}

  output:
    history: "${steps.checks.result}"
    stored: "${steps.store.result?}"
    report: "${steps.report.result?}"
```

**Contract change:** the output is no longer the bare `ServiceHistory`; it moves under `history`. Update
`config/evals/vehicle-service-history.json`, `evaluation.py` and anything that reads `output.vehicle`.
`max_items` and `timeout_s` stay as they are: the two new steps add about 1–2 s.

### Step 8. Tests (made-up fixtures only, no customer files)

- Rulebook engine: the golden test and the QA scenarios in §7.6.
- `ServiceHistoryStore.save`: saving the same history twice gives the same visit count (D7), and tenant B cannot
  read tenant A's data.
- `render`: the result starts with `%PDF` and a snapshot with no costs renders without error.
- Router: GET for another tenant's report returns 404.
- Migrate: running `ensure_service_history` twice is a no-op.

## 5. Order and size

| Step | Depends on | Rough size |
|---|---|---|
| 1 store + migrate | — | M |
| 4 rulebook engine | — | L (54 metrics, DP rules, score engine, QA tests) |
| 5 PDF renderer | 4 | M (refactor, fonts) |
| 2 wiring | 1 | S |
| 3 save tool | 1, 2 | S |
| 6 routes | 1, 5 | S |
| 7 YAML + contract | 3, 4, 6 | S |
| 8 tests | alongside each step | — |

Steps 1 and 4 do not depend on each other and can be built in parallel. Step 4 is the largest; build it in the order of §7.5.

## 6. Out of scope (for now)

Vahan/RTO lookup (those vehicle fields stay null), the `service_schedules` data and health-score rules, an async
job for runs that take minutes (already open decision 2), a list of reports per vehicle, report re-issue,
customer-name masking in public reports (operations.md), and moving this out to the real backend later. The
store and the report code sit behind the `ServiceHistoryAccess` / `render` interfaces so that move stays small.

## 7. Rulebook calculation (SHMS Rulebook v1.1)

Source: `SHMS_Rulebook_v1.1.xlsm` (13 Nov 2026), with 54 derived metrics (DM), 38 processing rules (DP), 22
classification rules (CL), 17 score rules (SC), 42 config parameters (CFG), 40 QA tests and 24 open decisions
(DEC). Copy it into the repo as `docs/implementation/rulebook/SHMS_Rulebook_v1.1.xlsm`. The code names its rule
IDs, so a rule can be traced in both directions.

### 7.1 Pipeline: what the rulebook asks for

The order comes from rulebook START HERE note 1:

```
stored visits (DB) ─► prepare (DP rules) ─► metrics (DM-001…046) ─► score (SC / DM-047…054) ─► frozen snapshot ─► PDF
```

1. **prepare** (`prepare.py`). This step turns the workflow output into "events", and every metric reads
   events only.
   - DP-03 `event_id` = vehicle_id + (dealer_code or dealer_name) + repair_order_number. The fallback is
     service_date + odometer.
   - DP-04 one active version per event (also D7).
   - DP-05 sort by service_date, then delivery_date, then event_id.
   - DP-06 date checks: not in the future, not before `registration_date` / `model_year`. A failure becomes
     an identity warning, **QA-001/002**.
   - DP-08 odometer sequence: negative deltas and km/day jumps.
   - DP-11 null ≠ 0.
   - DP-31 coverage counts: events with date / km / cost / parts / labour, unclassified events and invalid
     pairs.
2. **metrics** (`metrics.py`). Each DM rule is one small function `dm_004(events, cfg) -> MetricResult`.
3. **score** (`score.py`). Runs SC-01 eligibility first: an identity conflict means NOT_SCORABLE. Then the three
   dimensions, the weights (DM-050…053) and the band (DM-054).
4. **snapshot** (DP-28, DP-32, SC-17). A recalculation creates a new snapshot. It never rewrites an old one.

### 7.2 Every metric has the same result shape (DP-34, DP-35)

```python
MetricResult = {
  "rule": "DM-012", "key": "cost_per_km",
  "value": 2.01, "unit": "INR/km",
  "numerator": 90990, "denominator": 45164,
  "status": "ok" | "partial" | "unavailable" | "not_scorable",
  "reason": "3 of 12 visits have no invoice amount",   # when not ok
  "warnings": ["..."], "event_ids": ["..."],
}
```

The PDF reads `status`:
- `partial` prints the value with a "partial" tag.
- `unavailable` prints "Not available" with the reason.
- `0` is printed only when the source recorded 0 (DP-35).

This means `vehicle_reports` in `schema.js` changes. Its fixed `summary` fields become `metrics: {<rule id>:
MetricResult}`, plus `coverage`, `warnings`, `rule_version` and `config_version`. Update `schema.js` and
regenerate the docs.

### 7.3 Where each rule's input comes from in the workflow output

| Rulebook needs | Workflow output field (`models.py`) | Gap |
|---|---|---|
| service_date, odometer, RO, dealer_* | `ServiceVisit.*` | none |
| Display category, CL-01…06 / DP-15 | `service_type` (already Regular / Free / Major / Accident / Other) | Warranty and recall have no category of their own and go to Other until DEC-08 |
| settlement_type, DP-12 | `settlement_type` | none |
| Event amounts, DP-10 | `total_invoice_amount`, `total_parts_amount`, `total_labor_amount`, `tax_amount`, `discount_amount` | Multiple invoices per RO are not modelled (QA-015) |
| component_id, CL-12…17 / DP-19 | `line.component` + `line.position` / `line.body_panel` (the 30-item taxonomy) | No OEM alias master (DEC-12). The taxonomy stands in for it; `Other` / null count as **unmapped** (DM-016, DM-022) |
| action, CL-07…11 / DP-20 | `line.action` (Replaced / Repaired / Paint Work / Inspected) | SERVICED and UNKNOWN are not produced. A null action becomes UNKNOWN; it is never taken to be Replaced (DM-028) |
| Part quantity and unit, DP-18 | `line.part_quantity` | No unit. Rule: fluid components (Engine Oil, Coolant, Brake Fluid, Transmission / Gear Oil) are never counted as parts (QA-018) |
| Line amounts, DP-23 / DM-029…031 | `line.amount` | Direct-line allocation only. The rest goes to an `unallocated` bucket and is never spread (CL-22, QA-016) |
| Body panel and view, DM-044 / DP-25 | `line.body_panel`, `line.view` | One generic view map, not one per model (DEC-20) |
| Identity, DP-02 / SC-01 | `vehicle.vin`, `registration_date`, `model_year` | `registration_date` stays null until the Vahan lookup exists; the check then runs on `model_year` only |
| OEM schedule, SC-02 / DP-27 | `service_number`, `service_package` + the `service_schedules` collection | The collection is empty (DEC-02) |

### 7.4 Open decisions: the default the code uses until each one is approved

All of these go in `library/vehicle_service_history/rulebook/rulebook.yaml`. Approving a decision changes the config, not the code.

| DEC | Default (the rulebook's own proposal where it gives one) |
|---|---|
| DEC-01 identity / chronology | A visit dated before registration (or before Jan 1 of `model_year`) is kept in the metrics, gets a **critical warning**, and the score becomes NOT_SCORABLE |
| DEC-02…05 schedules, penalties, severity | null, so maintenance and repair are NOT_SCORABLE. Odometer anomalies are still **detected** and listed. The odometer score turns on once CFG-018…023 are set |
| DEC-06 missing dimension | `SUPPRESS`: no overall score and no band (CFG-005) |
| DEC-07 bands | null, so no band text |
| DEC-15 km interval mean | Average over valid adjacent pairs only. The excluded pairs are counted and the result is `partial` (no bridging) |
| DEC-16 same-day visits | Both kept as events. A 0-day gap is excluded from the day average and counted |
| DEC-17 cost denominator | Both are computed: the PDF way (known spend ÷ all visits, DM-011 sample 7,582.50) and known spend ÷ costed visits. The PDF prints the first with coverage "9 of 12 visits costed" |
| DEC-18 parts count | Sum `part_quantity` of Replaced part lines, excluding fluid components. A line with no quantity makes the result `partial`; it never counts as 1 |
| DEC-11 cost allocation | Direct line amounts only, plus `unallocated` |
| DEC-14 repair scope | Major Repair + Accident Repair (CFG-041, as in the PDF) |
| DEC-23 publish gating | Report is always produced; critical warnings print on the data-notes page and the response has `status: "needs_review"` |
| Others (DEC-08…10, 12, 13, 19…22, 24) | As in §7.3. DEC-19: the PDF prints "No recorded body work in available records", never "no damage" |

### 7.5 What is built now and what waits for decisions

| Group | Rules | Now |
|---|---|---|
| Summary, page 2 | DM-001…019 | Built in full, with status and coverage |
| Timeline, page 3 | DM-020 | Built, with an undated bucket |
| Repair and component, pages 4–5 | DM-021…042 | Built on the taxonomy. Allocation is direct-line only |
| Accident and body, page 6 | DM-043…046 | Built with the generic view map |
| Score, pages 7–8 | DM-047…054, SC-01…17 | Eligibility, odometer anomaly detection, weighting and suppression are built. Maintenance and repair penalty functions are written but turn off while their config is null, so the score is NOT_SCORABLE today |

### 7.6 Tests come straight from the rulebook

- **Golden test** from the "Worked Calculator" sheet. Its E01–E12 sample is transcribed from the template PDF,
  not customer data. Expected:
  - 12 services
  - first odometer 3,056 and last 48,220; distance 45,164 km
  - 4,106 km and 183 days between visits
  - known spend 90,990, `partial` (3 blank); average 7,582.50; 2.01 INR/km
  - 3 repair visits and 9 routine; repair total 69,850
  - pre-registration warning on 7 visits, so the score is NOT_SCORABLE
- **QA-001…040**: each scenario is one pytest case named after its ID. Cases that need data the workflow does not
  produce yet (QA-015 two invoices, QA-020 OEM aliases) are `skip` with the DEC they wait for, so the gaps stay
  visible.
- QA-036 (weights do not sum to 1) and QA-038 (score out of 0–100) become config validation at load time.
