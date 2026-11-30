# Vehicle service history: test findings (2026-11-28/29)

We ran the `vehicle-service-history` workflow on 9 real dealer files (1 spreadsheet, 8 PDFs) against the
local stack. This note records what went wrong, why, and the order to fix it.

Setup: Hub in Docker (`make up`), LM Studio with `qwen/qwen3.5-9b` (context 16384, 4 parallel slots) on an
Apple M4 with 16 GB, `max_parallel: 4` in the workflow. Timings come from the curl `-w` output and the LM
Studio server log (`~/.lmstudio/server-logs/`).

## 1. Results

| File | Kind | Path | Visits in file | Visits correct | Time | Outcome |
|---|---|---|---|---|---|---|
| Volkswagen.xlsx | spreadsheet | T | 20 | 20 | 409 s | ✅ visits right; parts not split; make missing |
| BYD.pdf | 5 pages | D | 13 | 1 | 230 s | ❌ model stopped after the first job card |
| ISUZU.pdf | 1 page | D | 3 | 1 | 91 s | ❌ model stopped after the first visit |
| Mahindra.pdf | 5 pages | D | 7 | 0–3 | 276 s | ❌ text cut; header values used as visit data; visits merged |
| MG.pdf | 25 pages | D | 13 | 3 | 667 s | ❌ text cut (67K chars); lines broken |
| TATA.pdf | 2 pages | D | 3 | 0 | 189 s | ❌ all visits merged through a billing code read as invoice number |
| NISSAN AND DATSUN.PDF | 3 pages | D | ? | 0 | 900 s | ❌ timeout |
| RENAULT.PDF | 6 pages | D | ? | 0 | 900 s | ❌ timeout |
| VOLVO.pdf | 22 pages | D | ~15 | 0 | 900 s | ❌ timeout |
| TOYOTA.PDF | 83 scanned pages, 58.6 MB | – | ? | – | – | ❌ `413 PAYLOAD_TOO_LARGE` (limit 25 MB) |

The spreadsheet path (`T`) works. The document path (`D`) failed on every PDF.

## 2. Problems

### A. Document path (`D`)

| # | Problem | Seen in | Effect |
|---|---|---|---|
| A1 | **The whole document goes to one `visits` LLM call** | all PDFs | Root cause of A2–A4 |
| A2 | The model fills the first visit and stops | BYD (1 of 13), ISUZU (1 of 3) | Visits silently missing; no review item says so |
| A3 | Text is cut at `max_input_chars: 30000` (`input_truncated: true`) | Mahindra, MG (67K chars), Renault (40K), Volvo (91K) | Later visits never reach the model |
| A4 | A long answer (~5,000 tokens at ~9–18 tok/s) does not finish inside the agent's 300 s per-call limit. LM Studio logs "Client disconnected", the call is retried twice, then the 900 s workflow timeout hits | Nissan, Renault, Volvo | Whole run fails after 15 minutes |
| A5 | The model copies header values into visit fields when the visit field is blank: Customer ID and "Sold By" code as RO number, warranty start date as service date, report print date as delivery date | Mahindra | Wrong data that looks valid |
| A6 | Parsed table columns run together: code and description in one cell, quantity from the wrong column, dealer and job number joined | MG, ISUZU | Lines unusable; classifier has nothing to read |
| A7 | A billing code at the end of each line (`FREESERVICE-<dealer>-<city>`, `PAID-…`) is read as the invoice number | TATA | Triggers B1 |

Format notes:
- Nissan and Renault are the same Oracle BI Publisher "Vehicle History" report. The job card description is
  repeated on every part line, so the answer is about three times longer than the input.
- MG and BYD start with a summary table of all visits (RO, date, type, km, dealer).
- Volvo is a Microsoft Reporting Services export.
- Toyota is an image-only PDF (lightpdf.com) with 5600×1587 px pages: a wide table screenshot with about 15 columns.

### B. Assemble and repair

| # | Problem | Seen in |
|---|---|---|
| B1 | **Different visits are merged** when they share an RO or invoice number, even though date and km differ (the review then shows `VALUE_CONFLICT`) | TATA (3 visits became 1), Mahindra (2 visits merged) |
| B2 | The `repair` step filled an empty RO number with the Customer ID and the check passed (`MODEL_REPAIRED`) | Mahindra |
| B3 | A visit with no date and no km is created from stray lines | TATA |

### C. Classify

