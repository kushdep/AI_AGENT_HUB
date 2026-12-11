# Handoff: vehicle-service-history workflow (Agent Hub)

Context for continuing this work in another Claude session. Last updated 2026-12-08.

## 0d. Update 2026-12-08: accuracy/speed rework (Phases 0–F), uncommitted — read the plan doc first

- **Read first:** `docs/implementation/vehicle-service-history-accuracy-speed-plan.md`. It has the baseline, 30
  root causes (R1–R30) with evidence, the fix plan (Phase 0 key/scorer, A LLM settings, B inputs that reached
  0 visits, C split/line correctness, D spreadsheet path, E vehicle/repair/dealer, F PDF tables, G
  multi-vehicle decision) and an implementation-status table.
- **New architecture doc:** `docs/implementation/vehicle-service-history-reading-guide.md` traces one report
  field backwards to its source text, stop by stop (PDF page → metrics → events → store → assemble → classify
  / visits / repair → split → parse/tables). Read this before changing the pipeline.
- **Baseline (2026-12-07):** 35-file batch vs. the 51-case answer key (outside the repo). Field accuracy
  0.2867, visit recall/precision 0.5534/0.9589; 16 multi-vehicle cases excluded; 10 runs failed at `store`
  (`NO_VEHICLE_ID`).
- **Status:** Phase 0, A1–A3, most of B, C, D, E and F1 are done in the repo and unit-tested (1170 tests pass),
  but **not committed and not run live**. Offline-only numbers so far: spreadsheets 0.2518 → 0.9524 (xlsx
  harness), MG table read 0.111 → 0.885.
- **Before the next live run:** `agent-hub migrate` (`doc.parse` has a new `vision_forms` arg), restart the hub
  stack, restart vLLM with `MAX_NUM_SEQS=8` (check the `Maximum concurrency` line in its log; A4, still open) and
  confirm `--reasoning-parser openai_gptoss`, then re-run all files and `agent-hub eval-extraction` against
  revision 3.
- **Open decisions:** multi-vehicle files (Phase G), which model string the answer key wants for Kia
  ("QY1IC" is the printed code), fuel aliasing (model/dictionary say BEV/PETROL, the key says Electric/Gasoline).
- **New, uncommitted:** 19 format profiles (citroen, jeep, porsche, bmw_dealer_detail, honda_oem_visit,
  honda_service_requests, hyundai_complete_history, jaguar_land_rover_history_report, mahindra_history_report,
  mahindra_service_history, maruti_suzuki_msil_web, maruti_suzuki_oem_visit, maruti_suzuki_service_report, …),
  `scripts/vsh_batch.sh`, `config/model_aliases.qwen-vl-4b.yaml`, `report.json` / `report.rev2.json`
  (evaluation score summaries only, no customer data — not yet in `.gitignore`).
- **Citroën audit (plan doc §6.1):** selling dealer was leaking onto every visit, insurance claims showed as
  Customer Paid, and the complaint was missing on 9 of 13 visits — all fixed. Classify mislabeling body parts
  under Battery/Tyres is still open (unconfirmed cause).

## 0c. Update 2026-12-05: sections, repeats split, one vehicle per file, vision on the Mac (code in `dabe41e`)

- **Vision on the Mac.** Text stays on gpt-oss (vLLM). The `vision` alias has its own `base_url`, pointing to LM Studio
  on the Mac (`config/model_aliases.gptoss-mac-vision.yaml`, set through `HUB_MODEL_ALIASES_PATH`).
- **Page forms and sections.** `doc.parse` now gives each page a form (screenshot / image / scan / digital / empty) and
  cuts the file into sections (`documents/layout.py`).
- **Split per section.** `split` cuts each section on its own. A new `repeats` mode finds the visit start with no
  profile: Honda's report gives 53/53 visits.
- **One vehicle per file.** A file with more than one vehicle (two VINs or two labelled registrations) fails with
  `MULTIPLE_VEHICLES` before any model call.
- **Details:** `docs/implementation/vehicle-service-history-pdf-tables-plan.md` §6.1 has the as-built table, the
  live-run findings (BMW `max_tokens`, curl `--form-string`) and the open points.
- **Debug run.** Input `debug: true` makes `parse` and `split` return a `trace` (page forms and why, sections, format
  scores, visit starts, pieces); open it in `scripts/vsh_run_viewer.html`.
