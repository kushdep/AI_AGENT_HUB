# Vehicle service history: accuracy and speed plan (2026-12-07)

Based on the batch run in `vsh-results/` (35 files) scored against the answer keys
(`~/Documents/vsh-answer-keys/dataset.json`, 51 cases) with `agent-hub eval-extraction` (`report.json`).
The first scoring (revision 2) is kept as `report.rev2.json`; Phase 0 corrected the key (revision 3) and the
scorer, and the baseline below is the same responses re-scored. The answer keys stay outside the repo (customer data).

## 1. Baseline

| Measure | Value |
|---|---|
| Field accuracy | 0.2867 (revision 2: 0.2801; lines are ~78% of the 11.4k scored fields) |
| Visit recall / precision | 0.5534 / 0.9589 (revision 2: 0.5336 / 0.9247) |
| Cases with no response | 16 (multi-vehicle PDFs stop at `MULTIPLE_VEHICLES`; not in the accuracy) |
| Runs marked failed | 10, all at `store` with `NO_VEHICLE_ID` (the history itself is kept) |
| Time per file | median 63 s, mean 91 s, max 300 s (two Docling timeouts) |
| Time by step, all runs | visits 1,272 s, parse 1,235 s, classify 454 s, vehicle 295 s, repair 142 s |

Most misses are values that never arrived (`null`), not wrong values. Visits found are mostly right.

### Model setup in this run

- Text: gpt-oss-20b on vLLM (one L4), `reasoning_effort: low`. Reasoning tokens count against `max_tokens`.
- vLLM `MAX_NUM_SEQS` defaults to 4 (`deploy/vllm-gptoss`), and the workflow's `max_parallel` is 4.
- Vision: qwen3-vl-4b in LM Studio on the Mac (parallel 4).
- Measured throughput: 133k output tokens in the `visits` step in 1,272 s, about 105 tokens/s in total (about
  26 tokens/s per call). The piece sizes and `max_tokens` values in the workflow were tuned for LM Studio at
  about 5 tokens/s per call; those comments no longer describe the server.

## 2. Root causes, with evidence

