# Vehicle service history: PDF tables read by code (plan for step D5a)

Status: **built 2026-11-30** (phases 0–4, unit tests; live run pending, see §6). Implements step **D5a** of the [steps doc](vehicle-service-history-steps.md)
("Docling tables read by their headers like spreadsheet columns").

## 1. Why

Batch run 2 (2026-11-29, gpt-oss-20b, [findings §5](vehicle-service-history-test-findings.md)):

| Path | Files | Result |
|---|---|---|
| Spreadsheet (T): code reads the cells | Audi, Volkswagen, Kia_rep | correct (Audi 251/252 fields) |
| PDF (D): Markdown text → model | Volvo, Renault, Nissan, Mahindra, MG | wrong years, wrong km, broken RO numbers, header values used as visit data |

Most real PDFs are **DMS history reports**: a spreadsheet printed as a PDF. Two weak links cause the errors:

1. Docling's **Markdown** breaks long cells over several lines (Nissan "Job Dt" `14/06/20` + `25 09:20`,
   RO `RODL8` / `B26000` / `627`), so the model reads 2020 instead of 2025.
2. The **model guesses** what it cannot read (Customer ID as RO, another visit's km).

We already ask docling-serve for JSON with `table_mode: accurate` (`documents/docling.py:55`). The JSON holds
every table cell with its row and column, but `parse_response` only counts the tables
(`docling.py:127`) and drops them.

## 2. Target

```
doc.parse ─► Markdown (as today)
          └► tables file (NEW): [{name, page, rows: [[cell, …], …]}]
                    │
split ──► D5a: read_sheets(tables)  ── visits with lines? ──yes──► extraction by code (no visits model call)
                    │                                    └─ only visit fields ─► P4: values by code, lines by model
                    └─ no header found ─► D5b: pieces → model (as today)
```

The PDF table goes through the same T2–T11 code as an Excel sheet: header row, format profile, column map,
visits, lines, amounts, value maps, vehicle.

## 3. Phases

### Phase 0: spike, no product code (decision gate)

Prove that Docling's JSON keeps the cells whole before building anything.

- Script `scripts/docling_tables.py <pdf>`: call docling-serve with today's options, convert every
  `json_content.tables[]` to rows (`data.grid` → cell `text`; page from `prov[0].page_no`; **confirm these
  field names on the real JSON**), print each table's first rows, then run `find_header` + `read_sheets`.
- Run on the 8 text PDFs: Nissan, Renault, Volvo, MG, Mahindra, BYD, TATA, ISUZU.
- Record per PDF: tables found, header row found (yes/no, known columns), visits and lines by code against
  the expected visit count, and whether cells come whole (Nissan Job Dt, Renault Job No).

**Gate:** go on only if at least Nissan and Renault give whole cells and the right visit count. If cells
are still split, fall back to the "cell repair" rules of phase 3 on the Markdown, or to pdfplumber word
coordinates (a new dependency: decide then).

#### Phase 0 results (2026-11-30, local docling-serve 1.39.0, `scripts/docling_tables.py`)

The JSON has `data.grid` and `data.table_cells` (row/column offsets, `bbox`, `column_header`) and `prov[].page_no`,
as assumed. Every cell comes as **one string with its wrapped lines joined by spaces**; no line breaks and no
word positions inside a cell.

| PDF | Layout in the JSON | Code read (as is) | Verdict |
|---|---|---|---|
| **MG** | Summary table + one line-per-row detail table per page (`RO Num, Created On, Mileage, Description, P/L, Qty, P/L Amount`) | all 13 ROs with date and km; lines per visit (model gave 83 lines with 2 visits wrong). Gaps: a page whose table has 17 columns instead of 18 is not joined, continuation rows with an empty RO become empty visits, summary + detail are not merged | ✅ **fits D5a** |
| **TATA** | One small table per visit (`SH #, Service Date, Kms, Service Type`) | 3/3 with date, km, type; `SH #` not mapped to RO | ✅ (P4 already does it) |
| **Renault** | One row per visit; all of a visit's lines **stacked in one cell** (`L L L P P P P`, Qty `1 1 1 1 1 1 1`); pages 2–6 have 16–19 columns and no header | 2/14 (page 1 only). Cells hold the whole value: Job Dt `14/05/20 25 11:10:52` next to Invoice Dt `14/05/2025`, RO `ROMTJA 2600021 6` | ⚠️ identity fields yes, lines no |
| **Nissan** | As Renault; on one row Dealer and Kms share a cell (`DL8B 8861`) and later cells shift by one | 1/2 | ⚠️ as Renault, plus column shift |
| **Volvo** | One table per page mixing the visit row with sub-rows (Billing Remarks, Malfunction, Labour Desc / Part Number) | 109 "visits" (sub-rows read as visits); visit rows themselves have RO, invoice, date, km, amount; some cells merged (`04/03/2020 KIFS Moto`) | ⚠️ needs a layout rule (a row whose `Sl. No.` is a number starts a visit) |
| **BYD** | 41 small label/value tables | 30 garbage "visits" | ❌ (P4 summary already works) |
| **ISUZU, Mahindra** | label/value blocks, no visit table | 0 | ❌ stays on the model |

**Gate: pass, narrowed.** Code reading is worth it for (a) **line-per-row reports** (MG: visits and lines) and
(b) **identity fields** (RO, invoice, date, km, totals) from any visit row (Renault, Nissan, Volvo, TATA),
including the split-year dates. Lines stacked in one cell (Renault, Nissan) stay with the model until word
positions are added (poppler `pdftotext -bbox-layout` is installed; Docling's cell `bbox` says which words
belong to which cell). Revised phase 2 below.

**Revised phase 2 scope:**
1. Join a document's tables by **header names**, not width: a table whose header matches the first one's
   (after normalising) or has no header and ±2 columns continues it; columns aligned by header name.
2. A row with an empty visit key continues the previous visit (MG page breaks).
3. Summary and detail tables of one document merge by RO (MG).
4. Layout rule `visit_row` in the profile's `document:` section: which column starts a visit (Volvo
   `Sl. No.` is a number); other rows are skipped.