| # | Problem | Seen in |
|---|---|---|
| C1 | **Repetition loop**: the model wrote `{"lines": [0], "component": "Fuel Filter", …}` 102 times until the 300 s cut. The same prompt retried finished in 42 s with 452 tokens | Volkswagen (about 300 of 409 s lost) |
| C2 | `max_tokens: 8192` for answers that need 500–700 tokens, so a loop runs until the 300 s limit | all runs |
| C3 | Wrong components: windshield as Rear Bumper paint work, EPB controller and clips as Electrical, 29 MG lines as Wheel Alignment, fumigation as Body Panel | BYD, MG, ISUZU |

### D. Service type, billing, vehicle

| # | Problem | Seen in |
|---|---|---|
| D1 | Service type mapped wrongly: "3rd Free Service" as Major Repair, "Paid Service" and "Preventive Maintenance-Paid" as Other, "Campaign" missing from the value map | Mahindra, MG, Volkswagen |
| D2 | Free services billed as Customer Paid | Mahindra |
| D3 | `fuel_type` left empty although the text says it ("GASOLINE", an EV model) | Mahindra, BYD |
| D4 | VIN decoding does not know WMI `MEX` (Volkswagen/Skoda India) or `LC0` (BYD), so `make` and `model_year` stay empty | Volkswagen, BYD |
| D5 | Invented amount (₹10,000 total with no amounts in the PDF); oil quantity in ml read as a count (3,500) | TATA |

### E. Spreadsheet path (`T`)

| # | Problem | Seen in |
|---|---|---|
| E1 | Comma-joined part numbers and descriptions in one cell stay one line (35 lines for 20 visits, 19 `VALUE_LENGTH` warnings) | Volkswagen |
| E2 | A second header and table sections in one sheet are not detected | Ford (earlier analysis) |

### F. Setup and operations

| # | Problem | Action |
|---|---|---|
| F1 | LM Studio had the model loaded with context 8192; the config expects 16384 (`MODEL_CONTEXT_EXCEEDED` on BYD) | Done: `lms load qwen/qwen3.5-9b --context-length 16384` |
| F2 | Upload limit is 25 MB (`max_upload_bytes`); Toyota is 58.6 MB | Ask the dealer for the spreadsheet, or send selected pages |
| F3 | 83 scanned pages cannot go through the local vision model inside 900 s | Async job, or a larger vision model |
| F4 | curl `--max-time 900` equals the server timeout, so the timeout error body is lost | Use `--max-time 960` |
| F5 | Invoke is synchronous: one HTTP request stays open for 4–15 minutes with no progress | Async job with status polling |
| F6 | LM Studio prompt cache disk is full (3,652 of 3,656 MiB) | Free disk space |
| F7 | The gateway token was pasted in chat | Rotate it; read it from `.env` (`GATEWAY_TOKEN`) in commands |

## 3. Fix order

| Order | Fix | Solves |
|---|---|---|
| 1 | **Split documents per visit before `visits`.** Cut the text at each format's visit marker ("Date of Job Card", "RO Num", "Repair Order Date", serial rows in the Oracle BI report), send one short call per visit (4 in parallel), and read the vehicle header once on its own | A1–A4, most of A5 |
| 2 | **Stricter visit merge.** Never merge two visits whose RO number, date or km differ; do not accept billing codes as invoice numbers | B1, B3, A7 |
| 3 | **Classify limits.** `max_tokens` about 1,500, `maxItems` on components equal to the batch's line count, drop duplicate components per line | C1, C2 |
| 4 | **No repair of identifiers.** Leave an empty RO or invoice number empty; identify the visit by date and km | B2 |
| 5 | Use a summary table, where the document has one, as a checklist: expected visit count, plus RO, date and km without the model; add a review item when visits are missing | A2 detection |
| 6 | Value maps (free service → Free Service and billing Free, Campaign), fuel words (gasoline → Petrol), VIN WMIs `MEX` and `LC0` with the brand or model name as tie-break | D1–D4 |
| 7 | Split comma-joined part cells into one line per part | E1 |

Fixes 1 and 2 give the largest gain: all visits extracted, correct data, no timeouts.

## 4. How the tests were run

Run from the repository root. The token is read from `.env`, so it never appears on screen.