| # | Cause | Where | Files hit | Evidence |
|---|---|---|---|---|
| R1 | `max_tokens: 1500` cuts answers: 14 calls failed (12 visits, 2 vehicle) with "reached max_tokens before the JSON was complete" | workflow `visits`, `vehicle` | Hyundai.docx (the whole 43-visit doc in one call), Mercedes (8 of 16 visits), BMW ×2, Volvo, Kia, maruti 2, Benz and Renault vehicle | the visits step's p90 output is 1,187 tokens and its max is 1,467 |
| R2 | Pieces are too small for vLLM: 14 rows and 8,000 characters per piece | `split.py` `MAX_PIECE_ROWS`, `MAX_PIECE_CHARS` | Maruti 36 pieces for 17 visits, Kia 29 for 12, Mercedes 29 for 16 | each extra piece is one more call and one more continuation join |
| R3 | A visit start in the middle of a key-value table leaves the rows above it in the previous piece | `split._back_up` | Kia (11/12 dates belong to the next visit), Mercedes (km shifted by one visit) | the label rows sit above the RO row in the same table, and `_back_up` does not move up over rows that hold data |
| R4 | DOCX made of images: parse returns only `<!-- image -->` with `low_quality: 0`, so vision never runs | `doc.parse` and the docx path | Honda.docx, Jaguar and landrover.docx: 0 visits | parse `chars` 78 and 446 |
| R5 | Docling: the whole file goes in one request with a 300 s limit, and a failure retries the whole file once more (`page_breaks` True, then False) | `documents._convert` | TOYOTA (83 pp.) and MG copy (50 pp.): `TOOL_TIMEOUT`, 0 visits | 3–11-page text PDFs take 70–90 s (`table_mode: accurate`, OCR on) |
| R6 | Unpaired codes are dropped when code and description lists are sorted separately | `table.pair` | Audi ×2, VW ×2, Skoda ×2: about 1,500 fields (code and part number lines) | the answer keys list these lines by code |
| R7 | Stacked-block spreadsheets and some headers are not read by code | `table.py` header finder | KIA 1, Maruti (stacked blocks) go to Docling and the LLM, 135–190 s each; maruti 2 "JC Number / JC Date / Bill Date" headers are not recognised, so 0 visits | `skipped_sheets` reasons |
| R8 | A clean visit table inside a DOCX or a one-page PDF goes to the LLM as one window | split `windows` mode | Hyundai.docx (43 rows), porsche.pdf (19 rows): 0 visits | one piece each |
| R9 | `repair` rewrites descriptions: 43 of its 131 fixes changed part or operation descriptions into "clean" names | workflow `repair` and assemble check | Kia ("FILTER ASSY-ENGINE OIL" became "Engine Oil Filter Assembly") | the answer key wants the printed text |
| R10 | Index numbers end up as `operation_code` ('1', '2'…) and trigger repair calls | normalise | Kia and others | `VALUE_LENGTH` review items |
| R11 | VIN missing or cut short, so `NO_VEHICLE_ID` | `vehicle` step | Benz, Ford, Renault, TOYOTA, Honda, Jaguar; Jeep and TOYOTA copy truncated | 10 failed runs |
| R12 | The format profile's make beats the VIN's | assemble (`make: format_profile`) | VW, Volkswagen: make "Audi" | `field_origins.make` |
| R13 | `dealer_name` is not carried from the document header to each visit | visits and assemble | most PDFs: 129/390 correct | almost all misses are `null` |
| R14 | The PDF table code path does not map part number and description columns; Docling merges a column's cells into one | `pdf_tables.py`, Docling | MG: 0/95 lines. Merged cells: Nissan-renault (quantity "11112"), RENAULT (a whole parts column in one line, part number "P P P L P"; 40 of 104 lines found), NISSAN AND DATSUN (one line repeated 4 times; 1 of 10), Volvo (km glued to the invoice number) | — |
| R15 | Smaller issues: header row "Part Description / Quantity" read as a line (Maruti, 14 lines); 42 Maruti parts typed as labour; model/variant split ("X4 xDrive30i…" given as the model); `BEV` instead of `Electric`; Skoda "Serv Dealer Name" left unused | — | — | — |
| R16 | `repair` runs only when checks find a gap (17 of 35 runs, 44 calls, 142 s), but it asks mostly for line fields (`part_quantity`, `part_description`, `part_number`) and its answers are a coin flip | `repair.repair_requests` | Mercedes 30 s, Kia 20 s, Mahindra 19 s | of the 26 fixes the answer key could check: applied 7 right, 6 wrong; rejected 4 right, 9 wrong (the other 105 could not be matched to a labelled visit or line) |
| R17 | Vision never ran in any run: `low_quality` counts characters only, so Docling's OCR text of a scanned page passes | `doc.parse` quality check | all 5 scanned PDFs (BMW ×3, TOYOTA copy, porsche): VIN cut ("MBJUYMM1S"), registration "32283", invoice read as RO, OCR typos ("identifioation") | `low_q=0` on every PDF; page forms say `scan` |
| R18 | Ford: the line-detail table below the visit table on the same sheet is skipped ("rows 32-59 are another table (no RO column), not read") | `table.py` | Ford: 30/30 visits but 0 of 76 lines | `notes` of the tables step |
| R19 | Mercedes: the split cuts at "Visit No.", but one visit holds several work orders (each its own RO in the key). Continuation pieces with no RO join the visit's first order | split unit, assemble join | Mercedes: 8 of 16 visits; parts on the wrong RO (101 lines expected in matched visits, 25 paired) | pieces return 2–3 different ROs per split visit |
| R20 | Answer key errors | `vsh-answer-keys` | Volvo: 11–12 "lines" are totals rows (part number "5,12,408.5"); Citroen: 5 descriptions "Insurance" / "Warranty"; Benz: 2 visits with RO "WorkOrder"; maruti 3 formats: 6 descriptions that are numbers; KIA 1 and 2: model "QY1IC" is the printed model code, not a model name (decide which the key wants) | these lines are scored wrong whatever the workflow does |
| R21 | Scorer pairs a visit only by RO, invoice, or date with km. A found visit with only a date is counted as missing and extra. Cases with no response are left out of the headline accuracy | `evaluation.py` | ISUZU 2, Volvo 2 visits; 16 multi-vehicle cases | `EXTRA` visits with the right date |
| R22 | The model mixes up visit fields | `visits` prompt | ISUZU (km written as invoice number), Mahindra (next-service km "30000" as odometer, wrong dates), BMW (invoice as RO), Kia (a part number as RO in a continuation piece), Volvo (part numbers "3382831" as RO), Hyundai (the VIN as registration number) | missing / extra visit pairs |
| R23 | Docling clips text at cell edges | Docling table cells | Mahindra ("…250 ML" read as "…250", "DIA. 16" as "DIA."), Jeep ("WUERTH" as "WUERT") | part description mismatches |
| R24 | Citroen: the P/L line-type column is read as `operation_code`, and part names are copied into `operation_description` | `visits` answer, normalise | Citroen: 17 codes "P"/"L"; Renault "L"/"JOB" | — |
| R25 | `classify` runs on every visit with no reuse: spreadsheets read by code still spend 35–40 s there (Audi, VW) | workflow `classify` | 454 s in all, 110 calls | the same descriptions repeat across visits and files |
| R26 | Document format matching misses | `split.detect_document` (`DOC_MATCH_THRESHOLD` 0.4) | VOLVO scored 0.39 against its own profile, so the split fell back to repeats and found 6 of 24 visits; RENAULT was read with the Nissan/Datsun profile (0.5); Citroen 0.43, Jeep 0.38 have none | `documents[].profile/score/mode` of the split step |
| R27 | A matched profile's layout finds no visit start | profile `document.visit_start` | BMW KEY FILE ×2 (0.85–0.9) fall to windows, so a 17-page scan is 4 windows and 3 hit R1; Mercedes and Benz (0.97) fall to repeats on "Visit No." (R19) | `mode: windows` / `repeats` with a profile set |
| R28 | Tables of a scanned page are read by code (`read_by: table`) from OCR text | `pdf_tables` | TOYOTA copy: 3 of 10 visits, invoice numbers like "INC24-03158", a date as invoice | page form `scan`, `read_by: table` |
| R29 | Volvo: the model reads an RO that the output does not have (invoice F00643D20222920 has RO F0061DD202202977 in the `visits` answer, none in the output). Replaying `overlay` offline keeps it, so the loss is later (assemble or checks). The cell facts are dirty: dealer name glued to the date, amounts in `delivery_date`, km glued to the invoice | assemble / checks; `pdf_tables` facts | VOLVO: RO null on 19 visits | `visits` items vs output |
| R30 | Nissan-renault read by table code: invoice number, km and invoice total never mapped, and parts/labour totals summed from merged cells | `pdf_tables` visit columns | Nissan-renault: invoice, km, total 0 of 15; labour 149,051 against 13,178 | — |