- **Vehicle header.** With several sections, the vehicle step reads the main section's header (most visits) and the
  first visit, not the first section's screenshots.
- **Not run live yet.** Docling was down. Deploy with `make up`, then re-run with Docling up.
- **Unit tests:** 1113 pass.

## 0b. Update 2026-11-30: PDF tables read by code (step D5a), uncommitted

- Batch run 2 showed the PDF path guessing (Nissan/Renault years 2020 for 2025, broken RO numbers, repair writing 0).
- Built: `doc.parse` keeps Docling's table cells (`tables_file_id`); `pdf_tables.py` reads them with the spreadsheet
  code in the `split` step; MG is now read by code only, Renault / Nissan / TATA / Volvo get RO, dates, km from the
  table cells; RO / date clean-up in `normalise`; repair refuses 0 for empty amounts and values copied from another
  visit; "Visit N" / Customer ID never become an RO. Plan, spike results and as-built table:
  `docs/implementation/vehicle-service-history-pdf-tables-plan.md`. Spike script: `scripts/docling_tables.py`.
- Not run live yet. Deploy with `make up` (migrate syncs `doc.parse` and `vehicle.split_visits` specs), then re-run
  the 8 PDFs. docling-serve was running locally on :5001 for the spike.

## 0a. Update 2026-11-29 evening: read this before §0

- **Committed.** Fixes 1–7 and P0–P4 from §0 are committed as `da70431 Phase II done`. Still untracked: `config/model_aliases.vllm-gptoss.yaml`, `deploy/vllm-gptoss/`, the two report PDFs in the repo root, and `scripts/make_vsh_report.py`.
- **Model is now gpt-oss-20b, not qwen.**
  - It is served by vLLM on an AWS g6.xlarge (one L4 GPU), set up in `deploy/vllm-gptoss/`. The user set `MAX_MODEL_LEN=65536`; the compose default is 32768.
  - In `config/model_aliases.vllm-gptoss.yaml`, `default` and `fast` use `max_tokens: 16384`, and `vision` uses 8192. Reasoning effort is `low`, and reasoning tokens count against max_tokens.
- **docling-serve must be running.** If it is not, `parse` fails within about 1 s with `ConnectError`.
- **Batch run 2026-11-29 on all 17 files:** results are in `vsh-results/` and the table is in findings doc §5. Totals:
  - 6 files are good: Audi, Kia_rep, Volkswagen, BYD, MG, Mahindra.
  - 3 files gave 0 visits (KIA, Maruti, maruti 2). These are stacked-block xlsx files.
  - Volvo, Renault and Nissan gave bad data.
  - Ford and ISUZU were run with BYD.pdf by mistake and must be re-run. Ford is `Ford.xlsx`, not a PDF.
  - Skoda failed with `IDEMPOTENCY_KEY_REQUIRED`, and Toyota with 413.
- **PDF report:** `scripts/make_vsh_report.py` turns a result JSON into a report in the Vahan template style (reportlab, A4). It follows the rules in `SHMS_Rulebook/report-queries.js`. Run it with:

  ```bash
  uv run --no-project --with reportlab python scripts/make_vsh_report.py vsh-results/X.json X_Service_History_Report.pdf
  ```

  It shows "Make not recorded" when the make is missing, and "Not recorded" for cost when a document has no amounts.
- **Audi accuracy (shown to the manager):**
  - Field extraction: 251 of 252 fields correct (99.6%).
  - Classification: about 90% correct. Wrong examples: speed sensor → Wheel Alignment, fuel flap → Fuel Filter, PASTE → Paint Work, PDI → Body Panel.
- **Next, in order:**
  1. Re-run Ford.xlsx and ISUZU.pdf with the right files, and Skoda with an `Idempotency-Key` header.
  2. Build a stacked-block reader in `table.py` for KIA, Maruti and maruti 2 (layouts today: only visit_per_row and line_per_row).
  3. Look at why `vehicle` hits max_tokens on Volvo and Renault, and why Renault and Nissan RO numbers come out broken.
  4. Fix classify errors.

## 0. Latest state (2026-11-29): read this first

Sections 1–7 below date from 2026-11-25 and are partly stale. The branch is now
`feature/vehicle-service-history`, not `main`. The spreadsheet path, format profiles and PDF report have been
built since then. Where this section disagrees with sections 1–7, this section wins.

### Docs to read