5. Per document: visits with lines → `table`; visit rows without lines → their identity fields replace P4's
   Markdown regex reading (P4 becomes "from the JSON cells"), lines from the model.
6. Phase 3 rules (identifier spaces, split-year date, time after a date) are now required, not optional.

### Phase 1: `doc.parse` keeps the tables (platform tool, backward compatible)

| File | Change |
|---|---|
| `documents/docling.py` | `tables_as_rows(json_content) -> list[{"name", "page", "rows"}]`; `Conversion.table_rows` |
| `tools/native/builtin/documents.py` | `ParseResult.tables_file_id: str \| None` (JSON saved like the Markdown, same TTL); only when there are tables |

- **Continuation tables:** a table cut by a page break comes back as two tables. Keep them apart here; T2
  already drops a repeated header, and phase 2 joins tables with the same header.
- Other workflows read `markdown_file_id` only, so a new optional field changes nothing for them.
- Monitor (`ctx.report`): `tables`, `table_rows`, `tables_saved`.

### Phase 2: D5a in the `split` step

`vehicle.split_visits` already runs once per parsed document and detects its format profile, so it is the
cheapest place.

| File | Change |
|---|---|
| `vehicle_service_history/tool.py` | `split_visits`: load `tables_file_id`, join tables with the same header (by page order), call `read_sheets(tables, profiles, brand)` |
| `vehicle_service_history/split.py` / `pieces.py` | new document status `table`: extraction saved to the file store, **no pieces** for it, so no `vehicle` / `visits` model call |
| `vehicle_service_history/assemble.py` | read a `table` document's extraction like a T-path table; `field_origins` = `pdf_table`; profile passed on for E2 |

Decision per document:

| Code result | Path |
|---|---|
| visits **with** lines, and visit count ≥ the split's expected count (when it has one) | `table`: code only |
| visits **without** lines (summary table only: BYD, MG) | today's P4: identity values by code, lines by the model |
| no header found, or fewer visits than expected | D5b: pieces → model (today), plus a `TABLE_READ` note why |

- Vehicle block: from the table when it has VIN / registration columns, else the existing `vehicle` model
  call on the header piece (it stays for every document).