## 3. Plan

Each step is re-checked on the files it touches (section 4) before the next one starts. Gains are estimates.

### Phase 0: fix the ruler first (done 2026-12-07)

1. **01. Answer key fixes (R20).** Correct or remove the Volvo totals rows, the Citroen "Insurance" /
   "Warranty" descriptions, the Benz "WorkOrder" ROs and the maruti 3 numeric descriptions. Bump `revision`.
2. **02. Scorer (R21).** When RO, invoice, and date with km all fail, pair on date alone if that date is
   unique within the case on both sides. Print the number of cases with no response next to the headline
   accuracy, so the 16 multi-vehicle cases are not invisible.

Then re-score the current `vsh-results` once, without running anything, and use that as the baseline.

Done: 25 key entries corrected from the source files' text (listed in the key's README, revision 3); the
scorer pairs on a unique date and reports `cases_missing`. Re-scored: accuracy 0.2801 to 0.2867, visit recall
0.5336 to 0.5534, precision 0.9247 to 0.9589 (ISUZU, Volvo, BMW ×3 and Benz gain paired visits). Still open:
which model the key wants for KIA ("QY1IC" is the printed model code), and the two Benz visits with no Order #
and no date, which have no pairing key.

### Phase A: LLM settings (config only; A1–A3 done in the repo, A4 open, A5 later)

1. **A1. `max_tokens`.** Set `visits` to 4000, `vehicle` to 3000, and `classify` and `repair` to 3000. With
   `reasoning_effort: low`, the limit must cover the reasoning as well as the JSON. Fixes R1 for Hyundai (after
   R8), Mercedes, BMW, Volvo, Benz and Renault.
2. **A2. Concurrency.** Set vLLM `MAX_NUM_SEQS=8` (check the `Maximum concurrency` line in the vLLM log; use 6
   if the KV cache is short) and workflow `max_parallel: 8`. LM Studio stays at 4: its vision calls queue
   there.