```bash
T=$(grep '^GATEWAY_TOKEN=' .env | cut -d= -f2-); f="BYD.pdf"; b="BYD"; out="vsh-results/${f%.*}.json"; mkdir -p vsh-results; curl -sS -X POST http://localhost:8080/v1/workflows/vehicle-service-history/invoke -H "Authorization: Bearer $T" -H "X-Tenant-Id: acme" -H "X-User-Id: user-1" -H "X-Roles: tenant.admin" -F "documents=@/Users/anshulgupta/Documents/Projects/$f" -F "input={\"brand\":\"$b\"}" --max-time 960 -o "$out" -w '\nHTTP %{http_code} | first byte %{time_starttransfer}s | total %{time_total}s | response %{size_download}B\n' & pid=$!; s=$SECONDS; while kill -0 $pid 2>/dev/null; do printf "\r⏳ running %ds" $((SECONDS-s)); sleep 1; done; wait $pid; jq -f ~/vsh-summary.jq "$out" 2>/dev/null || cat "$out"
```

`~/vsh-summary.jq` prints run status, step times, vehicle (VIN shown as its last 6 characters, no customer
name), visit count, date and odometer range, service type and billing counts, line types, top components,
review counts and documents.

`vsh-results/` holds customer data: do not commit it.

## 5. Batch run 2 (2026-11-29 evening, after Phase II)

Setup:
- Commit `da70431`.
- gpt-oss-20b on vLLM, on a g6.xlarge with one L4 GPU, context 65536 and `max_tokens` 16384.
- docling-serve running.
- Files ran one at a time; the whole batch took about 18 minutes.

| File | Path | Visits | Time | Outcome |
|---|---|---|---|---|
| Audi.xlsx | T | 21 | 35 s | ✅ 251/252 fields right; classify about 90% |
| Kia_rep.xlsx | T | 12 | 7 s | ✅ |
| Volkswagen.xlsx | T | 20 | 25 s | ✅ 171 lines |
| BYD.pdf | D | 13/13 | 150 s | ✅ dates, RO and km match; no amounts in the PDF; 1 PMS visit typed as Free Service |
| MG.pdf | D | 13 | 240 s | ⚠️ 1 of 16 visit pieces hit max_tokens; parse took 70 s |
| Mahindra.pdf | D | 7 | 152 s | ✅ no amounts; repair took 62 s |
| TATA.pdf | D | 3 | 33 s | ⚠️ not yet checked against the PDF |
| VOLVO.pdf | D | 22 (24 expected) | 271 s | ❌ `vehicle` hit max_tokens, so VIN, reg and make are empty; 2 visit pieces failed |
| RENAULT.pdf | D | 14 | 131 s | ❌ `vehicle` failed; RO numbers broken ("ROPUM A220040 76"); km wrong (11, 8, 0) |
| NISSAN AND DATSUN.PDF | D | 2 | 40 s | ❌ both visits have km 2630; amounts 0 and 10.6 |
| KIA.xlsx | – | 0 | 37 s | ❌ stacked key/value block layout; both windows hit max_tokens |
| Maruti.xlsx | – | 0 | 42 s | ❌ same as KIA (3 windows) |
| maruti 2.xlsx | – | 0 | ~35 s | ❌ same as KIA (1 window) |
| Ford, ISUZU | – | – | – | ⚠️ ran with BYD.pdf by mistake (the output source is BYD.pdf); re-run. Ford is `Ford.xlsx` |
| Skoda.xlsx | T | – | 14 s | ❌ `maps` failed with `IDEMPOTENCY_KEY_REQUIRED`: an unknown format saves a draft profile (a write tool), and the run had no `Idempotency-Key` header. Re-run with `-H "Idempotency-Key: <unique>"` |
| TOYOTA.pdf | – | – | – | ❌ 413 (58.6 MB, limit 25 MB) |

Findings:
- **Status hides empty results.** The run reports "succeeded" even with 0 visits (KIA, Maruti). The `VISIT_NOT_READ` review items are the only sign.
- **Where the time goes.** On the L4, `visits` makes one call per piece and takes about 95–160 s per PDF. `classify` takes 20–45 s, and `parse` (docling, CPU) takes 2–70 s. Header-row spreadsheets need no visits call and finish in seconds. Running files in parallel would let vLLM batch the calls.
- **Stacked-block xlsx needs a code reader.** KIA, Maruti and maruti 2 store each visit as a block of key/value rows, and `table.py` supports only `visit_per_row` and `line_per_row`. The model cannot finish these windows, even with 16K max_tokens.