| Doc | What it holds |
|---|---|
| `docs/implementation/vehicle-service-history-accuracy-speed-plan.md` | **Start here now (§0d).** 35-file batch baseline, root causes R1–R30, fix phases, implementation status |
| `docs/implementation/vehicle-service-history-reading-guide.md` | How to trace one report field back to its source text, step by step |
| `docs/implementation/vehicle-service-history-test-findings.md` | 9 real dealer files run on 2026-11-28/29: results, problems A–F, fix order |
| `docs/implementation/vehicle-service-history-handoff.md` | Product, contract and step map (as of 2026-11-26) |
| `docs/implementation/vehicle-service-history-function-flow.md` | Call tree of every step, module by module |
| `docs/implementation/vehicle-service-history-speed-plan.md` | Why a run takes minutes, and the speed steps |
| `docs/implementation/vehicle-service-history-uml/` | Use case, activity, sequence and state diagrams (Mermaid) |

### Where things stand

- **The spreadsheet path (`T`) works.** Volkswagen.xlsx gave 20 of 20 visits.
- **The document path (`D`) fails on every PDF.**
  - BYD, ISUZU, Mahindra, MG and TATA lose or merge visits.
  - Nissan, Renault and Volvo time out at 900 s.
  - Toyota (58.6 MB scan) is rejected with 413.
  - Root cause: the whole document goes to one `visits` LLM call. Small files stop after the first visit, large files are cut at `max_input_chars: 30000`, and long answers pass the 300 s per-call limit, are retried twice, and then hit the workflow timeout.
- **Agreed fix order** (findings doc, section 3):
  1. Split documents per visit before `visits`.
  2. Never merge visits whose RO, date or km differ, and don't accept billing codes as invoice numbers.
  3. Limit classify: `max_tokens` ~1,500, `maxItems`, and dedupe components. This fixes the repetition loop: one call wrote "Fuel Filter" 102 times.
  4. No model repair of RO or invoice numbers.
  5. Use a document's summary table as a checklist of expected visits.
  6. Fix value maps, fuel words, and VIN WMIs `MEX` and `LC0`.
  7. Split comma-joined part cells.