3. **A3. Bigger pieces.** Raise `MAX_PIECE_ROWS` from 14 to 30, `MAX_PIECE_CHARS` from 8,000 to 16,000, and
   the `visits` `max_input_chars` from 12,000 to 20,000. That gives fewer calls and fewer continuation joins.
   30 rows, not 40: 30 rows answer in about 2,500 tokens, which leaves room under `max_tokens` 4000 and the
   300 s per-call limit at 8 calls at once. Do it after A1, because larger pieces need the larger
   `max_tokens`.
4. **A4. Check the reasoning split.** Confirm that vLLM runs with `--reasoning-parser openai_gptoss` (or that
   content holds no reasoning). If reasoning leaks into the content, the JSON parse fails.
5. **A5. Classify less (R25).** Label lines whose normalised description was labelled before (a small cache per
   tenant, or keyword rules for the common items: engine oil, oil filter, air filter, wash). Send only the rest
   to the model.

Expected effect: the 14 truncated calls come back, the `visits` step gets roughly 40–50% faster (about 40%
fewer calls and twice the parallel slots), and there is no code change.

**Done in the repo (2026-12-07), not yet run:** A1 as above (`repair` had no limit and now has 3000); A2's
workflow side (`max_parallel: 8`) and the vLLM default in `deploy/vllm-gptoss` (`MAX_NUM_SEQS=8`); A3 with 30
rows. `pieces.VEHICLE_TEXT_CHARS` stays at 10,000 instead of following the piece size, so the vehicle call
reads no more than before. The split test now cuts 70 rows into 29 + 30 + 11; the unit suite passes.

**Left for the GPU server:** restart vLLM with `MAX_NUM_SEQS=8` and read the `Maximum concurrency` line (if it
is under 8, lower both values together); A4, whether `--reasoning-parser openai_gptoss` is in `EXTRA_ARGS`.
Then re-run Mercedes, Hyundai.docx, BMW KEY FILE, VOLVO, KIA 1 and Maruti and compare with `report.json`
(revision 3 baseline): `fields`, `visit_recall`, `steps_ms.visits` and the count of `STRUCTURED_OUTPUT_INVALID`
items.

### Phase B: inputs that never reach the model (whole files at 0)

1. **B1. DOCX images to vision (R4).** When a DOCX parse is only image placeholders (or under `min_page_chars`
   of text), send its embedded images to the `vision` step as pages. Affects Honda, Jaguar.
2. **B2. Docling in page chunks (R5).** Send 10 pages per request (`page_range`), two at a time, each with its
   own timeout. Retry only the chunk that failed, not the whole file twice. Affects TOYOTA, MG copy.
3. **B3. No OCR on pages with a text layer.** Use `do_ocr` only when the pdfium character count is low; that
   count is already computed in `documents.py`. Try `table_mode: fast` on scanned sections and compare
   accuracy. Affects every text PDF's parse time.
4. **B4. Header synonyms (R7).** Add "JC Number", "JC Date", "Bill Date", "Bill Amount", "Workshop Name" and
   "Serv Dealer Name" to the column names. maruti 2 then reads by code (17 visits, no LLM).
5. **B5. Single-table documents to the table reader (R8).** When a DOCX or PDF is mostly one table with an RO
   or date column, read it with the existing `pdf_tables` / `table.py` code. Affects Hyundai.docx, porsche.
6. **B6. Stacked-block reader (R7).** "Visit Details / Parts Details / Labour Details" blocks in KIA 1 and
   Maruti, read by code. This saves about 330 s of LLM time and fixes Kia's dates and Maruti's types at the
   root. It is the largest change in the plan.
7. **B7. Scanned pages to vision (R17).** Send pages whose form is `scan` and that hold a table to the `vision`
   step, not only pages short of characters. Measure the cost first on BMW KEY FILE (17 pages) with the 4B
   model on the Mac; if it is too slow, send only pages where a VIN fails its check digit or a field reads as
   OCR noise.
8. **B8. Second table on a sheet (R18).** Read the Ford line-detail table and join its rows to visits by the
   column it shares with the visit table (check the file for the link: RO, job number or date).
9. **B9. Clipped cells (R23).** On digital pages, compare Docling's cell text with pdfium's text for the same
   rows; if pdfium has the longer text, use it. Check against `table_mode: fast` (B3) at the same time.
