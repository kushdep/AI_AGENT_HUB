# Vehicle service history: step-by-step logic and monitoring

Granular breakdown of the target flow in [HLD section 5](../hld/vehicle-service-history-hld.md). Every step has an
ID, its logic, its output, the decision it takes, and what it reports so each run can be followed step by step.
Steps marked ✅ exist today; the rest are **Planned**.

```
S  Intake ─► T  Spreadsheet path ─┐
         └─► D  Document path ────┴─► E  Central evaluator ─► C  Classify ─► A  Assemble ─► Response
```

## Monitoring: one event per step

Every step emits one event with the same shape, so a run can be read as a timeline and compared across runs.

```json
{
  "step": "T3",                       // step ID from this document
  "document": "Audi.xlsx",
  "status": "ok",                      // ok | skipped | failed
  "decision": "known_format",          // the branch taken, when the step decides
  "reason": "signature match 1.0 (Audi)",
  "in": 21, "out": 21,                 // records in / out (rows, visits, lines, fields)
  "duration_ms": 12,
  "model": null,                       // for model steps: {"alias": "fast", "calls": 1, "tokens_in": 1172, "tokens_out": 435}
  "details": {}                        // step-specific counts listed below
}
```

- **Where it goes:** tools call `ctx.report(...)` (exists today) and the workflow step outcome records duration,
  items and usage. The events are also returned in the response under `trace[]` when the caller asks for it
  (`debug: true`), and written to the Hub log with the request id.
- **Run-level metrics** (section 7) are computed from these events.

---

## S. Intake

| ID | Step | Logic | Output | Decision | Monitor |
|---|---|---|---|---|---|
| S1 ✅ | Receive upload | Multipart `documents[]` to `POST /v1/workflows/vehicle-service-history/invoke`; each file saved to the tenant file store for 24 h (SHA-256 computed on save) | `file_id`, name, size, content type, `sha256` per file; `skipped_uploads[]` | Request rejected when > 20 files or body > 25 MB (`max_upload_bytes`). An empty, unsupported or password-protected file, or a second copy of a file, is skipped and listed in `skipped_uploads` (the workflow opts in by declaring it); 415 only when no file is usable | one `workflow_upload` log line per file: request id, size, SHA-256, kind, mismatch, skip reason |
| S2 ✅ | Detect file type | `documents/filetypes.py` `detect()`: magic bytes, never the name alone. Detected once in the router; `vehicle.read_table` reuses the `kind`. CSV recognised by consistent delimiters (comma, tab, semicolon, pipe); UTF-8, UTF-16 and Windows-1252 text; HTML tables and tab-separated text saved as `.xls`; password-protected Office files (`encrypted`). Extension mismatch flagged | `kind`: xlsx, xls, csv, html, txt, pdf, docx, image, encrypted, unsupported; `extension`, `extension_mismatch`; `path` | xlsx/xls/csv/html → **T**; pdf/docx/image/txt → **D**; encrypted/unsupported → skipped | `read_table` audit details: kind, `detected_by`, size, SHA-256, extension, mismatch, path |

## T. Spreadsheet path