- **Fix 1 is built (P0 + P1, 2026-11-29, uncommitted, first live run on BYD done):**
  - `split.py` finds a PDF's format from the profile signature and cuts its Docling text per visit. Profiles have a new `document:` section (`summary_key`/`summary_with` or `visit_start` regexes); 8 PDF profiles have one. Offline on the 8 text PDFs: visit counts 13/5/13/7/2/14/3/24, all correct (Volvo has 24, not ~15).
  - Workflow: new steps `split` (tool `vehicle.split_visits`, **needs a tool grant**), `vehicle` (one call per document) and `visits` (one call per piece, `max_tokens: 3000`). `batches`/`repairs`/`checks` regroup pieces per document (`pieces.regroup`).
  - Runner: `on_item_error: continue` (failed item = null, `VISIT_NOT_READ` / `VEHICLE_NOT_READ` review items) and `llm.max_tokens`.
  - Docling pads tables: Volvo's 595K chars are 128K once squeezed (`split.squeeze`).
  - Live BYD run 1: 13/13 visits with the right RO numbers, but `WORKFLOW_TIMEOUT` at 900 s (visits 501 s, classify 336 s). With 4 calls at once each writes ~5 tokens/s, so 300 s ≈ 1,600 tokens; one visits call and one classify call ran to the 300 s cut and were tried again.
  - Speed fix (P3, uncommitted, not yet run live): `llm.omit_nulls` lets the model leave out empty value fields. `LiteLLMModelClient.structured(strict=False)` sends a plain JSON Schema, because the OpenAI SDK makes every Pydantic field required. Objects and arrays stay required. This is on for `vehicle`, `visits` and `classify`; visits `max_tokens` is 2000, classify `max_tokens` is 1500, and classify batches hold at most 30 lines.
  - Live BYD run 2 (omit_nulls with nothing required): succeeded in 589 s (visits 290 s, classify 87 s, repair 186 s); visit tokens down 42%. But the model also left out values the text gives: km on 11/11 visits, 3 RO numbers (2 visits merged away: 11 instead of 13), line descriptions, and the vehicle's make and registration.
  - Fix after run 2 (uncommitted, not yet run live): a schema's `required` list stays required under `omit_nulls`. Visits and lines list their Tier 1 fields and amounts; classify lists its types and components. `vehicle` no longer uses `omit_nulls`. `pieces.regroup` takes the split key as a left-out RO number.
  - P3 done (uncommitted, not yet run live): output_schema `maxItems` now goes to the model, and a longer list is cut, not refused (`workflows/llm.py`). Classify allows at most 4 visits, 20 components and 60 lines per component. `assemble.labels_for` reads a repeated group or key-work phrase once.
  - Live BYD run 3 (required fields; before P2/P3): succeeded, 13/13 visits, km on 12/13, about 810 s. visits took 578 s with 8.8K tokens: visit 1 (26 lines) ran to the 300 s cut and was tried again. max_tokens 2000 does not protect, because at ~5 tok/s that is 400 s. The next speed fix is smaller pieces (MAX_PIECE_CHARS) and max_tokens ≤ 1500.
  - P2 done (uncommitted, not yet run live):
    - Records join only when no identity field (RO, invoice, date, km) disagrees; otherwise they stay apart with a `VALUE_CONFLICT` warning.
    - `checks.NOT_REPAIRED` keeps RO and invoice numbers out of model repair.
    - `MISSING_VISITS` warning when the history has fewer visits than the split found (`pieces.missing_visits`).
    - A replay of run 3's step results through the new assembler gives 13 visits and no MISSING_VISITS.
  - Fix 6 done (uncommitted, not yet run live):
    - `rules.SERVICE_WORDS` / `BILLING_WORDS` read the package and the workshop's service-category and billing words: free, campaign/recall/PDI, body & paint, running/general repair and breakdown, paid/preventive maintenance.
    - New WMIs: `LC0` = BYD; `MEX` is shared by Volkswagen and Skoda, and the model name decides (`columns.vin_make`).
    - The VIN model year (position 10) is read only for MEX, LC0, WAU, WUA and TMB.
    - `table.LINEUP_FUEL`: BYD → BEV.
    - `assemble._derive` fills make, model year and fuel on both paths, recorded in `field_origins`.
  - Fix 7 done (uncommitted): in a line-per-row sheet, a row whose part numbers or labour codes are a comma list is split with `_list_lines`. Volkswagen.xlsx now gives 171 lines for 20 visits instead of 35. Codes sorted on their own are still left off, as before.
  - Speed: pieces now hold at most 14 table rows (`split.MAX_PIECE_ROWS`, about 1,150 answer tokens), and visits `max_tokens` is 1500. The split dry run still gives every visit right; BYD gets 6 more parts.
  - P4 done (uncommitted, not yet run live):
    - Layout `summary_fields` (BYD, MG) and `visit_fields` (TATA only; Docling breaks Renault, Nissan and Volvo cells) name the columns for service_date, delivery_date, odometer_reading and dealer_name.
    - `split` reads them in code and checks each value's shape (date, km); a row whose cell count differs from the header's is skipped.
    - `pieces.regroup` puts these values over the model's. A piece answered with no visit becomes a visit from its summary row.
    - Dry run: BYD 13/13, MG 13/13 and TATA 3/3 visits get date, km and dealer from code.
  - Fuel: FUEL_WORDS knows `gasoline`. `assemble._service_fuel` takes the one fuel the visits' service names give (origin `service_text`).
  - Next: a live run of BYD, then TATA, MG and Volvo; then commit when the user says so.
- **Uncommitted code from another session or the user, not by this session:**
  - `assemble.py` and `tool.py`: `checks` still builds the output when an earlier step failed or was skipped; null step results are read as empty.
  - the workflow YAML: `batches` is optional in `checks`.
  - `test_vehicle_service_history_workflow.py`.

  Check `git diff` before building on it.

### Environment changes since 2026-11-25

- **LM Studio** must have `qwen/qwen3.5-9b` loaded with **context 16384**. It is currently 16384 with parallel 4.
  - At 8192 the `visits` step fails with `MODEL_CONTEXT_EXCEEDED`.
  - Load it with:

    ```bash
    lms unload --all && lms load qwen/qwen3.5-9b --context-length 16384
    ```

  - Check with `lms ps`.
  - Server logs are in `~/.lmstudio/server-logs/2026-11/<date>.1.log`. "Client disconnected. Stopping generation" there means the Hub cut a call at 300 s.
  - The prompt cache disk is full (3,652 of 3,656 MiB).
- **Gateway token:** it is in `.env` as `GATEWAY_TOKEN`; `secrets/` and `deploy/gen_secrets.py` are gone.
  - The user pasted the raw token in chat three times. Never repeat it; it must be rotated.
  - Claude must not read it or call the Hub with admin roles (the permission classifier blocks it). The user runs the curl.