10. **B10. Format matching (R26, R27).** Use the VIN's make (WMI) as the brand hint for documents, as the
    spreadsheet path already does, so VOLVO's own profile wins at 0.39 and RENAULT gets its own profile. Fix the
    BMW profile's `visit_start` for its key-file layout (check it against the vision text after B7), and
    Mercedes/Benz per C4. Then check every file's `mode` in the split trace: no profile-matched file should end
    in `windows`.
11. **B11. Table code only on digital pages (R28).** A section whose form is `scan` is never `read_by: table`
    or `cells`; it goes through vision and the model.

### Phase C: split and line correctness

1. **C1. `_back_up` over key-value rows (R3).** If the rows above the start in the same table are all two-cell
   `label | value` rows, move the cut to the table's start. Add a unit test with a Kia-shaped text (date row
   above RO row, three visits).
2. **C2. Header rows inside tables (R15).** Drop a line whose description equals a column label ("Part
   Description", "Quantity").
3. **C3. Index numbers and type letters (R10, R24).** In normalise, drop an `operation_code` that is a bare
   number of 1–2 digits or a single letter, and clear `operation_*` on part lines when it copies the part
   description. That also removes the repair requests it caused.
4. **C4. One visit per order (R19).** Set the Mercedes profile's visit start at each order ("Order #") rather
   than "Visit No.", and in the join keep every distinct RO a piece returns as its own visit. A continuation
   piece with no RO joins the last order seen before it, not the split visit's first one.
5. **C5. Find where Volvo loses ROs (R29).** Re-run VOLVO with `debug: true`, follow invoice F00643D20222920
   through `regroup`, `overlay`, `assemble` and `checks`, fix the step that drops the RO, and add a test. Clean
   the cell facts: a date cell keeps only the date, an amount never fills `delivery_date`, and the km is cut off
   the invoice (the last one `_drop_false_ros` already does).

### Phase D: spreadsheet path

1. **D1. Keep unpaired codes (R6).** When `pair()` cannot align codes and descriptions, keep the description
   lines and add the codes as code-only lines of the same type. **Decision needed:** this adds lines to the
   report. Do that, or change the answer keys to score descriptions for these files.
2. **D2. VIN make wins (R12).** A known WMI decides the make; the profile brand is used only when the VIN gives
   none.

### Phase E: vehicle, repair, dealer

1. **E1. VIN fallback (R11).** Scan the whole text for 17-character VINs (excluding I, O, Q). Reject a VIN
   shorter than 17 characters from the model and take the regex one. This also clears most `NO_VEHICLE_ID`
   failures.
2. **E2. Make the vehicle step code-first.** Take VIN, registration and make from regex and the WMI, and ask
   the model only for model, variant and fuel. Prompt rule: model is the base name ("X4", "Compass"), and
   variant is the rest. Map `BEV` to `Electric`. This saves 10–40 s per file.
3. **E3. Repair only visit fields (R9, R16).** Measure first: run the 17 files that used repair with the step
   off (`if: false` on `repair`) and compare `eval-extraction` with the current run. If the score holds,
   `repair_requests` (`repair.py`) sends only visit fields (RO, invoice number, date, km, totals) and no line
   fields. Line gaps come from upstream (R1, R2) and Phase A fixes them there. Whatever stays, a fix is kept
   only when its value appears in the page text (normalised for case and spacing), so descriptions are never
   rewritten.
4. **E4. Dealer from the header (R13).** When a visit has no dealer, use the dealer named in the document
   header or letterhead. For DMS exports, map the dealer column.
5. **E5. Code-read visit keys first (R22).** Where a profile gives `visit_fields` (RO, date, km), take them from
   the text by code and pass them to the model as known facts, which `split` already supports. Add to the
   prompt: the odometer is the km at this visit, never the next-service km; never put a part number in the RO.
   In checks, drop a registration number that equals the VIN, and an RO that equals a line's part number.

### Phase F: PDF tables (R14)

1. Map the part number and description columns in the MG `pdf_tables` profile.
2. When a Docling cell holds several codes or numbers joined together (Nissan-renault, RENAULT, NISSAN AND
   DATSUN, Volvo), re-read that page from pdfium's text, or from vision when the page is a scan, instead of
   from the merged cells.
3. **F3. Nissan/Renault visit columns (R30).** Map invoice number, km and invoice total in the table read, and
   do not sum parts or labour totals from lines when a cell held merged values.

### Phase G: multi-vehicle files (16 cases, decision needed)

honda 3 formats, hyndayi 3 formats, JLR, MAHINDRA 4 and maruti 3 hold several vehicles and stop at
`MULTIPLE_VEHICLES`. Options:

- (a) Split by vehicle inside one run and return one history per vehicle. This changes the output contract
  and the store step.
- (b) Keep the refusal and ask for one file per vehicle.

Until this is decided, these 16 cases stay "missing".

## 4. How to measure each step

```bash
uv run agent-hub eval-extraction ~/Documents/vsh-answer-keys/dataset.json vsh-results report.json
```

- Re-run only the files a step touches; keep the previous `report.json` as `report.prev.json` and compare
  `fields`, `visit_recall` and the per-case rows.
- Do not tune on the holdout cases (Audi copy, BYD, Honda.docx, MAHINDRA 4, porsche); check them only at the
  end of a phase.
- Speed: compare `duration_ms` and `steps_ms` for the same files. Note which model config each run used.

## 5. Order and expected gain

| Order | Steps | Effort | Main gain |
|---|---|---|---|
| 0 | 01, 02 | key + scorer | a true baseline |
| 1 | A1–A4 | config | 14 truncated calls back; visits step much faster |
| 2 | C1–C5, E3 | small code + tests | Kia/Mercedes shifts, Mercedes orders, Volvo ROs, junk lines, repair rewrites |
| 3 | D1 (after decision), D2, B4, B8, E1, E4, E5 | small | about 1,500 code fields, Ford lines, failed runs, make, dealer, visit keys |
| 4 | B1, B2, B3, B5, B7, B9, B10, B11 | medium | 5 files from 0 visits; scans through vision; format matching; parse time |
| 5 | A5, B6, E2, F1–F3 | medium–large | classify time; Kia/Maruti by code; vehicle step time; MG, merged-cell lines, Nissan/Renault totals |
| 6 | G | design | 16 multi-vehicle cases |

## 6. Implementation status (2026-12-07)

All steps below are in the repo, unit-tested (1170 unit tests pass; ruff and mypy clean on the changed code)
and **not committed**. None has run live yet: the numbers are offline (the xlsx harness reads each
spreadsheet by code and scores it; the replay re-runs a saved run's join and assembly with the new code, no
model calls). "Generic" works for any file of that shape; "profile" changes one format's YAML.

**Offline scores.** Spreadsheets (12 cases, xlsx harness): accuracy 0.2518 → **0.9524**, visits 124/170 →
**170/170**. MG table read: 0.111 → 0.885 (vehicle fields come from the live vehicle step, so they are not in
this number). Replays of saved runs: Mercedes 0.138 → 0.279 (before C4's new start pattern, which needs a live
parse), Volvo 0.192 → 0.247, Kia 1 now read by code (0.997).

| Step | Status | Kind | What changed |
|------|--------|------|--------------|
| D1 | done | generic | `table.pair`: codes that cannot be paired are kept as code-only lines (harness 0.25 → 0.63) |
| D2 | done | generic | `table._vehicle`: the VIN's make wins over the format's brand; note when they differ |
| B4 | done | generic | header names: JC No/Number/Date, Bill Amount, Serv Dealer Name, Labor/Labour No, Op Code; Maruti profile targets updated |
| B8 | dropped | — | Ford's lines are 19 screenshots pasted in the sheet, not a second table; the table under the visits has no RO to join on. See "Open" |
| E1 | done | generic | split finds the VIN and registration by code; `regroup` uses them when the model's VIN is missing or short |
| B10 | done (part) | generic | the VIN's make is the format hint for documents; 14 maker codes added (Volvo LVY, MG MZ7, Renault MEE, Nissan MDH, Ford MAJ, …). BMW `visit_start` waits for B7's vision text |
| E4 | done | generic | vehicle step returns `dealer_name`; visits without a dealer take it |
| E5 | done | generic | prompt: a part number is never the RO; km is this visit's. `regroup` drops an RO equal to a part number and a registration equal to the VIN |
| C1 | done | generic | `split._back_up` moves over "label \| value" rows of the start's own table (Kia: each visit had the next visit's date) |
| C2, C3 | done | generic | `regroup` drops header rows read as lines, index numbers / type letters as operation codes, and moves a part's name or a labour code out of the wrong field (R22) |
| C4 | done | profile + generic | Mercedes `visit_start` at "Visit No."; a continuation part with its own dated RO is its own visit |
| C5 | done | generic | RO/invoice cells lose an index, km or date run into them; a wrapped RO keeps its tail |
| E3 | done | generic | repair asks only visit and vehicle fields; a text fix is kept only if the page prints it |
| B1 | done | generic | `doc.parse` sends pictures inside a DOCX/XLSX to vision as pages after the text (Honda 5, Jaguar 27, Hyundai 18 pictures) |
| B2 | done | generic | PDFs over 12 pages convert in 10-page chunks, 2 at a time; a failed chunk is retried once, then only its pages are missing |
| B3 | done (part) | generic | no OCR when every page in the request has a 200+ character text layer. `table_mode: fast` not tried |
| B5 | done | generic | a table printed without a header gets one from its cells (Hyundai.docx: 0 → 41 visits by code) |
| B7 | done | config | `vision_forms: [scan]`: scanned pages go to vision too (one call per scanned page) |
| B11 | done | generic | Docling tables on a page re-read by vision are not read by code |
| B6 | done | generic | `table.read_blocks`: "Visit Details / Parts / Labour" block sheets read by code (Kia 1, Maruti, maruti 2: 1.0) |
| E2 | done (part) | config | vehicle prompt: model is the base name, variant the rest |
| F1 | done | generic | broken header words ("Descripti on") and "CODE -description" cells split into code and text |
| A1–A3 | done earlier | config | token limits, piece size, max_parallel 8 |

