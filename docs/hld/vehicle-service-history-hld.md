# Vehicle Service History Workflow: High-Level Design

**Status:** draft (2026-11-26). Describes the workflow as built on branch `feature/vehicle-service-history`
(section 4) and the target flow with a format registry and central evaluator (section 5, **Planned**).
**Related:** [HLD.md](HLD.md) (the Hub platform), [vahan-report-field-mapping.md](../implementation/vahan-report-field-mapping.md)
(template page by page), [service-history-db](../implementation/service-history-db/README.md) (MongoDB schema),
[local-llm-vehicle-service-history-plan.md](../implementation/local-llm-vehicle-service-history-plan.md).

---

## 1. Purpose

A user uploads a vehicle's service records: a dealer DMS export (XLSX/XLS/CSV), invoices, job cards or photos.
The workflow returns one JSON document holding exactly the data the **Vahan Service History report** needs: the
vehicle, every service visit with its labour and part lines, the classifications the report prints (service
type, billing type, key work, component, action, body panel) and a review list of anything a person should
check. The backend stores that JSON in MongoDB and builds the report from it.

| In scope (AI service) | Out of scope (backend) |
|---|---|
| Reading spreadsheets, PDFs, scans and photos | Storing documents in MongoDB |
| Mapping each brand's column names to standard fields | Vahan/RTO lookup (registration, ownership, finance) |
| Classifying visits and lines into the template's fixed values | Report totals, averages, repeat repairs |
| Validating values (VIN, totals, dates, odometer) as review items | Health score and service schedules |
| Merging several documents of one vehicle | Rendering the PDF |

**Principle:** extract and classify, never calculate. Anything that can be computed from the stored visits is
left to the backend, so a report always matches its data.

## 2. Inputs that define the design

| Input | Role |
|---|---|
| *Service History data_Organized.xlsx* | **How to read.** 42 standard fields, the names 20 brands use for them, and one sheet per brand describing its export. Built into `columns.py`. |
| *Vahan_Service_History_Final.pdf* | **What to produce.** The 8-page report template; its fixed value lists live in `taxonomy.py`. |
| *service-history-db/schema.js* | **Where it goes.** The MongoDB collections the response is saved into. |

## 3. System context

```mermaid
flowchart LR
  User["User / app"] -->|upload files| Backend
  Backend -->|"POST /v1/workflows/vehicle-service-history/invoke<br/>multipart: documents[]"| Hub["AI Agent Hub<br/>vehicle-service-history workflow"]
  Hub --> Docling["docling-serve<br/>PDF / image to text"]
  Hub --> LLM["Text model: gpt-oss-20b (vLLM)<br/>aliases default, fast"]
  Hub --> VLM["Vision model: Qwen3-VL-4B<br/>(LM Studio on the Mac), alias vision"]
  Hub -->|"JSON: vehicle, service_visits, extras, review, documents"| Backend
  Backend --> Mongo[("MongoDB<br/>vehicles, service_visits,<br/>source_documents, vehicle_reports")]
  Backend --> Vahan["Vahan / RTO lookup"]
  Mongo --> Report["Report PDF"]
```

The backend calls the Hub's workflow API with the gateway service token and tenant headers, like any other
Hub client. The Hub needs tool grants for the workflow's tools (`vehicle.read_table`,
`vehicle.apply_column_maps`, `doc.parse`, `vehicle.split_visits`, `vehicle.plan_classification`,
`vehicle.plan_repairs`, `vehicle.assemble_history`) and the `fast` and `vision` aliases for the tenant.

## 4. Workflow (current)