| ID | Step | Logic | Output | Decision | Monitor |
|---|---|---|---|---|---|
| T1 ✅ | Read sheets | Read every sheet as text cells (XLS dates as dates); blank rows skipped and not counted; stop at 2,000 rows with data per sheet | `sheets[{name, rows, rows_read, truncated, hidden}]`, `sheet_reads` | cut sheet → `DOCUMENT_TRUNCATED` warning naming it | `sheets_read`, `rows_read`, `truncated_sheets`, `hidden_sheets` |
| T2 ✅ | Find header row | Scan the first 15 rows; map each cell with the dictionary (contact columns don't count); pick the row with the most known names that includes a visit key (RO no., invoice no. or service date), earlier row on a tie; copies of the header further down are dropped | `headers[{sheet, row, known, anchors, repeated}]`, `skipped_sheets[{sheet, reason}]` | ≥ 3 known columns and data rows below → sheet used; else skipped with a reason (a `TABLE_READ` note when other sheets were used) | `header_rows`, `known_columns`, `repeated_headers`, `skipped_sheets` |
| T3 ✅ | Detect format | `formats.py` `detect_format()`: score the header against each registry profile's signature (share of signature headers found, spellings normalised as in `columns.py`); tie → larger signature, then id. Registry = one YAML per format in `vehicle_service_history/formats/` (shipped with the package), loaded and checked once (`load_profiles`); built from the data dictionary with `scripts/build_format_profile.py --all`: 20 profiles, each with every parameter of its brand sheet (section, type, rules, description, extraction note, raw names, canonical + tier, `columns.py` field). Signature trimmed against a real export only for `audi_dms_v1` (`signature_checked`); the others use every raw name | `formats[{sheet, profile, brand, score, candidates[≤3]}]` | score ≥ 0.8 → known (**T5**); else unknown: read with the general column list + a `TABLE_READ` note naming the closest format; unknown columns with data go to **T4** | `format_profiles`, `format_scores`, `format_runner_up` |
| T4 ✅ ⚠ to reconsider | Model column mapping *(unknown format only)* | `read_sheets` lists each sheet whose format no profile matched and that has unknown columns **with data** (`TableReading.unmapped`: header, known columns, ≤ 40 unknown columns with ≤ 3 distinct sample values). `read_table` writes the model's text (`mapping.request_text`: known columns, columns to map with samples, the closest profile's mapped fields, the **allowed targets** = the 56 `columns.py` roles `role.field` with example spellings, or `none`) and returns `column_maps`. Workflow step **`columns`** (llm, `for_each` over `tables.result.*.column_maps`, skipped when there are none) answers `{columns: [{header, target}]}` (target is an enum; a test keeps it equal to `columns.TARGETS`). Tool **`vehicle.apply_column_maps`** (step `maps`, `when: always`): `mapping.check_answer` keeps a mapping only when the header was asked about, is answered once, the target is allowed, and no known column or earlier answer uses it (`ignore.contact` may repeat); `mapping.draft_profile` builds a `FormatProfile` with `approval: pending`, id `t4_<hash of the normalised header>`, signature = the whole header, `fields` = known + mapped + unmapped columns with canonical / tier from `canonical.yaml`; stored per tenant in MongoDB (`format_profiles`, `store/format_profiles.py`); the file is read again with the draft (T3 matches it at 1.0, T5 fills the mapped columns) + notes "a model mapped …; draft format … is waiting for review" and "read with format …, drafted by a model and not yet reviewed". Later uploads of the same export use the stored draft (approved or pending; rejected ones are left out) without a model call. Admins review at `/v1/format-profiles` (list, get, approve with optional brand, reject with reason) | `column_maps[]`; `maps.result = {tables, drafts[]}` | mapping kept / rejected by code | `read_table`: `column_map_requests`, `draft_formats`; `apply_column_maps`: `columns_mapped`, `columns_unmapped`, `mappings_rejected` (reasons), `draft_formats`, `drafts_saved`, `column_map_sheets`, `column_maps_unanswered`; the `columns` step's model usage |
| T5 ✅ | Map columns (profile-first) | Role (vehicle, visit, line, tax, hint, ignore) and field per column: **first the matched (or T4 draft) profile's column map**, then `columns.py` for headers the profile does not name; first column wins when two claim one field. Column map = `FormatProfile.column_map`: each raw name's own target from `fields[].targets` (`raw name → role.field`, null = not read); a field without `targets` (only hand-written profiles) gives its `maps_to` to every raw name. Why per raw name: one field may group headers that hold different things (Audi "Service Dealer Name" + "Service Dealer" = the code), so the field's `maps_to` would read the code as a second name. The build script sets each raw name's own `columns.py` target, **not** the field's `maps_to` (that would read Audi "Mileage Out" as the odometer, Kia "Labour Status Flag" as the labour total); `TARGET_OVERRIDES` in `scripts/build_format_profile.py` is where a brand that means something else by a header gets its own target (empty until a real export shows one). So packaged profiles read exactly as `columns.py` today; drafts and overrides are where profile-first changes the reading. Audi: unchanged (21 visits, 248 lines, 32 mapped columns, "Service Dealer" → dealer_code) | column roles | — | mapped, unused, ignored (contact) columns, duplicates |
| T6 ✅ | Clean cells and rows | Trim, collapse spaces, drop Excel artefacts; `-`, `NA`, `nil` → empty; drop rows with no data | clean rows | — | rows kept, rows dropped |
| T7 ✅ | Group rows into visits | Visit key: RO no. → invoice no. → date + odometer → row number. Layout: any key with several rows → one row per line, else one row per visit | visit groups, layout | layout chosen | visits, layout, key used (RO / invoice / date+km / row) |
| T8 ✅ | Build lines | One row per visit: split comma lists (lower-case fragment joins previous item); attach codes only when lists are aligned. One row per line: labour line, part line or both from each row | lines per visit | codes attached or not | lines (labour / part), visits with codes not attached |
| T9 ✅ | Amounts and tax | Sum tax columns (GST total, else CGST+SGST+IGST+UTGST, plus VAT and service tax). When total ≈ parts + labour and tax > 0, total = total + tax | amounts per visit | tax added or not | visits with tax added |
| T10 | Apply value maps | Profiles get a `value_maps` section: workshop word → contract value, e.g. Audi RO Type "PDI" → service_type Other / oem_service_type PRE_DELIVERY_INSPECTION. Seeded from the profile's `fields` whose `data_type` is "Dropdown / List": their `rules` list the words (Audi RO Type: Maintenance, Routine Repair, General Repair, PDI, Running Repair, Others); the mapping to template values is written by a person (or drafted by the model and approved, as in T4). Unknown format → no value maps; words stay hints for the classifier | visit hints + mapped values | — | mapped values, **unmapped values** (new words to add to the profile) |
| T11 ✅ / partly | Vehicle block | Most frequent value per field; make from a make column, else **the chosen profile's `brand`** (planned), else VIN prefix; fuel type from model description (TDI → DIESEL) | vehicle + field origins | — | fields filled, conflicting values, derived fields |