**Open, and why:**

- **A4 and the vLLM restart** (GPU server): `MAX_NUM_SEQS=8`, check `--reasoning-parser`.
- **A5** classify cache: needs a store shared between runs; speed only.
- **B9** clipped cells and **F2/F3** (Nissan, Renault, Nissan-renault): Docling scrambles these tables (wrapped
  numbers split, km in the dealer column). Fixing them needs pdfium word positions or vision per page.
- **Ford**: its lines are in screenshots inside the xlsx. B1 extracts them, but a spreadsheet read by code
  skips `doc.parse`, so they never reach vision. Needs a design choice: send a tabular file with pictures
  through parse as well, and merge the two readings.
- **Answer key vs data dictionary**: the key writes fuel "Electric" and "Gasoline"; the dictionary's values
  are BEV and PETROL. Change the key, or add aliases in the scorer.
- **G** multi-vehicle files and the Kia "QY1IC" model: decisions.

**Before the live run:** `agent-hub migrate` (doc.parse has a new `vision_forms` argument and its tool spec
is synced to the database), restart the hub stack, then re-run all files and `eval-extraction` against
revision 3. Vision now runs on scanned pages and office pictures, so the vision step takes longer (BMW KEY
FILE: 17 calls; Jaguar: 27).

### 6.1 Citroën audit fixes (2026-12-07)

