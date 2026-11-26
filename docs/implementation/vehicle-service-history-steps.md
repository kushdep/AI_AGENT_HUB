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
| T3 ✅ | Detect format | `formats.py` `detect_format()`: score the header against each registry profile's signature (share of signature headers found, spellings normalised as in `columns.py`, rounded to 2 decimals); tie → hinted brand, then larger signature, then id. **Brand hint** ⚠ to reconsider: the workflow's optional `input.brand` (`vehicle.read_table` arg `brand`), else the make the sheet's VIN column names (`table.vin_brand`: manufacturer code, `WMI_MAKES`). Order: (1) best profile ≥ 0.8; (2) else the hinted brand's best profile ≥ **0.6** (`HINT_THRESHOLD`, because 19 signatures are untrimmed); (3) else unknown → T4. The hint never overrides: another brand ≥ 0.8 and higher wins and the answer says `hint_matched: false`. Brand names match loosely (`same_brand`: "Tata" = "Tata Motors", "Land Rover" = "Jaguar Land Rover", "VW" = "Volkswagen"). For T4 the hinted brand's profile is the model's context and the draft's brand. A profile the hint chose **under 0.8** (`hint_matched: true`, score < 0.8) still sends the sheet's unknown columns with data to T4 (`reason: weak_match`), because an unchecked signature cannot be trusted to know every column; without this they went straight to extras / unused. Registry = one YAML per format in `vehicle_service_history/formats/` (shipped with the package), loaded and checked once (`load_profiles`); built from the data dictionary with `scripts/build_format_profile.py --all`: 20 profiles, each with every parameter of its brand sheet (section, type, rules, description, extraction note, raw names, canonical + tier, `columns.py` field). Signature trimmed against a real export only for `audi_dms_v1` (`signature_checked`); the others use every raw name | `formats[{sheet, profile, brand, score, candidates[≤3] (chosen first), hint, hint_source (input / vin), hint_matched, hinted}]` | known (**T5**) or unknown: read with the general column list + a `TABLE_READ` note naming the closest format (and "no format profile for X yet" when the hinted brand has none); unknown columns with data go to **T4**. Notes when the hint and the export disagree ("the brand given says Maruti, but the export matches Audi's format") and when the hint let a match under 0.8 through | `format_profiles`, `format_scores`, `format_runner_up`, `format_brand_hint`, `format_hint_source`, `format_hint_matched` (Audi.xlsx: hint Audi from the VIN, matched, 1.0) |
| T4 ✅ ⚠ to reconsider | Model column mapping *(unknown format, or a hinted match under 0.8)* | `read_sheets` lists each sheet whose format no profile matched, **or whose profile the brand hint chose under 0.8** (`reason: weak_match`; else `unknown_format`; the model's text then says which format the sheet was read as), and that has unknown columns **with data** (`TableReading.unmapped`: header, known columns, ≤ 40 unknown columns with ≤ 3 distinct sample values). `read_table` writes the model's text (`mapping.request_text`: known columns, columns to map with samples, the closest profile's mapped fields, the **allowed targets** = the 56 `columns.py` roles `role.field` with example spellings, or `none`) and returns `column_maps`. Workflow step **`columns`** (llm, `for_each` over `tables.result.*.column_maps`, skipped when there are none) answers `{columns: [{header, target}]}` (target is an enum; a test keeps it equal to `columns.TARGETS`). Tool **`vehicle.apply_column_maps`** (step `maps`, `when: always`): `mapping.check_answer` keeps a mapping only when the header was asked about, is answered once, the target is allowed, and no known column or earlier answer uses it (`ignore.contact` may repeat); `mapping.draft_profile` builds a `FormatProfile` with `approval: pending`, id `t4_<hash of the normalised header>`, signature = the whole header, `fields` = known + mapped + unmapped columns with canonical / tier from `canonical.yaml`; stored per tenant in MongoDB (`format_profiles`, `store/format_profiles.py`); the file is read again with the draft (T3 matches it at 1.0, T5 fills the mapped columns) + notes "a model mapped …; draft format … is waiting for review" and "read with format …, drafted by a model and not yet reviewed". Later uploads of the same export use the stored draft (approved or pending; rejected ones are left out) without a model call. Admins review at `/v1/format-profiles` (list, get, approve with optional brand, reject with reason) | `column_maps[]`; `maps.result = {tables, drafts[]}` | mapping kept / rejected by code | `read_table`: `column_map_requests`, `column_map_reasons` (sheet → `unknown_format` / `weak_match`), `draft_formats`; `apply_column_maps`: `columns_mapped`, `columns_unmapped`, `mappings_rejected` (reasons), `draft_formats`, `drafts_saved`, `column_map_sheets`, `column_maps_unanswered`; the `columns` step's model usage |
| T5 ✅ | Map columns (profile-first) | Role (vehicle, visit, line, tax, hint, ignore) and field per column: **first the matched (or T4 draft) profile's column map**, then `columns.py` for headers the profile does not name; first column wins when two claim one field. Column map = `FormatProfile.column_map`: each raw name's own target from `fields[].targets` (`raw name → role.field`, null = not read); a field without `targets` (only hand-written profiles) gives its `maps_to` to every raw name. Why per raw name: one field may group headers that hold different things (Audi "Service Dealer Name" + "Service Dealer" = the code), so the field's `maps_to` would read the code as a second name. The build script sets each raw name's own `columns.py` target, **not** the field's `maps_to` (that would read Audi "Mileage Out" as the odometer, Kia "Labour Status Flag" as the labour total); `TARGET_OVERRIDES` in `scripts/build_format_profile.py` is where a brand that means something else by a header gets its own target (empty until a real export shows one). So packaged profiles read exactly as `columns.py` today; drafts and overrides are where profile-first changes the reading. Audi: unchanged (21 visits, 248 lines, 32 mapped columns, "Service Dealer" → dealer_code) | column roles | — | mapped, unused, ignored (contact) columns, duplicates |
| T6 ✅ | Clean cells and rows | `clean()`: trim, collapse spaces (also non-breaking), drop Excel artefacts (`_x000D_`, zero-width characters, byte-order marks); placeholders → empty (`-`, `--`, em/en dash, `NA`, `N.A.`, `n/a`, `Nil.`, `null`, `none`, `<blank>`, `.`; trailing dots ignored), Excel errors → empty (`#N/A`, `#VALUE!`, `#REF!`, `#DIV/0!`, `#NAME?`, …); words that only start like one stay ("NA Motors"). `number()` for amounts: currency marks dropped (`Rs.`, `INR`, `₹`, trailing `/-`; the dot of "Rs." is no longer read as a decimal point, which made "Rs. 500" 0.5), thousands separators incl. Indian grouping (`1,08,050.00`), units (`5,000 km`, `12.5%`), `(500)` → −500; not one number → None (`1e3`, `1.2.3`). Audi.xlsx extraction byte-identical before / after. Rows: copies of the header dropped (T2 `repeated`); a row with no value in any known column (contact columns do not count) dropped | clean rows; `headers[].kept`, `headers[].dropped` | — | `rows_kept`, `rows_dropped` per sheet (Audi.xlsx: 21 / 0) |
| T7 ✅ | Group rows into visits | `_group`: visit key RO no. → invoice no. → date + odometer → row number (`RO-101`, `ro 101`, `RO101` are one key). A row with no RO, invoice or service date but with line data **continues the visit above it** (exports that print visit cells on the first row only, like merged cells), when the sheet has an RO or invoice column. A row with only the invoice number **joins the RO** another row pairs with that invoice. Layout: any visit with several rows, or a line column (line type, description, line amount) → one row per line, else one row per visit | visit groups, layout; `visit_reads[].layout / keys / continued` | layout chosen | `layouts`, `visit_keys` (visits per key: ro / invoice / date_km / row), `rows_continued` per sheet; `visits` |
| T8 ✅ | Build lines | One row per visit: split comma lists (lower-case fragment joins previous item); attach codes only when lists are aligned. One row per line: labour line, part line or both from each row; a row that makes no labour line keeps its amount on its part line (line type "Sublet" with a part number). **Per-line visit amounts:** in a line-per-row sheet, a visit amount column whose value differs between the rows of any visit (e.g. "Amount" = each line's amount) is read per line and summed per visit, for every visit of the sheet; the invoice amount also becomes each line's amount. A total repeated on every row stays the visit total | lines per visit; `visit_reads[].lines / codes_unattached / summed` | codes attached or not | `lines_by_type` (labour / part / other), `visits_codes_unattached`, `amounts_summed_from_lines` |
| T9 ✅ | Amounts and tax | Sum tax columns (GST total, else CGST+SGST+IGST+UTGST, plus VAT and service tax). Line-per-row sheets: when tax differs between the rows of any visit, each row's tax is that line's and they are summed per visit; else the visit's tax is taken once. When total ≈ parts + labour, **or parts + labour − discount**, and tax > 0, total = total + tax | amounts per visit; `visit_reads[].tax_added / tax_from_lines` | tax added or not | `visits_tax_added`, `visits_tax_from_lines` |
| T10 ✅ ⚠ to reconsider | Apply value maps | `FormatProfile.value_maps` (`formats.ValueMap`): `{field, target, headers?, values: {workshop word: contract value or null}}`; targets `visit.service_type` / `visit.settlement_type` (`formats.VALUE_TARGETS`, values checked against the classify enums). Words compared as headers are (case and punctuation ignored). **Seeded by hand for 13 profiles / 16 fields** from each "Dropdown / List" field's `rules` (a test keeps each map equal to its field's words), following the classify prompt (Maintenance / Periodic / Paid Service → Regular Service; Running / General / Routine / Mechanical Repair → Major Repair; Body & Paint / Bodyshop / Accidental → Accident Repair; PDI / Campaign / Recall → Other; Free Service → Free Service; billing: Warranty / OEM / Extended Warranty → Warranty, Insurance → Insurance Claim, Internal / FOC → Free); words that say nothing certain map to **null** (Audi "Others", "Warranty" as a visit type, Goodwill, Dealer) and stay with the classifier. Line-level and free-text fields are not mapped. `table._apply_value_maps`: per visit, the first value its rows give in a mapped column; the first map that fills a field wins. A **new word** stays a hint + `TABLE_READ` note ("... is not in the audi_dms_v1 value map; the classifier decides"). **Assemble: the mapped value wins over the classifier** (like `service_package`); the classify text says "known: service type X". The build script keeps `value_maps` on rebuild. A T4 draft copies its closest profile's maps for the headers it has (`headers`) | `visit.service_type` / `settlement_type`; `visit_reads[].values_mapped`, `values_left`, `values_unmapped` | mapped → contract value; null / new word → classifier | `values_mapped` (sheet → field → visits), `values_left`, `values_unmapped` (sheet → header → word → visits) (Audi.xlsx: 20 / 21 visits, 1 "Others" left) |
| T11 ✅ ⚠ to reconsider | Vehicle block | Most frequent value per field. **Make:** (1) a make column; (2) the chosen profile's brand when trusted: `hint_matched` is not false and `FormatProfile.make` is set (not "Unknown", not a brand of several makes: "Nissan & Datsun", "Jaguar Land Rover"); when the VIN's make agrees with it, the VIN's own name is used (`vin_and_profile`, e.g. "Land Rover"); (3) the VIN's manufacturer code (`WMI_MAKES`). A VIN naming another make than the one read → note + `make_conflict`. Across sheets the brand with most visits wins. **Fuel type:** a fuel column, else the variant then model name (`table.fuel_of`, `FUEL_WORDS`: PHEV, HYBRID, CNG, BEV, DIESEL (TDI, CRDi, dCi, 320d, …), PETROL (TSI, TFSI, i-VTEC, 320i, …), checked in that order; canonical values) | `vehicle`; `vehicle_read{make_source, profile_brand, make_conflict, fuel_source}` | — | `vehicle_make_source` (column / profile / vin_and_profile / vin), `vehicle_make_conflict`, `vehicle_fuel_source` (column / model_name) (Audi.xlsx: Audi from vin_and_profile, DIESEL from "35 TDI") |

**Output of T:** records in the standard shape (vehicle, visits, lines, extras) + read notes → **E1**.

### Remaining work after T3 (what depends on the registry, in order)

| # | Work | Needs | Why this order |
|---|---|---|---|
| 1 ✅ | `canonical.yaml` (`canonical.py` `load_canonical()`): the master sheet's 42 canonical fields (raw variations, type, rules, tier, report section) + sheet 1's 7 categories and the presence rate of its 18 universal fields (sections 1–2 only; its section 3 is not in the brand sheets). Tiers counted from the rows: 21 / 16 / 5 (the sheet's summary line says 18 / 15 / 9). A test keeps every profile's `canonical` / `tier` in the dictionary | the data dictionary | the allowed list for T4, tiers for E2, rules for E3 / E8 |
| 2 ✅ | **T4** model column mapping → draft profile (to reconsider, see below) | 1 | unknown spreadsheets |
| 3 ✅ | **T5** profile-first column map (`fields[].targets` per raw name) | 2 | ships with T4 |
| 4 ✅ | **T10 + T11** (one change): profile gets `value_maps` (workshop word → template value, e.g. Audi RO Type "PDI" → service type Other; seeded from "Dropdown / List" fields' `rules`) and the vehicle's make falls back to the chosen profile's `brand` before the VIN prefix; **C2** then uses the value maps | profiles (T3) | both read the chosen profile in `read_sheets`; service / settlement type by code |
| 5 | **E** central evaluator (E2 tiers, E4 value maps, E8 profile rules) | 1, 4 | one rule set for every path |
| 6 | Trim the 19 unchecked signatures | a real export per brand | until then those brands only match an export carrying ~all their columns |
| 7 | **D4 / D5a** document layouts | real documents | invoice designs vary; only frequent layouts |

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
| C2 ✅ ⚠ to reconsider | Visit rules | `rules.visit_rules(visit)` → `{field: (value, rule, strong)}`, only for fields the export left empty (a T10 value-map value stays). Service type: a package naming a free service → Free Service (`free_package`); a numbered or km service ("3rd Service", "30,000 km", "PMS-10K") → Regular Service (`numbered_package`). Settlement: warranty parts / labour amount > 0 → Warranty (`warranty_amount`); Free Service → Free (`free_service`); else, with no billing word, a known service type other than Accident Repair and an amount billed → Customer Paid (`billed`). **Precedence in assemble:** value map (T10) > strong rule > classifier > weak rule (`billed` only fills what the classifier left empty, since an insurer may still be billed). Strong decisions are shown to the classifier as "known: …" | visit labels | — | `visit_rules` (rule → visits) (Audi.xlsx: `billed` 20) |
| C3 ✅ ⚠ to reconsider | Key work | `rules.key_work_by_rule(lines)`: one phrase per rule-labelled component with its strongest action (replaced > repaired > painted > inspected: "Engine Oil replaced"), the highest line amounts first, washing and "Other" last, "no component" lines left out, up to 3. Used when the classifier gives no key work (the visit was not sent, or its batch failed) | `key_work` | classifier's key work first | `key_work_by_rule` (visits) (Audi.xlsx: 20) |
| C4 ✅ ⚠ to reconsider | Find leftovers | `rules.leftovers(visit)`: service type or settlement type that neither T10 nor C2 gave, and lines no C1 rule labels; empty = decided by code. `batches.plan` sends only visits with leftovers (labelled lines still go along as context). No leftovers anywhere → no batches: the `classify` for_each runs over `[]` and makes no call. A skipped visit gets no `service_package` read from its text (only the export's own column) | `plan_classification.code` (`CodeDecisions`) | none → skip **C5–C7**; some → **C5** | `visits_total`, `visits_decided_by_code`, `leftover_visits`, `leftover_lines`, `leftover_reasons`, `lines_labelled_by_rule`, `classify_skipped` (Audi.xlsx: 4 / 21 decided, 17 sent, 85 unlabelled lines, 6 batches instead of 7) |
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
| T10 | service type by value map on 20 / 21 visits ("Others" left to classify) |
| T11 | make Audi (VIN and format agree), fuel DIESEL (from "35 TDI") |
| E2–E7 | all Tier 1 fields present → pass, no repair |
| C1 | 163 / 248 lines labelled by rule |
| C2–C3 | settlement Customer Paid by rule on 20 visits; key work from labelled lines on 20 |
| C4–C6 | 4 visits decided by code; 17 visits (85 unlabelled lines) → 6 batches → 6 model calls |
| A5 | 21 visits, 248 lines, review: info and warnings only |