**Output of T:** records in the standard shape (vehicle, visits, lines, extras) + read notes → **E1**.

### Remaining work after T3 (what depends on the registry, in order)

| # | Work | Needs | Why this order |
|---|---|---|---|
| 1 ✅ | `canonical.yaml` (`canonical.py` `load_canonical()`): the master sheet's 42 canonical fields (raw variations, type, rules, tier, report section) + sheet 1's 7 categories and the presence rate of its 18 universal fields (sections 1–2 only; its section 3 is not in the brand sheets). Tiers counted from the rows: 21 / 16 / 5 (the sheet's summary line says 18 / 15 / 9). A test keeps every profile's `canonical` / `tier` in the dictionary | the data dictionary | the allowed list for T4, tiers for E2, rules for E3 / E8 |
| 2 ✅ | **T4** model column mapping → draft profile (to reconsider, see below) | 1 | unknown spreadsheets |
| 3 ✅ | **T5** profile-first column map (`fields[].targets` per raw name) | 2 | ships with T4 |
| 4 | **T10** value maps (+ **C2** uses them) | profiles | service / settlement type by code |
| 5 | **T11** make from profile brand | T3 | small |
| 6 | **E** central evaluator (E2 tiers, E4 value maps, E8 profile rules) | 1, 4 | one rule set for every path |
| 7 | Trim the 19 unchecked signatures | a real export per brand | until then those brands only match an export carrying ~all their columns |
| 8 | **D4 / D5a** document layouts | real documents | invoice designs vary; only frequent layouts |

T4 decisions taken (applied as recommended; **all marked to reconsider**):

| # | Decision | Taken | To reconsider |
|---|---|---|---|
| a | Where drafts live | MongoDB `format_profiles`, per tenant, through the storage layer (no deploy needed); frequent formats copied to `formats/*.yaml` by hand | per tenant vs shared registry (shared learns faster, but one tenant's mapping would shape another's reads); no copy-to-git tool yet |
| b | Who approves | tenant admins: `GET /v1/format-profiles[?approval=]`, `GET …/{id}`, `POST …/{id}/approve` (`brand` optional), `POST …/{id}/reject` (`reason`) | approve / reject are not in the audit log; no edit endpoint (a wrong mapping is rejected and drafted again on the next upload, replacing the rejected row) |
| c | Read with an unapproved draft | yes, at once, with review notes; pending drafts are also used for later uploads (no second model call) | whether pending drafts should be used before review |
| d | Allowed targets | the 56 `columns.py` roles, so a mapped column is read by the existing code; canonical name / tier attached in the draft | the canonical dictionary's 42 fields as targets (needs a canonical → role map) |
| e | Model failure | the `maps` step runs anyway (`when: always`): those sheets keep their first reading + a note. **But the workflow status is still `failed`** (the runner fails a workflow on any failed step), although `checks` produces the output | an "optional step" flag in the runner |
| f | Side effect | `vehicle.apply_column_maps` is a WRITE tool (it stores a draft): under a stricter autonomy level the workflow waits for approval at `maps`; tenants need a grant for it (`agent-hub migrate` syncs the tool spec) | — |
| g | Scope | only sheets T2 accepted (a header with a visit key and ≥ 3 known columns) and only unknown columns with data | sheets T2 skipped because too few headers are known never reach the model |

## D. Document path

| ID | Step | Logic | Output | Decision | Monitor |
|---|---|---|---|---|---|
| D1 ✅ | Parse | Docling converts to Markdown with `--- page N ---` markers and tables; saved to the file store | Markdown file, pages, chars | status success / partial / failure | pages, chars, status, truncated, duration |
| D2 ✅ | Find low-quality pages | Page with fewer than 40 characters of text (`min_page_chars`) | list of low-quality pages + page images | any → **D3**, none → **D4** | low-quality pages per document |
| D3 ✅ | Vision re-read | Model transcribes each low-quality page image word for word, tables as Markdown | transcript per page | — | pages re-read, model calls, tokens, duration |
| D4 | Detect document layout | Same scoring as T3 on the labels and table headers found in the parsed text. The registry already holds 14 document profiles (`source_kind` pdf / word / document: Volvo, Toyota, Tata, Renault, Nissan, MG, Mahindra, BYD, BMW, Mercedes, Honda, Hyundai, JLR; Isuzu unknown) whose `signature` are the labels their brand sheet quotes; they are untrimmed, so each needs a real document first | layout + score | known → **D5a**, unknown → **D5b** | chosen layout, score |
| D5a | Code extract *(known layout)* | Fixed label patterns ("RO No:", "KM:"); Docling tables read by their headers like spreadsheet columns | records in standard shape | — | fields found / expected |
| D5b ✅ | Model extract *(unknown layout)* | Prompt + document text (cut at 30,000 characters) + vision pages; answer forced to the JSON Schema. **Planned:** add D4's closest profile's `fields` (labels, types, rules) to the prompt | records in standard shape | — | input chars, **input truncated**, visits, lines, model call, tokens, duration |

**Output of D:** records in the standard shape → **E1**.

## E. Central evaluator (one rule set for every path)

| ID | Step | Logic | Output | Decision | Monitor |
|---|---|---|---|---|---|
| E1 | Normalise | Dates → YYYY-MM-DD, numbers → plain numbers, enums → exact allowed spelling, VIN upper-case | normalised records + **status per field** (ok / missing / invalid) | — | fields normalised, unreadable values |
| E2 | Required fields | Tier 1 of the data dictionary present? (RO no. or invoice no., service date, odometer, total; VIN or registration on the vehicle). Tiers from `canonical.yaml`. For a known format, a Tier 1 field the profile carries (`fields[].tier == 1`) but the sheet lacks is a warning of its own ("Audi exports carry RO Type; this file does not") | field status | — | missing Tier 1 fields by name |
| E3 | Type and format | VIN 17 chars + check digit; registration format; odometer 0–1,000,000; amounts ≥ 0 | field status | — | invalid fields by rule |
| E4 | Allowed values | Value in the template / dictionary list or the profile's value map (T10) | field status | — | values not allowed |
| E5 | Cross-field | parts + labour + tax ≈ total; line amounts add up; delivery ≥ service date; no future dates | field status | — | failures by rule |
| E6 | Across records | Odometer never decreases; one RO with two different values; duplicate visits | field status | — | failures by rule |
| E7 | Decide | Any **Tier 1** field missing or invalid → **E8**; otherwise → **C1**. Tier 2/3 failures become review items only | decision per record | repair or pass | records passed / sent to repair |
| E8 | Model repair | Send only failing records and fields, their raw row/text, the expected format (the profile field's `rules` + `canonical.yaml`) and allowed values; answer forced to a schema of just those fields | proposed values | — | fields sent, model call, tokens, duration |
| E9 | Re-check | Run E1–E6 on the proposed values. Pass → accepted (origin `model_repair`). Fail → field stays null + review item. **One attempt** | final records + review items | accepted or rejected | fields fixed, fields still failing |

**Output of E:** checked records + review items → **C1**.

## C. Classify

| ID | Step | Logic | Output | Decision | Monitor |
|---|---|---|---|---|---|
| C1 ✅ | Line rules | Wording rules: component, action, position ("5W30" → Engine Oil / Replaced; "Pick Up & Drop" → no component) | line labels | — | lines labelled by rule |
| C2 | Visit value maps | Profile maps → service type + category; warranty amount > 0 → Warranty; free service → Free; else Customer Paid when amounts are billed | visit labels | — | visits decided by code |
| C3 | Key work | Up to 3 phrases from labelled lines, most important first ("Battery replaced", "Engine oil changed") | `key_work` | — | visits with key work from code |
| C4 | Find leftovers | Lines without a label, visits without a service type | leftover list | none → skip **C5–C7**; some → **C5** | leftover lines, leftover visits |
| C5 ✅ | Batch leftovers | ≤ 4 visits and ≈ 48 lines per batch, written as numbered text; labelled lines marked "(labelled: …)" | batches | — | batches, visits and lines per batch |
| C6 ✅ | Model classify | One call per batch; answer forced to the template enums | answers per batch | batch failed → its visits stay unclassified + review | per batch: duration, tokens, status |
| C7 ✅ | Validate answers | Value allowed? Line number exists? One line under two components? Invalid → dropped + review. Rule labels win over model labels | applied labels | — | labels applied, dropped, conflicts; **share decided by code vs model** |

## A. Assemble and respond

| ID | Step | Logic | Output | Decision | Monitor |
|---|---|---|---|---|---|
| A1 ✅ | Merge visits across documents | Same RO / invoice no. (else date + odometer) → one visit; keep first non-null value; differing values → review | merged visits | — | visits merged, conflicts |
| A2 ✅ | Merge vehicle | One vehicle across documents; conflicts → review | vehicle | — | conflicting fields |
| A3 ✅ | Sort and finish lines | Visits by date then odometer; share a component's position across its lines; body panel → report view | ordered visits | — | — |
| A4 ✅ | Document coverage | Per file: status, pages, low-quality pages, truncated | `documents[]` | — | documents partial / truncated / failed |
| A5 | Build response | DB shape (vehicle with field origins, visits with lines and extras, review sorted by severity) | response JSON | — | visits, lines, review by severity |

---

## 7. Run-level metrics

Computed from the step events, per run and per format, to see where time goes and where quality drops.

| Metric | From | Why |
|---|---|---|
| Total duration, and duration per step | all events | where the time goes |
| Model calls and tokens per run | T4, D3, D5b, E8, C6 | cost and speed |
| Share of records read by code | T vs D5b | how much depends on the model |
| Unknown-format rate | T3, D4 | which formats to add to the registry |
| Unmapped value rate | T10 | which value maps are incomplete |
| Tier 1 failure rate, repair success rate | E2–E9 | extraction quality; whether repair helps |
| Share of labels decided by code | C1–C7 | how much classification depends on the model |
| Review items per run, by code and severity | E, C7, A | what people will have to check |
| Failed / truncated documents | D1, D5b, A4 | silent data loss |

## Example: Audi.xlsx (expected events once the planned steps exist; scores and batch counts are estimates)

| Step | Event (abridged) |
|---|---|
| S2 | kind `xlsx` → T |
| T1 | 1 sheet, 21 rows, not truncated |
| T2 | header row 0, 32 known columns, no sheets skipped |
| T3 | known: `audi_dms_v1` (Audi), score 1.0 (all 16 signature headers present) |
| T5 | 31 mapped, 5 unused (RO Posting Date, No Of Days, Invoice Footer Text, Mileage Out, Same Day Delivery) |
| T7 | 21 visits, layout one-row-per-visit, key RO |
| T8 | 248 lines; codes not attached where the lists are sorted separately |
| T9 | tax added on 21 visits |
| T11 | make Audi (from VIN), fuel DIESEL (from "35 TDI") |
| E2–E7 | all Tier 1 fields present → pass, no repair |
| C1 | 163 / 248 lines labelled by rule |
| C2–C3 | 21 / 21 visits typed by code |
| C4–C6 | 85 leftover lines → 2–3 batches → 2–3 model calls |
| A5 | 21 visits, 248 lines, review: info and warnings only |