The report VHP-20261207-002 (citroen.pdf) showed the selling dealer on every visit, insurance claims as
Customer Paid and the complaint on only 4 of 13 visits. Fixed:

| Fix | Kind | Where |
|---|---|---|
| Summary table read when it runs on to the next page without its header row | generic | `split._summary` |
| Summary fields `dealer_city` and `workshop_service_type` (several columns joined: "BP / Insurance Claim") | generic | `formats.SUMMARY_FIELDS`, `split._row_facts` |
| Visit fields `workshop_service_type` / `workshop_billing` read by the model and moved into `hints` for the visit rules and the classifier | generic | workflow `visits` schema, `pieces._workshop_hints` |
| Towed vehicle -> Major Repair; a category naming insurance or warranty settles the visit; a free service billed as warranty stays Free | generic | `rules.visit_rules` |
| `customer_complaint` required (VOC was left out) | generic | workflow `visits` schema |
| Vehicle `dealer_name` is never the selling dealer; "Date of Sale" -> `original_delivery_date` | generic | workflow `vehicle` schema |
| Citroën profile (summary: RO, dates, km, Service Dealer, City, RO Type + Sub Type), VIN prefix MZZ | profile | `formats/citroen.yaml`, `columns.py` |

Open: classify put rear body parts under Battery and the tailgate under Tyres (model answers; the run
response was not saved, so the cause is not confirmed). Report: "Bev" spelling, "12 vs 16" component counts
and overlap flags.