- **Test files** are in `~/Documents/Projects/`:
  - Volkswagen.xlsx, Skoda.xlsx, KIA 1/2.xlsx, FORD (1).xlsx, Ford.xlsx, Maruti.xlsx, maruti 2.xlsx, Audi.xlsx
  - BYD.pdf, ISUZU.pdf, Mahindra.pdf, MG.pdf, TATA.pdf, NISSAN AND DATSUN.PDF, RENAULT.PDF, VOLVO.pdf, TOYOTA.PDF

  They hold real customer data. Never commit them, and anonymise any file before using it as a fixture.
- **Results** are saved in `vsh-results/<file>.json`. This folder holds customer data and is **not yet in `.gitignore`**: add it before any `git add .`.
- **`~/vsh-summary.jq`** (on the user's machine) prints a short summary of a result: status, step times, vehicle with the VIN's last 6 characters only, visit count, date and km range, service type and billing counts, line types, top components, review codes and documents.
- **UAT server** (`ubuntu@uat-fitsib:~/repo/fitsib-ai-service`):
  - Create the external network first: `sudo docker network create litellm_default`.
  - Then run `sudo docker compose up -d --build`.
  - The UAT compose has no `mongo` service, so `.env` must point at a reachable MongoDB and LLM.

### Test command (the user runs it from the repo root)

```bash
T=$(grep '^GATEWAY_TOKEN=' .env | cut -d= -f2-); f="BYD.pdf"; b="BYD"; out="vsh-results/${f%.*}.json"; mkdir -p vsh-results; curl -sS -X POST http://localhost:8080/v1/workflows/vehicle-service-history/invoke -H "Authorization: Bearer $T" -H "X-Tenant-Id: acme" -H "X-User-Id: user-1" -H "X-Roles: tenant.admin" -F "documents=@/Users/anshulgupta/Documents/Projects/$f" -F "input={\"brand\":\"$b\"}" --max-time 960 -o "$out" -w '\nHTTP %{http_code} | first byte %{time_starttransfer}s | total %{time_total}s | response %{size_download}B\n' & pid=$!; s=$SECONDS; while kill -0 $pid 2>/dev/null; do printf "\r⏳ running %ds" $((SECONDS-s)); sleep 1; done; wait $pid; jq -f ~/vsh-summary.jq "$out" 2>/dev/null || cat "$out"
```

Use `--max-time 960`. At 900 the server's timeout error body is lost.

### Working with the user

- The user writes in Hinglish and wants short answers with tables and analogies.
- Commit only when the user says so.
- Use `uv run python -m …`; the `.venv/bin/*` scripts point at a different copy.
- Customer names appear only as initials in traces, and contact columns are never read.

## 1. Goal

Read a vehicle's service documents and return exactly the data needed to fill the **Vahan Service History report template** (`~/Downloads/Vahan_Service_History_Final 1.pdf`). Field names follow the data dictionary (`~/Downloads/Service History data_Organized (1).xlsx`, sheet "Parameters - Data Dictionry"). It lists canonical names, "Raw OEM Field Variations", and 20 OEM sheets that give raw column names in "Extracted from raw parameter '...'".

- The test file is `~/Downloads/Audi.xlsx`: an Audi DMS export, one row per visit, with 21 visits and 248 labour/part lines.
- The user calls the **`vehicle-service-history`** workflow. **`document-fields`** is the generic invoice workflow; it returns irrelevant invoice fields and must not be used for this.
- The user is frustrated by slowness and irrelevant output. Keep answers short and keep the response limited to template data.

## 2. Environment

- **Project:** `/Users/anshulgupta/Documents/Projects/AI Service`. It is Agent Hub: FastAPI, MongoDB (db `agent_hub`), Redis, docker compose.
  - The API is at `http://localhost:8080`; health is internal on :9000.
  - Rebuild with `make up`.
  - Branch `main`. All the work below is **uncommitted**.
- **Python tools:** the `.venv/bin/*` shebangs point at a different copy (`~/Desktop/Agentic_AI/agent-hub`), so always use:
  - `uv run python -m pytest`
  - `uv run python -m mypy src`
  - `uv run ruff check …` and `uv run ruff format …`
  - `uv run python .venv/bin/lint-imports`
- **Machine:** a 16 GB Mac under heavy memory pressure and swap.
  - The Docker VM takes about 6.4 GB (7.7 GB allowance; containers use ~1.7 GB).
  - The LM Studio model takes ~6 GB and docling-serve ~1.3 GB.
- **LM Studio:** model `qwen/qwen3.5-9b`.
  - It generates ~18 tok/s and processes prompts at ~160 tok/s under memory pressure.
  - After a restart or a JIT load it comes back at its defaults (context 8192, parallel 4). The current state is 8192/4.
  - To set the context manually: `export PATH="$HOME/.lmstudio/bin:$PATH"; lms load qwen/qwen3.5-9b --context-length 32768 --parallel 1 --identifier qwen/qwen3.5-9b -y`. Use 16384 if memory is tight.
  - Logs: `~/.lmstudio/server-logs/2026-11/2026-11-25.1.log`.
- **Tenancy:**
  - The `X-Tenant-Id` header is the tenant's external_ref **`acme`**. The internal id `ten_01m88mgenz89zz33ndq358pynp` gives a 403 TENANT_NOT_PROVISIONED.
  - Other headers: `X-User-Id: user-1`, `X-Roles: tenant.admin`. tenant.admin maps to hub.admin, hub.approver, hub.tool_invoker and hub.user.
- **Tool grants** are per tenant (collection `tool_grants`). Admin endpoint: `POST /v1/tool-grants`. Grants are **done** for `vehicle.read_table` and `vehicle.plan_classification` (role hub.tool_invoker, callers direct+agent). `vehicle.assemble_history` was already granted.
  The store/report steps (5 Dec 2026) add two WRITE tools that each need a grant too: `vehicle.save_history`
  and `vehicle.build_report` (same role and callers). Write tools also need an `Idempotency-Key` header on the
  invoke request (else the step fails with IDEMPOTENCY_KEY_REQUIRED); `scripts/vsh_demo.py` sends a fresh one
  per upload. Browser FEs calling the API directly need `HUB_CORS_ORIGINS` (comma-separated origins).
- **Security:**
  - The user once pasted the raw gateway token in chat. Never repeat it. It lives in `.env` as `GATEWAY_TOKEN`; the hub checks `HUB_GATEWAY_TOKEN_HASHES`.
  - Claude's permission classifier blocked Claude from calling the Hub with admin roles and the gateway token. Don't work around it; **the user runs those curl commands**.

## 3. Hub mechanics that matter

- **Workflows** are YAML DAGs in `config/workflows/`.
  - Step types: `tool` and `llm` steps, `for_each`, and a step-level `if` (which cannot reference `item`).
  - Templating: `${...}` with `?`, `??` and the `*` wildcard. The wildcard flattens list results, so a per-item list such as `parse: []` / `[{file_id}]` works as a filter.
- **Tool results over 64 KB** (`tool_result_inline_max_bytes`) go to artifacts with `result: None`, and the workflow runner doesn't resolve `result_ref`.
  - So large data goes through the file store (`ctx.files.put/get/read`) and is passed on by file ID.
  - LLM steps accept `documents: [file_ids]`, whose text is appended to the prompt.
- **Errors:** model errors are in `src/agent_hub/llm/errors.py`; the retry policy is in `src/agent_hub/llm/client.py` `_execute` (~line 326).
  - `BadRequestError` (HTTP 400) becomes `ModelBadRequest` (not retryable).
  - Connection errors and 5xx are retried twice (0.5 s, 1.5 s backoff), then raise `ModelUnavailable`.
- **Audit:** collection `audit_log` (fields: occurred_at, action, target_id, outcome, request_id). The `runs` collection was empty for these workflow invokes.

## 4. What was built (all uncommitted)

The package is `src/agent_hub/workflows/library/vehicle_service_history/`.

| File | Purpose |
|---|---|
| `models.py` | The template-aligned contract (`Vehicle`, `ServiceLine`, `ServiceVisit` and `ServiceHistory`, which holds vehicle, service_visits, extras, review and documents). |
| `columns.py` | Header → (role, field) mapping built from the dictionary and OEM sheets. Roles: VEHICLE/VISIT/LINE/TAX/HINT/IGNORE. Also `WMI_MAKES` (VIN prefix → make, e.g. WAU = Audi), `normalise_header` and `role_of`. |
| `table.py` | `read_sheets()`: reads spreadsheet exports with no model (details below). |
| `batches.py` | `plan()`: splits visits into batches of ≤4 visits and ≤48 lines, written as compact text, so each classify call fits an 8k context. |
| `assemble.py` | `assemble()` (legacy path), `combine()` (rebuilds upload order across tabular and parsed docs), `labels_for()` (maps batch answers back to visits and lines), and the checks. |
| `tool.py` | Three native tools: `vehicle.read_table` v1, `vehicle.plan_classification` v1, `vehicle.assemble_history` v3. |
| `evaluation.py`, `cli.py`, `config/evals/vehicle-service-history.json` (rev 2) | Evaluation using visit_recall and visit_precision. |

**Contract fields:**
- **Vehicle:** vin, registration_number, make, model, variant, model_year, engine_number, fuel_type, body_type, transmission, engine_capacity_cc, seating_capacity, color, vehicle_category, registration_date, registration_state, rto, rc_status, customer_name, ownership_sequence, ownership_type, financer_name, financing_status, loan_type, source.
- **ServiceVisit:** repair_order_number, invoice_number, service_date, delivery_date, odometer_reading, dealer_name, dealer_code, dealer_city, service_advisor, customer_complaint, service_type, settlement_type, key_work (≤3), total_parts_amount, total_labor_amount, discount_amount, tax_amount, total_invoice_amount, next_service_due_date, lines, source.
- **ServiceLine:** line_type (labour/part/other), operation_code, operation_description, labor_hours, part_number, part_description, part_quantity, part_unit_price, amount, component, action, body_panel, view, source.

**What `table.py` handles:**
- **One row per visit** (Audi): labour and part cells are comma-separated lists. Descriptions and codes are sorted *separately*, so codes are attached only when the lists look aligned; otherwise there is a "codes were not attached" note.
- **One row per line:** rows are grouped by RO or invoice number.
- **Amounts:** Amount is parts + labour before tax, so when the total ≈ parts + labour and tax > 0, the taxes (GST Total, VAT, Service Tax, CGST/IGST/SGST/UTGST) are added.
- **Hints:** the workshop's service category and billing words, and warranty amounts, are passed to the model.
- **Vehicle block:** the most frequent value per field; make comes from the VIN when there's no make column.
- **Other columns:** constant unknown columns become `extras`, varying ones are listed in `unused_columns`, and contact columns are dropped.

**Workflow `config/workflows/vehicle-service-history.yaml`:**

| Step | What it does |
|---|---|
| `tables` | `vehicle.read_table` for each document |
| `parse` | `doc.parse`, only for files that aren't service tables |
| `vision` | Images |
| `visits` | LLM extraction for non-tabular docs |
| `batches` | `vehicle.plan_classification` |
| `classify` | LLM for each batch: service_type, settlement_type, key_work, and components with line numbers |
| `checks` | `vehicle.assemble_history` |

Settings: `timeout_s 900`, `max_parallel 1`, `max_items 60`.

**Other changed files:**
- **Tests:** `tests/unit/workflows/test_vehicle_service_history_{assemble,workflow,evaluation,table}.py`.
- **Docs:** `docs/implementation/vahan-report-field-mapping.md` (per-page template mapping, plus "How documents are read") and `docs/implementation/local-llm-vehicle-service-history-plan.md`.
- The git status also shows earlier uncommitted work: a direct LLM client (`llm/factory.py`, LM Studio aliases), docling, and document-fields.

**Checks at last run:**
- 906 passed, 20 skipped.
- mypy is clean.
- Ruff is clean on changed files.
- Import contracts: only the pre-existing broken `common.jsonutil -> bson`.

The Hub is rebuilt and the tools are registered.

## 5. Live results on Audi.xlsx (2026-11-25)

| Time (IST) | Request id | Result |
|---|---|---|
| 19:23–19:26 | req_01m89fqabcd63v6c0b2w1eff74 | **failed.** Saved in `vsh-result.json`. Classify batches 1–2 succeeded; 3–5 got `MODEL_BAD_REQUEST` "Model rejected the request: Model unloaded."; 6–7 got `MODEL_UNAVAILABLE`; `checks` was skipped. |
| 19:27–19:32 | req_01m89fye4yac4af2j7q3zsw3je | **succeeded** (305 s). Output went to the user's Postman; not saved. |
| 21:19 | req_01m89paqh3gt1h1av35xvbt6dt | **failed** after 15 s, during classify (reason not checked yet; LM Studio was probably still loading). |
| 21:28–21:33 | req_01m89pw2whydx4y97g02gnh2a8 | **succeeded** (271 s). Output in Postman; not saved. |

**Root cause of the 19:26 failure:**
1. At 19:25:40, LM Studio's model process crashed with `[ERROR][qwen/qwen3.5-9b] Error: Channel Error`, most likely from memory pressure.
2. The JIT reload then failed twice: `Failed to load model … Operation canceled` and `… Error loading model`.
3. The LM Studio server restarted at 19:26:24.
4. Meanwhile the Hub:
   - treated LM Studio's HTTP 400 "Model unloaded." as a permanent `ModelBadRequest`, with no retry;
   - used up its 2 short retries (0.5 s and 1.5 s) on connection errors;
   - failed the whole `classify` step because one item failed, so `checks` never ran.

**Classification quality** (from the successful batches in the LM Studio log): the answers are plausible but rough. Examples:
- Many lines are lumped under "Other / Inspected".
- A wheel-speed sensor is tagged "Wheel Alignment & Balancing".
- "Glass / Paint Work" appears.
- Almost every visit gets settlement "Customer Paid".

The prompt needs tuning once the full output is checked.

## 6. Next steps (not done yet)

1. **Treat model reloads as transient** in `src/agent_hub/llm/client.py` `_execute`.
   - A 400 or stream error whose text contains `model unloaded`, `failed to load model`, `channel error`, `operation canceled` or `error loading model` should be retried like an unavailable model, not raised as `ModelBadRequest`.
   - Use a longer backoff for the direct (LM Studio) client, e.g. 2, 5, 10, 20 s, because a reload takes ~10–20 s.
   - Add a marker list plus a helper next to `is_context_error` in `llm/errors.py`, and unit tests in `tests/unit/llm/test_model_client.py` and `test_direct_model_client.py`.
2. **Don't fail the whole run for one failed classify batch.**
   - Check whether the workflow engine (`src/agent_hub/workflows/` runner/spec) supports item-level failure tolerance for `for_each`. A grep for `continue_on_error|on_error|allow_fail|partial` in `src/agent_hub/workflows/*.py` found nothing at the top level; check deeper.
   - If there is none, add an option (e.g. `on_item_error: continue` → the item result is null). `labels_for` already treats a `None` answer as "leave those visits unclassified".
   - Then `checks` should add a review item for the unclassified visits.
3. **Save and check a successful output.**
   - Ask the user to run the curl below (it writes `vsh-result.json`), or to save their Postman response.
   - Verify 21 visits, the vehicle block (VIN `WAUZDE8U1EY002099`, reg `TN10AP9988`, make Audi, model Q3, variant "Audi Q3 quattro 35 TDI"), amounts, taxes and review items against Audi.xlsx and the template mapping doc.
4. **Tune the classify prompt** using the issues in section 5.
5. Optional:
   - Smarter splitting of upper-case part names containing commas ("BUTT CONNECTOR, WATERTIGHT" is split into two lines today).
   - Lower Docker's memory allowance (ask the user first).
   - Commit the work (ask the user first; branch off `main`).

## 7. Commands (the user runs these from the project folder)

Run the workflow and save the result:

```bash
curl -sS -X POST http://localhost:8080/v1/workflows/vehicle-service-history/invoke -H "Authorization: Bearer $GATEWAY_TOKEN" -H "X-Tenant-Id: acme" -H "X-User-Id: user-1" -H "X-Roles: tenant.admin" -F "documents=@/Users/anshulgupta/Downloads/Audi.xlsx" --max-time 900 -o vsh-result.json && jq '{status, steps: (.steps|map_values(.status)), visits: (.output.service_visits|length)}' vsh-result.json
```

Inspect a failed step:

```bash
jq -c '.steps.classify | {status, error, items: (.items|map({status, err: .error.code}))}' vsh-result.json
```

See the audit trail since a time (UTC):

```bash
docker compose exec -T mongo mongosh agent_hub --quiet --eval 'db.audit_log.find({occurred_at:{$gte:new Date("2026-11-25T13:55:00Z")}}).sort({seq:1}).forEach(r=>print([r.occurred_at.toISOString().slice(11,19), r.action, r.target_id, r.outcome, r.request_id].join(" ")))'
```

Check what LM Studio has loaded:

```bash
export PATH="$HOME/.lmstudio/bin:$PATH"; lms ps
```