- Monitor: `doc_tables`, `doc_table_header_rows`, `doc_path` (table / summary / model),
  `doc_visits_by_code`, `doc_visits_by_model`.

### Phase 3: cell clean-up for printed reports (T6, both paths)

Even whole cells carry print artefacts. Small rules in `table.clean` / `normalise.py`:

- **Identifier fields** (RO, invoice, VIN, registration): drop inner spaces (`RODL8 B26000 627` →
  `RODL8B26000627`).
- **Dates with a split year**: `14/06/20 25 09:20:04` → `14/06/2025`; a time after the date is dropped.
- **Header labels** in the column map: the profile's `raw_names` get the printed variants found in phase 0
  (`Job Dt`, `Kms`, `Job#`), added in `TARGET_OVERRIDES` / the profile build, not by hand in the YAML.

### Phase 4: guards on the model path (independent, can go first)

For documents that still go to the model:

- E9: reject a repair answer of `0` for an amount that was empty, and a value equal to the same field of
  another visit in the document (Volvo, Renault zeros; Nissan km copied).
- A visit's RO must not be the split label (`Visit N`) or a value from the document header (Customer ID):
  `pieces.regroup` and E3.

### Phase 5: tests and live re-run

- Unit: `tables_as_rows` on a saved Docling JSON fixture (synthetic values, no customer data); `split_visits`
  choosing `table` / summary / model; identifier and split-year date clean-up.
- Live: the user re-runs the 8 PDFs (plus Ford, ISUZU with the right files, Skoda with `Idempotency-Key`).
  Compare with findings §5.

**Done when:**
- Nissan and Renault: right years, km and joined RO numbers, every visit.
- Volvo: 24/24 visits.
- No PDF gets slower.
- No spreadsheet result changes.
- Findings doc gets a §6 with the new table.

## 4. Order and size

| Phase | Size | Depends on |
|---|---|---|
| 0 spike | small | docling-serve running |
| 1 tables file | small | 0 passes |
| 2 D5a in split | medium | 1 |
| 3 cell clean-up | small | 0 (shows which artefacts remain) |
| 4 model guards | small | none |
| 5 tests, re-run | small + user's live run | 1–4 |

## 5. Risks and open points

- **Docling table quality varies per layout.** Phase 0 decides. Scanned PDFs (Toyota) have no text layer:
  OCR tables are weaker and stay on the model path.
- **Mixed documents** (Mahindra, Volvo: one block per visit with `Label : value` lines, not one table) gain
  little from D5a. They need label patterns (the other half of D5a) and stay on the model for now.
- **Speed:** `table_mode: accurate` is already on, so no extra Docling time; the code path removes model
  calls, so runs get faster.
- **Customer data:** Docling JSON fixtures for tests must use made-up values; `vsh-results/` and spike
  output stay out of git.

## 6. As built (2026-11-30)

| Phase | Where | What |
|---|---|---|
| 1 | `documents/docling.py` `tables_as_rows`, `Conversion.table_rows`; `doc.parse` `tables_file_id` | tables as rows of cell texts + each column's `[left, right]`; monitor `tables`, `table_rows` |
| 2 | `pdf_tables.py` (`sheets`, `tidy`, `merge`, `read`); `tool.split_documents`; `pieces.regroup` / `overlay`; `tool._table_reads` | as §3 phase 2 revised. The serial-number rule was replaced: a visit row needs its RO / invoice number **and** a date or km that reads (Docling sometimes merges the serial into the RO cell). An RO / invoice cell of more than 3 words or under 3 digits is not an identifier |
| 3 | `normalise.py`: kind `identifier` for RO / invoice (`identifier()`), `parse_date` wrapped year and trailing text | also on the spreadsheet and model paths |
| 4 | `repair.recheck(extractions=…)`: `zero for an empty value`, `same as another visit`; `pieces._drop_false_ros` | "Visit N" and header values (Customer ID) are no RO |
| – | `table._row_line` | a quantity alone on a labour row no longer makes an empty part line (MG: 140 → 94 lines; spreadsheets too) |

Offline on the 8 saved Docling responses (`split_documents`, no model):