Defined in [vehicle-service-history.yaml](../../config/workflows/vehicle-service-history.yaml). Steps form a DAG
and `for_each` steps run once per item. `max_parallel: 4` (first set for LM Studio's 4 parallel slots; TO RECONSIDER for vLLM).
`timeout_s: 900`, `max_items: 60`.

```mermaid
flowchart TD
  In["documents[] + input (brand, debug)"] --> T["1 tables<br/>vehicle.read_table<br/>(per document)"]
  T -->|"spreadsheet, unknown columns"| COL["2 columns · LLM maps columns<br/>3 maps · vehicle.apply_column_maps"]
  T -->|spreadsheet| X1["visits read from columns<br/>(no model)"]
  COL --> X1
  T -->|"anything else"| P["4 parse<br/>doc.parse (Docling)<br/>page forms + sections"]
  P -->|"low-quality pages"| V["5 vision<br/>LLM (vision alias) transcribes the page image"]
  P --> SP["6 split<br/>vehicle.split_visits<br/>per section: summary / patterns / repeats / windows<br/>tables read by code (D5a)"]
  V --> SP
  SP -->|"more than one vehicle"| ERR["error MULTIPLE_VEHICLES<br/>(no model call)"]
  SP --> VE["7 vehicle<br/>LLM per document header"]
  SP -->|"pieces"| E["8 visits<br/>LLM extracts one visit per piece"]
  X1 --> B["9 batches<br/>vehicle.plan_classification<br/>+ wording rules"]
  E --> B
  VE --> B
  B --> C["10 classify<br/>LLM per batch of ≤4 visits"]
  C --> R["11 repairs · vehicle.plan_repairs (E1–E7)<br/>12 repair · LLM per request (E8)"]
  R --> K["13 checks<br/>vehicle.assemble_history<br/>merge + validate (E9)"]
  K --> Out["ServiceHistory JSON"]
```

| # | Step | Kind | What it does |
|---|---|---|---|
| 1 | `tables` | tool `vehicle.read_table` | Detects the file type. Spreadsheets are read by column into visits and lines; other files are passed on to `parse`. |
| 2–3 | `columns`, `maps` | LLM (`fast`), tool `vehicle.apply_column_maps` | Only for a sheet with unknown columns (T4): the model maps the header, code checks it, and a draft profile is stored. |
| 4 | `parse` | tool `doc.parse` | Converts PDF/DOCX/images to Markdown with page markers through docling-serve; flags pages with too little text. Gives each page a form (screenshot / image / scan / digital / empty) and cuts the file into **sections** of alike pages (`documents/layout.py`). |
| 5 | `vision` | LLM (`vision`) | Transcribes each low-quality page from its image. The `vision` alias can have its own `base_url` (for example, a small vision model on the developer Mac while text stays on gpt-oss). |
| 6 | `split` | tool `vehicle.split_visits` | Fails the run with `MULTIPLE_VEHICLES` when a file prints two vehicles (two VINs or two labelled registrations). Otherwise it cuts each section into one piece per visit with no model: by the format profile (summary table or `visit_start` patterns); else by the line that repeats at every visit (**repeats**: a counter, else an ID that differs each time); else overlapping windows. A document whose tables read as visits (D5a) gets no pieces. |
| 7 | `vehicle` | LLM (`fast`) | Per document: vehicle details from its header (the main section's) and first visit. |
| 8 | `visits` | LLM (`fast`) | One call per piece: the visit and its lines, in the same shape step 1 produces. |
| 9 | `batches` | tool `vehicle.plan_classification` | Splits all visits into batches of ≤4 visits / ≈48 lines, so each call fits an 8k-token model. Labels lines whose wording names their component. Visits that code decided completely (value maps, visit rules) need no call. |
| 10 | `classify` | LLM (`fast`) | Per batch: service type, settlement type, key work, and components for the lines still unlabelled. |
| 11–12 | `repairs`, `repair` | tool `vehicle.plan_repairs`, LLM (`fast`) | E1–E7 find Tier 1 fields that are unreadable, out of format or missed; E8 asks the model again, at most a few records per document. |
| 13 | `checks` | tool `vehicle.assemble_history` | Merges everything in upload order, applies labels and accepted repairs (E9), validates, and returns the response. |

**Debug run:** with input `debug: true`, `parse` and `split` also return a `trace` (each page's form and why, the
sections; each document's format scores, each visit start found, each piece). `scripts/vsh_run_viewer.html` shows it.

A known spreadsheet takes path 1 → 9 → 10 → 13: no model reads it; the model calls are the classification (and
repairs, when E7 sends any). For Audi.xlsx (21 visits, 248 lines) that was 7 calls, about 4.5 minutes on the
earlier local model (qwen3.5-9b).

## 5. Target flow: format registry and central evaluator (partly built: ✅ marks what exists)

The current workflow (section 4) is replaced by the flow below. Two ideas drive it: **code wherever the format
is known, the model only where it is not**, and **one evaluator checks every record, whatever path it came
from**, before anything reaches the database.

```mermaid
flowchart TD
  IN["Upload: documents[]"] --> TYPE{"File type?"}

  %% Spreadsheet path
  TYPE -->|"xlsx / xls / csv"| RD["Read sheet<br/>find header row"]
  RD --> DET{"Known format?<br/>(match headers)"}
  DET -->|yes| ENG["Engine (code)<br/>read rows with format profile"]
  DET -->|no| MAP["LLM: map columns<br/>(header + 3 sample rows)"]
  MAP --> ENG

  %% Document path
  TYPE -->|"pdf / docx / image"| PARSE["Parse (Docling)<br/>text + tables per page<br/>page forms + sections"]
  PARSE --> LQ{"Low-quality pages?"}
  LQ -->|yes| VIS["Vision LLM<br/>re-read page image"]
  LQ -->|no| ONE
  VIS --> ONE{"One vehicle<br/>in the file?"}
  ONE -->|no| STOP["Error MULTIPLE_VEHICLES<br/>no model call"]
  ONE -->|yes| DDET{"Per section:<br/>known format?<br/>(signature labels, score ≥ 0.4)"}
  DDET -->|"yes, with a document layout"| LAY{"Layout finds<br/>visit starts?"}
  DDET -->|"no format, or no layout"| REP
  LAY -->|"tables read"| CEX["Code extract<br/>tables (D5a)"]
  LAY -->|"summary / patterns"| SPL["Split into visits<br/>by the profile"]
  LAY -->|"no start found"| REP["Split into visits<br/>repeated line (repeats), else windows"]
  SPL --> LEX["LLM extract<br/>one call per visit piece"]
  REP --> LEX

  %% Registry
  REG[("Format registry<br/>brand spreadsheet profiles<br/>+ document layouts")]
  REG -.-> DET
  REG -.-> ENG
  REG -.-> DDET
  REG -.-> LAY
  MAP -.->|"saved as draft<br/>(used before approval)"| REG

  %% Classification first
  ENG --> CLS
  CEX --> CLS
  LEX --> CLS
  CLS{"Classify<br/>can code decide?"}
  CLS -->|yes| CODE["Code labels<br/>value maps + wording rules"]
  CLS -->|leftovers| LCL["LLM classify<br/>small batches, fixed values only"]
  LCL --> CODE

  %% Central evaluator, after classify
  CODE --> EV
  subgraph EVALUATOR["Central Evaluator — one rule set for all paths"]
    EV{"Check every field<br/>missing · wrong type · not allowed · totals · dates · odometer"}
    EV -->|"Tier 1 fields fail"| FIX["LLM repair<br/>failing fields only + expected format"]
    FIX --> RE{"Check again"}
    RE -->|fail| NUL["null + review item"]
  end

  %% Output
  EV -->|ok| ASM
  RE -->|ok| ASM
  NUL --> ASM
  ASM["Assemble<br/>merge per RO · sort · review list"] --> OUT["Response in DB shape"]
  OUT --> BE["Backend → MongoDB → Report"]
```

Every step of this flow, with its logic, decision and what it reports for monitoring, is broken down in
[vehicle-service-history-steps.md](../implementation/vehicle-service-history-steps.md).

### 5.1 Read: two entry paths by file type

| File type | Known format | Unknown format |
|---|---|---|
| Spreadsheet (xlsx, xls, csv) | The engine reads every row with the format's profile. No model. | The model maps the columns only (header row + 3 sample rows, one short call); the same engine then reads the rows. |
| Document (pdf, docx, image) | The profile says where each visit starts (summary table or `visit_start` patterns). Docling's tables are read by code (D5a ✅). Labels such as "RO No:" are planned. | Code finds the visit start from the text itself (**repeats** ✅: a line that repeats at every visit), else windows; the model extracts each visit piece. |

**Before reading (✅ built, to reconsider):**
- `doc.parse` gives each page a form (screenshot / image / scan / digital / empty) and cuts the file into
  sections. One upload can hold several documents, so each section gets its own format.
- A file that prints more than one vehicle fails with `MULTIPLE_VEHICLES` (decision D-058).
- Planned next:
  - E11 coverage: expected visits compared with visits found.
  - A section category and a worth-reading gate.
  - Screenshot and damage-image reading on the `vision` alias, with E10 grounding.

For documents, the **low-quality check and vision** fix the *reading* (were the words read correctly?), while
**extraction** finds the *fields* (which number is the odometer, which rows are parts). A page Docling read well
skips vision but still needs extraction, because it is text, not columns.

Asking the model for a column mapping, rather than every row, keeps an unknown spreadsheet to one short call,
means the model cannot invent rows, and produces a profile that can be reused.

### 5.2 Format registry

One profile per format, built from the brand sheets of *Service History data_Organized.xlsx* (the "A, B, C, D"
of the design sketch). **Built (T3):** 20 profiles, one per brand sheet, in
`src/agent_hub/workflows/library/vehicle_service_history/formats/*.yaml` (package data), generated by
`scripts/build_format_profile.py` and loaded by `formats.py`. Layout, quirks and value maps still live in
`columns.py` and `table.py` for all brands at once.

| Part of a profile | Audi example | Status |
|---|---|---|
| Signature (headers that identify it) | 16 headers: `VIN`, `RO No`, `RO Type`, `Mileage In`, `Labor Description`, … | ✅ (trimmed against a real export only for Audi: `signature_checked`) |
| Fields: every parameter of the brand sheet (section, type, rules, description, extraction note, raw names, canonical field + tier, `columns.py` field) | `Mileage In` → canonical `odometer_reading`, tier 1, `visit.odometer_reading` | ✅ |
| Column map | each raw name's own target (`fields[].targets`, `raw name → role.field`) | ✅ T5 reads profile-first: profile, then `columns.py`; brand-specific readings via `TARGET_OVERRIDES` in the build script |
| Layout | one row per visit; labour and parts as comma-separated lists | planned (today detected per sheet in `table.py`) |
| Value maps | RO Type "Maintenance" → Regular Service; "PDI" → Other; "Others" → null (left to the classifier) | ✅ T10 (to reconsider): `value_maps`, seeded by hand for 13 profiles from the fields' `rules`; service and settlement type; the mapped value wins over the classifier; OEM-level values (PERIODIC_MAINTENANCE) not yet a target |
| Quirks | `Amount` is before tax, so tax is added; codes are sorted separately from descriptions | planned (today in `table.py`) |
| Required fields | repair order number, service date, odometer, total | tiers ✅ in `canonical.yaml` and on each field; enforced by E2 ✅ (`required.py`, format-aware) |

Shared by all profiles (✅ built): `canonical.yaml` (`canonical.py`), the dictionary's master sheet (42 canonical
fields with raw variations, type, rules, tier and report section) plus sheet 1's categories and the presence rate
of its 18 universal fields. It is T4's allowed list and E2/E3/E8's source of tiers and rules. Tier 1 has 21
fields by the sheet's rows (its summary line says 18).

**Detection** scores the file's header row against each profile's signature; a high match (for example ≥ 80% of
the signature; built with 0.8) selects the format. A **brand hint** (the brand the caller gives, else the make
the VIN names) lets that brand's profiles match from 0.6 (to reconsider), because most signatures are not yet
trimmed against a real export; it never overrides another brand's strong match, and a disagreement between the
hint and the export becomes a review note. A format chosen through the hint under 0.8 still sends its unknown columns to T4, since its signature is unchecked. Otherwise the file is treated as unknown (read with `columns.py` plus
a review note naming the closest format). **T4 (✅ built, to reconsider):** the unknown
columns that hold data are mapped by a model to `columns.py` targets, a code guard keeps only safe mappings, and
the result is stored as a **draft profile** (`approval: pending`, per tenant, MongoDB `format_profiles`). The
sheet is read at once with the draft, with review notes, and later uploads of the same export use the draft
without a model call. A tenant admin approves or rejects it (`/v1/format-profiles`); rejected drafts are no
longer used. A draft that many tenants need is copied into `formats/*.yaml` by hand.
Document layouts are added only for layouts received often: invoice designs vary far more than DMS exports.
A format with no layout is still cut into visits by its repeated visit-start line (D-059). Saving that line as a
draft document profile, the same way T4 saves sheet drafts, is planned.

### 5.3 Central evaluator

One rule set, applied to the records of every path (✅ built). Its checks moved out of `assemble.py`
into `normalise.py`, `required.py`, `checks.py` and `repair.py`. `assemble.py` now only calls them (`_check_values`),
plus two checks of its own on model line labels and empty lines. **E1 normalise is built** (`normalise.py`, to reconsider): each field's kind comes from
the contract and `canonical.yaml` (not a list in code), dates follow each document's day/month order, every path
uses the spreadsheet path's number parser, and every value gets a status (ok / missing / invalid). **E2 required fields is built** (`required.py`, to
reconsider): the Tier 1 list is `canonical.yaml`'s; VIN-or-registration and RO-or-invoice count as one field,
part fields apply to part lines only, and a field missing from a whole document is judged against its export
format: a gap only if the format carries it (or no format is known). **E3–E9 are built** (`checks.py`, `repair.py`,
to reconsider): bounds and lengths come from the dictionary's rules, a Tier 1 field that is unreadable, out of
format or (in a document) missed goes to one model repair call per document (`repairs` → `repair` steps), and
`checks` keeps an answer only when it passes the same rules again. The evaluator runs after classify.

| Check | Example failure |
|---|---|
| Required field present (Tier 1 of the data dictionary) | a visit with no repair order number or date |
| Type and format | date `31/13/2019`; odometer `"abc"` |
| Allowed values | an RO Type the format's value map does not know |
| Cross-field | parts + labour + tax ≠ total; delivery before service |
| Across records | odometer decreases; one repair order with two different totals |

- The result is a **status per field** (ok, missing, invalid), so a repair can name exactly what to fix.
- **Repair:** when required fields fail, the model gets only the failing rows and fields, the raw text, and the
  expected format and allowed values. Its answer must fit a JSON Schema and is **checked again with the same
  rules**; model output is never trusted unchecked.
- **One repair attempt.** A field that still fails stays null and becomes a review item. Nothing is silently
  guessed.
- **Since D5a:** the repair refuses 0 for an empty amount, and a value copied from another visit. "Visit N" and
  header values (a Customer ID) never become an RO number.
- **Planned:**
  - E10 grounding: every number a model gives must appear in the source text of the same page or crop.
  - E11 coverage: visits expected (summary table, "Total Visits", a visit counter) compared with visits found.
  - A confidence score per field.

### 5.4 Classify, assemble, return

- **Classify (✅ built, C1–C7):** value maps and wording rules set service type, billing, component, action and
  key work in code. A visit that code decides completely is not sent. The model classifies only the leftovers,
  in batches of at most 4 visits, with the template's fixed values (section 7). With no leftovers, `classify`
  makes no call.
- **Assemble:** merges documents of one repair order into one visit, sorts by date, collects the review list.
  Every value keeps its source (document, page).
- **Return:** the response in the MongoDB shape (section 8); the backend stores it (section 10).

### 5.5 Mapping to today's code

| Target piece | Built from |
|---|---|
| Format registry | ✅ `formats.py` + `formats/*.yaml` (one profile per brand sheet); `columns.py` stays the fallback |
| Drafted formats (T4) | ✅ `mapping.py` (prompt text, guard, draft), `vehicle.apply_column_maps`, `store/format_profiles.py`, `api/routers/format_profiles.py` (to reconsider) |
| Detect + engine | `table.py` (`_header_row`, `_build_visit`, `_list_lines`) |
| Page forms + sections | ✅ `documents/layout.py`, `docling.page_stats`, `doc.parse` |
| Document split (P1) | ✅ `split.py`: `split_sections`, `split_visits` (summary / patterns / repeats / windows), `vehicle_ids` |
| Document tables (D5a) | ✅ `pdf_tables.py` |
| Central evaluator | ✅ `normalise.py` (E1), `required.py` (E2), `checks.py` (E3–E7), `repair.py` (E8–E9) |
| Classify (code) | `rules.py` + new brand value maps |
| LLM extract / classify | today's `visits` and `classify` steps |
| Assemble | `assemble.py` without the checks |

### 5.6 Example: Audi.xlsx

`xlsx` → read → detected as format A (Audi) → engine reads 21 visits and 248 lines → evaluator passes → Audi
value maps and wording rules label most of it → the model classifies only leftover lines (PASTE, BOLT…) →
assemble → response.

This path is now built (T3–T11, C1–C4, E1–E9). The goal is about a second plus one or two short model calls.
The last measured runs (2026-11-25, before the code rules C2–C4) made 7 classify calls in 271–305 s on the
local model. The time and call count of today's code are **not measured yet**.

## 6. Components

Code is in `src/agent_hub/workflows/library/vehicle_service_history/`.

| Module | Responsibility |
|---|---|
| `columns.py` | Header name → (role, standard field), from the data dictionary and the 20 brand sheets. Roles: vehicle, visit, line, tax, hint, ignore. VIN prefix → make. |
| `table.py` | Reads spreadsheets without a model. Finds the header row; groups rows into visits; handles one-row-per-visit (comma-list cells, Audi) and one-row-per-line (Nissan, MG) layouts; adds tax when the amount column is pre-tax; keeps the workshop's own service type and warranty amounts as hints for classification. |
| `rules.py` | Labels lines from their wording ("5W30" → Engine Oil, "speed sensor" → Electrical, "Pick Up & Drop" → no component) and finds positions (front/rear, LH/RH). Rule labels win over the model's. |
| `batches.py` | Splits visits into classification batches and writes each as compact numbered text. |
| `taxonomy.py` | The template's fixed values: service types, billing types, actions, components, body panels and their report view. The workflow YAML repeats them as enums; a test keeps both in step. |
| `assemble.py` | Maps batch answers back to visits and lines, merges documents (an invoice and a job card of one repair order become one visit), normalises dates and numbers, runs the checks. |
| `models.py` | The response contract (Pydantic). |
| `tool.py` | The three native tools and their file-store plumbing. |
| `evaluation.py` | Scores responses against labelled cases (`agent-hub eval-extraction`). |

**Passing data between steps.** Tool results over 64 KB are not passed between steps, so large data (a
spreadsheet's visits, a batch's text) is written to the Hub file store and passed by `file_id`.

## 7. Classification strategy

The report prints fixed values, and a small local model is slow and unreliable at choosing them. The design
uses code first and the model second:

```mermaid
flowchart LR
  L["Each line / visit"] --> R{"Wording rule<br/>or brand value map?"}
  R -->|yes| D["Label from code<br/>(deterministic)"]
  R -->|no| M["Model chooses from<br/>the schema enum"]
  M --> V{"Valid value?<br/>Line exists?"}
  V -->|no| W["Left empty +<br/>review warning"]
  V -->|yes| D2["Label from model"]
```

- **Lines:** `rules.py` labels the clear cases (163 of Audi's 248 lines). The model sees those lines marked
  "(labelled: …)" and groups only the rest (PASTE, BOLT, SENSOR…).
- **Visits:** the model uses the workshop's own words ("RO Type: Routine Repair") as evidence, with rules in the
  prompt (Maintenance → Regular Service; repairs are never Regular Service).
- **Guard rails:** the model's answer must match a JSON Schema of the allowed values. Values outside the lists,
  line numbers a visit lacks, and one line put under two components are dropped and reported.
- **Planned (phase 2):** a profile per brand, built from its sheet, maps the workshop's values to service and
  settlement types in code (Audi "PDI" → Other; Maruti "Bodyshop" → Accident Repair; warranty amount > 0 →
  Warranty) and builds `key_work` from labelled lines. `classify` then runs only for leftovers and is skipped
  when there are none.

## 8. Response contract

`ServiceHistory` in `models.py`. Field names are the data dictionary's canonical names; fields only the template
needs use the names the MongoDB schema uses, so the backend stores the response without renaming.

```
ServiceHistory
├─ vehicle            vin, registration_number, make, model, variant, model_year, fuel_type, engine_number,
│                     body type / transmission / registration / ownership / finance fields, source
├─ service_visits[]   repair_order_number, invoice_number, service_date, delivery_date, odometer_reading,
│  │                  dealer_*, service_advisor, customer_complaint, service_type, service_package,
│  │                  service_number, settlement_type, key_work[≤3], amounts, next_service_due_date, source[]
│  └─ lines[]         line_type, operation_code/description, labor_hours, part_number/description,
│                     quantity, unit_price, amount, component, action, body_panel, position, view, source
├─ extras[]           other labelled values the documents give (OEM-specific)
├─ review[]           severity (error | warning | info), code, path, message, source
└─ documents[]        per file: status, pages, low-quality pages, truncated
```

**Conventions:** dates `YYYY-MM-DD`; amounts plain numbers in INR; unknown is `null`, never guessed. Registration,
ownership and finance fields are usually null for dealer exports: the backend fills them from Vahan.

**Planned (phase 1), so the response matches the DB fully:** `oem_service_type`, warranty amounts,
`service_category` / `settlement_category` (data dictionary values), visit-level `extras`, the dictionary's
technical fields (technician, QC status, battery health, fault codes, ECU version), `part_category`,
`fuel_type` normalised to PETROL/DIESEL/…, and `field_origins` for the vehicle.

## 9. Validation and review

Checks never change a value; they add review items (the one exception: a model repair that passed E9, named by a `MODEL_REPAIRED` item). The backend saves them on `source_documents` and marks the
document `needs_review` when any is an error.

| Area | Checks |
|---|---|
| Vehicle | VIN is 17 characters with a valid check digit; registration number format; conflicting values across documents |
| Amounts | parts + labour + tax ≈ total; line amounts add up |
| Dates | readable; delivery not before service; not in the future |
| Odometer | never decreases between visits |
| Classification | value not allowed; unknown or conflicting line numbers |
| Coverage | document partly converted or truncated; pages re-read by vision; no visits found |
| Reading | how a spreadsheet was read (mapped and unused columns, tax added, codes not attached) |

## 10. Storage handoff

The backend follows the steps in [service-history-db/README.md](../implementation/service-history-db/README.md#storing-one-ai-response):
record each upload in `source_documents` (deduplicated by SHA-256), upsert the vehicle by VIN or registration
number without overwriting Vahan or manual values, upsert visits by repair order number (else date + odometer),
save review items, then build a `vehicle_reports` snapshot. Steps 2–4 run in one transaction.

```mermaid
flowchart LR
  R["AI response"] --> V["vehicles<br/>(upsert by VIN)"]
  R --> S["service_visits<br/>(upsert by RO no.)"]
  R --> D["source_documents<br/>(review[], status)"]
  V --> VR["vehicle_reports<br/>(summary, health score)"]
  S --> VR
  Vahan["Vahan / RTO"] --> V
  Sched["service_schedules"] --> VR
```

## 11. Non-functional

| Concern | Today | Notes |
|---|---|---|
| Latency | Spreadsheet: ~4.5 min for 21 visits (classification only). PDFs add parse, vision and extraction. | Phase 2 brings spreadsheets to seconds. |
| Model | Text: gpt-oss-20b on vLLM (one L4 GPU), `max_tokens` 16384, `reasoning_effort: low` (`config/model_aliases.vllm-gptoss.yaml`). Images: the `vision` alias with its own `base_url`, Qwen3-VL-4B in LM Studio on the Mac (`config/model_aliases.gptoss-mac-vision.yaml`). Until 2026-11-29: qwen3.5-9b in LM Studio. | Aliases can point at a larger or hosted model without workflow changes. |
| Concurrency | `max_parallel: 4` | Set for LM Studio's 4 parallel slots; vLLM batches more. TO RECONSIDER. |
| Limits | 20 documents, 60 items per step, 2,000 rows per sheet, 30k characters per document for extraction, 900 s per run | Longer runs need an async job. |
| Determinism | Spreadsheet reading and checks are code; temperature 0 for the model | Phase 2 moves most classification to code. |
| Tenancy | `X-Tenant-Id` and per-tenant tool grants, as every Hub workflow | Files and results stay inside the tenant. |
| Personal data | Customer names pass through; emails and phone numbers are dropped at read time | The data dictionary asks for names to be masked in public reports. |

## 12. Failure handling

| Failure | Today | Planned (phase 3) |
|---|---|---|
| Model unloaded or reloading (LM Studio "Model unloaded", "Channel Error"; today only the `vision` alias runs on LM Studio) | HTTP 400 treated as permanent; run fails | Treat as temporary; retry after 2, 5, 10, 20 s |
| Model server down | 2 retries (0.5 s, 1.5 s), then fails | Longer backoff for the local client |
| One classify batch fails | Whole step fails; `checks` is skipped; no output | Those visits stay unclassified with a review warning; the run returns output |
| Unreadable page | Re-read by vision; noted in `documents[]` | — |
| Unknown spreadsheet layout | Not tabular, so it goes through parse + model extraction | Brand profiles cover known layouts |

## 13. Key decisions

| Decision | Why |
|---|---|
| Spreadsheets are read by code, not a model | Exact values, seconds instead of minutes, no hallucinated rows |
| One generic reader + a mapping built from the brand sheets, not one parser per brand | Most brands differ only in column names and values; a brand gets its own code only for a different layout |
| Classification in small batches | Fits an 8k-token local model; one bad answer affects at most 4 visits |
| Wording rules beat the model | A 9B model mislabels obvious lines (5W30 oil as "Engine") |
| Codes are not attached when the code list looks sorted on its own | A missing part number is better than a wrong one |
| Template values in the response, dictionary values beside them | The report prints the template's words; the dictionary keeps finer meaning (recall, PDI) |
| No calculations in the AI service | Reports are reproducible from stored data |
| Validation produces review items, never silent fixes | A person decides; the original value is kept |
| One format registry: a profile per brand export and per frequent document layout | Known formats are read by code; adding a brand is adding a profile, not code |
| One central evaluator for every path | The same rules judge spreadsheet, code-extracted and model-extracted records |
| For an unknown spreadsheet the model maps columns, not rows | One short call, no invented rows, and the mapping becomes a reusable profile |
| Model repairs are re-checked, one attempt only | Model output is never trusted unchecked; no repair loops |

## 14. Roadmap

| Phase | Work |
|---|---|
| 0 ✅ | Intake (stage S): SHA-256 per file, duplicates read once, per-file skip of unusable uploads, content-based detection of CSV, HTML-table and TSV "xls" exports and password-protected files, detection reused by `read_table`, path recorded per document ([intake plan](../implementation/vehicle-service-history-intake-plan.md)) |
| 1 | Response matches the MongoDB schema field for field (fields listed in section 8) |
| 2 | Format registry and detection: one profile per brand (✅ registry, signature, fields, detection, T4 drafted formats, column map in T5; planned: layout, value maps, required fields); service and settlement type and key work in code; `classify` only for leftovers |
| 2b | Central evaluator: move the checks out of `assemble.py`, per-field status, model repair with re-check |
| 2c | ✅ (to reconsider) Unknown spreadsheets: model column mapping into a draft profile, approval flow |
| 3 | Retries for model reloads; partial results when a batch fails |
| 4 | JSON Schema and sample response for the backend team |
| 5 | Live verification on Audi.xlsx; samples from more brands (Maruti, Hyundai) |

## 15. Open questions

- Async invocation for long uploads, so a client does not hold a request open for minutes.
- `service_schedules` data per make and model, needed for 40% of the health score.
- Which model to use in production (local vs hosted) and its context size.
- Whether Maruti and other multi-section exports are flat tables or need their own reader.
- Which missing fields trigger a model repair: Tier 1 of the data dictionary only (proposed), or more.
- T4 drafted formats (built as proposed, **to reconsider**): drafts per tenant in MongoDB vs a shared registry;
  using pending drafts before review; tenant admins approve/reject (not audited yet, no edit); targets are
  `columns.py` roles, not the 42 canonical fields; a failed mapping call still marks the workflow failed; sheets
  T2 skipped never reach the model.
- ~~The detection threshold for a known format~~: decided and built, ≥ 80% of the profile's signature headers.
- The brand-hint threshold (built: 0.6 for the given or VIN brand's profiles): to check against a real export
  of each brand, together with trimming its signature.
- Which document layouts are frequent enough to get a code extractor.
