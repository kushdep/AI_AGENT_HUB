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
  "reason": "signature match 0.93 (Audi)",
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
| T3 ✅ | Detect format | `formats.py` `detect_format()`: score the header against each registry profile's signature (share of signature headers found, spellings normalised as in `columns.py`); tie → larger signature, then id. Registry = one YAML per format in `vehicle_service_history/formats/` (shipped with the package), loaded and checked once (`load_profiles`); built from the data dictionary with `scripts/build_format_profile.py --all`: 20 profiles, each with every parameter of its brand sheet (section, type, rules, description, extraction note, raw names, canonical + tier, `columns.py` field). Signature trimmed against a real export only for `audi_dms_v1` (`signature_checked`); the others use every raw name | `formats[{sheet, profile, brand, score, candidates[≤3]}]` | score ≥ 0.8 → known (**T5**); else unknown: read with the general column list (until **T4** exists) + a `TABLE_READ` note naming the closest format | `format_profiles`, `format_scores`, `format_runner_up` |
| T4 | Model column mapping *(unknown format only)* | Send header row + 3 sample rows; model returns header → standard field; reject fields not in the standard list and duplicate targets; save as draft profile **pending approval** | draft profile | — | mapped / unmapped columns, rejected mappings, model call, draft profile id |
| T5 ✅ | Map columns | Apply the profile's column map: role (vehicle, visit, line, tax, hint, ignore) and field per column; first column wins on duplicates | column roles | — | mapped, unused, ignored (contact) columns, duplicates |
| T6 ✅ | Clean cells and rows | Trim, collapse spaces, drop Excel artefacts; `-`, `NA`, `nil` → empty; drop rows with no data | clean rows | — | rows kept, rows dropped |
| T7 ✅ | Group rows into visits | Visit key: RO no. → invoice no. → date + odometer → row number. Layout: any key with several rows → one row per line, else one row per visit | visit groups, layout | layout chosen | visits, layout, key used (RO / invoice / date+km / row) |
| T8 ✅ | Build lines | One row per visit: split comma lists (lower-case fragment joins previous item); attach codes only when lists are aligned. One row per line: labour line, part line or both from each row | lines per visit | codes attached or not | lines (labour / part), visits with codes not attached |
| T9 ✅ | Amounts and tax | Sum tax columns (GST total, else CGST+SGST+IGST+UTGST, plus VAT and service tax). When total ≈ parts + labour and tax > 0, total = total + tax | amounts per visit | tax added or not | visits with tax added |
| T10 | Apply value maps | Profile maps the workshop's words: RO type → `oem_service_type`, service type, service category; warranty amounts kept | visit hints + mapped values | — | mapped values, **unmapped values** (new words to add to the profile) |
| T11 ✅ / partly | Vehicle block | Most frequent value per field; make from VIN prefix; fuel type from model description (TDI → DIESEL) | vehicle + field origins | — | fields filled, conflicting values, derived fields |

**Output of T:** records in the standard shape (vehicle, visits, lines, extras) + read notes → **E1**.

## D. Document path

| ID | Step | Logic | Output | Decision | Monitor |
|---|---|---|---|---|---|
| D1 ✅ | Parse | Docling converts to Markdown with `--- page N ---` markers and tables; saved to the file store | Markdown file, pages, chars | status success / partial / failure | pages, chars, status, truncated, duration |
| D2 ✅ | Find low-quality pages | Page with fewer than 40 characters of text (`min_page_chars`) | list of low-quality pages + page images | any → **D3**, none → **D4** | low-quality pages per document |
| D3 ✅ | Vision re-read | Model transcribes each low-quality page image word for word, tables as Markdown | transcript per page | — | pages re-read, model calls, tokens, duration |
| D4 | Detect document layout | Match labels and table headers against registry layouts (e.g. "Audi Chennai tax invoice") | layout + score | known → **D5a**, unknown → **D5b** | chosen layout, score |
| D5a | Code extract *(known layout)* | Fixed label patterns ("RO No:", "KM:"); Docling tables read by their headers like spreadsheet columns | records in standard shape | — | fields found / expected |
| D5b ✅ | Model extract *(unknown layout)* | Prompt + document text (cut at 30,000 characters) + vision pages; answer forced to the JSON Schema | records in standard shape | — | input chars, **input truncated**, visits, lines, model call, tokens, duration |

**Output of D:** records in the standard shape → **E1**.

## E. Central evaluator (one rule set for every path)

| ID | Step | Logic | Output | Decision | Monitor |
|---|---|---|---|---|---|
| E1 | Normalise | Dates → YYYY-MM-DD, numbers → plain numbers, enums → exact allowed spelling, VIN upper-case | normalised records + **status per field** (ok / missing / invalid) | — | fields normalised, unreadable values |
| E2 | Required fields | Tier 1 of the data dictionary present? (RO no. or invoice no., service date, odometer, total; VIN or registration on the vehicle) | field status | — | missing Tier 1 fields by name |
| E3 | Type and format | VIN 17 chars + check digit; registration format; odometer 0–1,000,000; amounts ≥ 0 | field status | — | invalid fields by rule |
| E4 | Allowed values | Value in the template / dictionary list or the profile's value map | field status | — | values not allowed |
| E5 | Cross-field | parts + labour + tax ≈ total; line amounts add up; delivery ≥ service date; no future dates | field status | — | failures by rule |
| E6 | Across records | Odometer never decreases; one RO with two different values; duplicate visits | field status | — | failures by rule |
| E7 | Decide | Any **Tier 1** field missing or invalid → **E8**; otherwise → **C1**. Tier 2/3 failures become review items only | decision per record | repair or pass | records passed / sent to repair |
| E8 | Model repair | Send only failing records and fields, their raw row/text, the expected format and allowed values; answer forced to a schema of just those fields | proposed values | — | fields sent, model call, tokens, duration |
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