| PDF | read_by | Visits by code | Visit model calls |
|---|---|---|---|
| MG | **table** | 13/13, 94 lines | 16 → **0** |
| Renault | cells | 14/14 (RO joined, years 2021–2025 right) | 14 |
| Nissan | cells | 2/2 (km column shifted on one row: left to the model) | 2 |
| TATA | cells | 3/3 (date, km) | 3 |
| Volvo | cells | 20 of 24 with invoice, date, km | 33 |
| BYD, ISUZU, Mahindra | model | – | unchanged |

Not done / to reconsider:
- **Live run** of the 8 PDFs (the user runs curl). `make up` rebuilds the image; `agent-hub migrate` syncs
  the changed tool specs (`doc.parse`, `vehicle.split_visits`).
- Lines stacked in one cell (Renault, Nissan) still come from the model: needs word positions
  (`pdftotext -bbox-layout`) inside each cell's `bbox`.
- E7 still offers a table-read document's empty fields to the model repair (it reads the page text).
- Label/value layouts (BYD detail, ISUZU, Mahindra) and scanned PDFs stay on the model.

### 6.1 Since 2026-11-30 (uncommitted, 2026-12-05)

Live-run findings:
- **Ford.xlsx**: a second table on one sheet is cut off as its own table.
- **BMW KEY FILE.pdf**: 17 scanned pages. Windows 2-4 failed with `STRUCTURED_OUTPUT_INVALID` (`max_tokens`),
  so only 2 visits came back, both without an RO. Vision never ran, because no page was `low_quality`.
- **curl**: `-F 'md_page_break_placeholder=<!-- ...'` makes curl read a file (exit 26). Send it with
  `--form-string`.

Built since:

| What | Where | Notes |
|---|---|---|
| Per-alias `base_url` | `llm/aliases.py` (`AliasConfig.base_url`), `llm/client.py` (cache key includes the URL) | Text stays on gpt-oss (vLLM). `vision` goes to a small model in LM Studio on the Mac: `config/model_aliases.gptoss-mac-vision.yaml` (`qwen/qwen3-vl-4b` at `host.docker.internal:1234`) |
| Page form + sections | `documents/layout.py`; `docling.page_stats` (picture cover, "Page N", screen marks); `doc.parse` (`pages[].form/text_layer/picture_area/label`, `sections[]`, pdfium text layer) | Forms: screenshot, image, scan, digital, empty. A section breaks when the form changes, or when "Page N" numbering starts, stops or restarts. Honda (80 pages): 1-13 screenshot, 14-71 digital report, 72-80 digital sheet |
| `repeats` split mode | `split._repeat_starts` | Used when there is no profile or the profile's layout finds no start. It finds the repeated visit-start line from the text alone: a counter first, then an ID that differs every time. Order: summary → patterns → repeats → windows. Honda 14-71: 53/53 visits with no profile |
| Split per section | `split.split_sections`; `tool.split_documents`; `SplitDocument.sections`; monitor `section_modes` | Each section gets its own format and mode. Visits are numbered across the file. The header comes from the section with the most visits; other sections' headers go in as windows. `vehicle_text` reads the first visit, not the first window |
| One vehicle per file | `split.vehicle_ids`; `split_documents` raises `MULTIPLE_VEHICLES` | A file fails if it has two or more distinct VINs (VIN-shaped; OCR variants up to 2 characters apart are joined) or two or more labelled registrations with a state code. Offline: honda / hyundai / JLR / Mahindra-4 fail, the other 14 text PDFs pass |

Not done:
- The changes above have not been run live with Docling (the offline check used the pdfium text).
- Not checked:
  - the multi-vehicle check on scanned PDFs (OCR) and on spreadsheets;
  - maruti 3 formats, which passes the check but may hold several vehicles.
- `repeats` misses a counter that restarts at 1 in the middle of a section (Mahindra 4 formats). A profile still
  wins where one exists.
- Next (plan order):
  - E11 coverage: expected visits vs found; the Honda report prints "Total Visits".
  - Section category and worth gate.
  - Screenshot / damage-image reader on the vision alias, and E10 grounding.
  - Saving a found pattern as a draft profile (Mongo, like the sheet drafts).

