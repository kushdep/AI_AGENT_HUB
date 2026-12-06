# Local LLM + Vehicle Service History Extraction — Implementation Plan

## Goal

Run Agent Hub's document extraction on a local model (no LiteLLM, no hosted provider) and add a
`vehicle-service-history` workflow that turns uploaded service documents (DOCX, XLS/XLSX, PDF, PNG/JPEG
scans) into one canonical JSON for the report system.

The Vahan Service History report (vehicle overview, service summary, timeline, component register,
accident assessment, health score) is **built and rendered outside the AI service**. The AI service only
extracts and classifies; every total, count, repeat pattern and score is computed downstream from the
returned events, so the report cannot contradict itself.

## Target machine

| Item | Value |
|---|---|
| Hardware | Apple M4, 16 GB unified memory |
| Model runtime | Ollama (OpenAI-compatible API at `http://localhost:11434/v1`) |
| Model | Qwen 3.5 9B, Q4_K_M (~6 GB); fallback `qwen3-vl:8b` if scans read poorly |
| Document parser | Docling (docling-serve), running natively on the Mac |

Models ≥ 27B do not fit in 16 GB. Model names live in the alias file, so swapping a model is a one-line
change.

### Why Ollama over LM Studio

Both expose the same OpenAI-compatible API, so the Hub integration is identical and switching is a URL
change.

- Ollama runs headless as a background service.
- A Modelfile bakes in `num_ctx` and `repeat_penalty`, which the OpenAI-compatible API cannot set per
  request.
- The same setup carries over to a Linux server.
- LM Studio (MLX engine) may be faster on Apple Silicon; it remains a drop-in alternative.

### Why Qwen

| Model | Q4 size | Images | Notes |
|---|---|---|---|
| **Qwen 3.5 9B** | ~6 GB | Yes | Strongest at this size on documents, tables, JSON; one model for text and scans; Apache 2.0 (confirm on model card) |
| Gemma 3 12B | ~8 GB | Yes | Closest alternative; tighter on memory |
| Llama 3.1 8B | ~5 GB | No | Usable after Docling for text; older, weaker at strict JSON |
| Llama 3.2 Vision 11B | ~8 GB | Yes | Weaker document reading; tight on memory |
| Phi-4 14B | ~9 GB | No | No images; tight on memory |
| DeepSeek-R1 distills | 5–9 GB | No | Reasoning-heavy, slow; poor fit for extraction |

Final choice is confirmed in Phase 4 against real documents.

### Why Docling

The current `doc.extract` returns plain page text for PDFs, so invoice and job-card tables lose their
column structure, and `doc.ocr` (Tesseract) is weak on scanned or photographed job cards. Docling
returns Markdown with tables intact for PDF, DOCX, XLSX and images, and can use macOS OCR for scans.
The 9B model then reads clean, structured text instead of rebuilding tables.

## Model settings

| Setting | Value | Where |
|---|---|---|
| `num_ctx` | 16384 | Modelfile / `OLLAMA_CONTEXT_LENGTH` |
| `temperature` | 0 | Modelfile |
| `repeat_penalty` | 1.0 (protects repeated part numbers and amounts) | Modelfile |
| `num_predict` | 8192 | Modelfile |
| Thinking | Off | Per-alias request field (verify for installed Ollama version) |
| Output | JSON schema (structured output) | Hub (`structured: json_schema`) |
| `OLLAMA_NUM_PARALLEL` | 1 | Environment |
| `OLLAMA_MAX_LOADED_MODELS` | 1 | Environment |
| `OLLAMA_KEEP_ALIVE` | 30m | Environment |
| Scan rendering | 200–300 DPI | Docling / OCR |

Expect roughly 1–3 minutes per document on this machine.

---

## Phase 0 — Machine setup

1. Install and start Ollama.
   ```bash
   brew install ollama
   ```
   ```bash
   brew services start ollama
   ```
2. Set `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_KEEP_ALIVE=30m`,
   `OLLAMA_CONTEXT_LENGTH=16384`.
3. Pull Qwen 3.5 9B (confirm the exact tag in the Ollama library), then create `hub-qwen` from a
   Modelfile:
   ```text
   FROM qwen3.5:9b
   PARAMETER num_ctx 16384
   PARAMETER temperature 0
   PARAMETER repeat_penalty 1.0
   PARAMETER num_predict 8192
   ```
   ```bash
   ollama create hub-qwen -f Modelfile
   ```
4. Install and run docling-serve natively on the Mac (not in Docker, so it can use the GPU and macOS OCR
   and keep the Hub image small). Confirm its port and conversion endpoint for the installed version.
5. Smoke test from inside a Hub container: `http://host.docker.internal:11434/v1` returns JSON-schema
   output and accepts an image; docling-serve converts a sample PDF with tables.

**Done when:** both services answer from inside a container.

## Phase 1 — Direct LLM backend in the Hub

- **Settings** (`src/agent_hub/common/settings.py`): `llm_backend: litellm | direct`, `llm_base_url`,
  `llm_api_key`; raise `llm_read_timeout_s` to 300 and `llm_stream_idle_timeout_s` to 120 for local runs.
- **`DirectModelClient`** (`src/agent_hub/llm/client.py`), same `ModelClient` protocol, reusing the
  streaming, retry and structured-output code:
  - fixed API key; no per-agent key lookup (`KeyCache` bypassed)
  - no LiteLLM `metadata` request fields
  - `cost_usd = 0` (dollar budgets stop applying; token budgets remain)
  - per-alias extra request fields (used to turn thinking off)
- **Wiring:** pick the client by `llm_backend` in `src/agent_hub/worker/main.py`,
  `src/agent_hub/knowledge/factory.py` and the API's `ModelLlmCaller`.
- **Provisioning:** in direct mode, LiteLLM team/key provisioning and rotation in
  `src/agent_hub/api/routers/admin.py` and `src/agent_hub/tenancy/llm_keys.py` become no-ops.
- **Health check:** worker readiness calls `{llm_base_url}/models` instead of LiteLLM.
- **Aliases:** new `config/model_aliases.local.yaml` (selected via `model_aliases_path`) pointing
  `default`, `fast` and `vision` at `hub-qwen`; the cloud alias file is unchanged.
- **Tests:** unit tests for `DirectModelClient` (fake HTTP) and for skipped provisioning.

**Done when:** `platform:document-extractor` answers a structured-output request through Ollama with no
LiteLLM running.

**Status (2026-11-25):** implemented and unit-tested against fake HTTP (decision D-056, LLD 06 "Direct
backend amendment"). Also fixed in the shared structured-output path: request fields (the thinking-off
field, LiteLLM metadata) were not reaching structured calls, and invalid or truncated JSON raised raw SDK
errors instead of `STRUCTURED_OUTPUT_INVALID`. The live acceptance check waits on Phase 0:

```bash
HUB_TEST_LLM_BASE_URL=http://localhost:11434/v1 uv run python -m pytest tests/live/test_direct_llm_live.py -v
```

Hub settings for local runs: `HUB_LLM_BACKEND=direct`,
`HUB_LLM_BASE_URL=http://host.docker.internal:11434/v1`,
`HUB_MODEL_ALIASES_PATH=config/model_aliases.local.yaml`. Tenants using the `vision` alias (Phase 3) need
it in `allowed_model_aliases`; the default is `default, fast`.

## Phase 2 — Docling parse tool

- New native tool `doc.parse` (`src/agent_hub/tools/native/builtin/documents.py`):
  - calls docling-serve through `ctx.http`
  - stores the Markdown (tables preserved) as a tenant file and returns its file ID
  - returns a per-page quality flag so poorly read pages can go to the vision step
  - `side_effect: read`, timeout ~300 s
- **Settings:** `docling_base_url`.
- **Egress:** add `host.docker.internal` to the private-address allow-list; the egress guard
  (`src/agent_hub/common/egress.py`) blocks local addresses by default.
- `doc.extract` and `doc.ocr` stay available as fallbacks.
- **Tests:** tool tests against a fake docling-serve.

**Done when:** `doc.parse` returns table-preserving Markdown for a sample invoice PDF, DOCX, XLSX and PNG.

**Status (2026-11-25):** implemented and unit-tested against a fake docling-serve
(`src/agent_hub/documents/docling.py`, `doc.parse` in `tools/native/builtin/documents.py`). It posts the
file to `/v1/convert/source` (`HUB_DOCLING_CONVERT_PATH`) asking for Markdown and the Docling JSON, adds
`--- page N ---` markers, flags pages with fewer than `min_page_chars` characters read, and stores a PNG of
each weak page (a supported image upload is reused as is). Servers that reject the page-break option are
retried without it. **Egress differs from the plan (D-057):** instead of adding `host.docker.internal` to
the shared private allow-list, which would let model-chosen `web.fetch` URLs reach services on the host
(including Ollama), `doc.parse` gets its own client that may reach only the docling host. Set
`HUB_DOCLING_BASE_URL=http://host.docker.internal:5001` on the tool executor. Not yet run against a real
docling-serve.

## Phase 3 — `vehicle-service-history` workflow

**Upload change:** `POST /v1/workflows/{name}/invoke` currently rejects a second file with the same form
field name. Accept several files under one field (`documents`) as a list
(`src/agent_hub/api/routers/workflows.py`).

**Workflow** (`config/workflows/vehicle-service-history.yaml`):

| # | Step | Kind | Purpose |
|---|---|---|---|
| 1 | `parse` | tool `doc.parse`, `for_each` document | Markdown + tables per document; OCR for scans |
| 2 | `vision` | llm (`vision` alias), `for_each` low-quality page | Re-transcribe pages Docling read poorly |
| 3 | `events` | llm, JSON schema | Vehicle details and every service event with parts/labour lines, keeping source labels |
| 4 | `classify` | llm, JSON schema with fixed enums | Service type, billing type, canonical component, action, body panel, "key work" summary |
| 5 | `checks` | new native tool | VIN length + checksum; line totals vs bill; missing required fields → `review` |

Steps 3 and 4 can be merged later to save ~30–40% time, at some accuracy cost.

**Classification enums** (from the target report):

- Service type: Regular Service, Free Service, Major Repair, Accident Repair, Other
- Billing type: Customer Paid, Insurance Claim, Free, Warranty
- Action: Replaced, Repaired, Paint Work, Inspected
- Body panel: fixed panel list mapped to front / rear / left / right / top views

**Output contract** (to the report system):

```text
vehicle{}      VIN, registration, make, model, variant, fuel, engine number, ...
events[]       date, odometer_km, ro_number, invoice_number, service_centre, service_advisor,
               customer_concern, service_type, billing_type, key_work, parts_total,
               labour_total, discount, tax, amount,
               lines[] { description, part_number, quantity, amount, component, action, panel }
extras{}       OEM-specific parameters (from the data dictionary)
review[]       failed checks, missing or low-confidence fields
source         document + page for every value
```

Canonical field names follow the "OEM Data Intelligence Report" sheet (7 categories, 18 universal
parameters, OEM-specific parameters). Brand label variants come from the "Parameters - Data Dictionry"
sheet, which still has to be read.

**Risk:** a workflow is capped at `timeout_s: 900`. A multi-document upload on 16 GB may exceed it; either
raise the cap for this workflow or run it as an async job. Decide after Phase 4 timings.

**Done when:** a multi-file upload returns the output contract above.

**Status (2026-11-25):** implemented and tested end to end with fake tools and model
(`config/workflows/vehicle-service-history.yaml`, step code in
`src/agent_hub/workflows/library/vehicle_service_history/`, tool
`vehicle.assemble_history`). Changes from the table above:

- `events` and `classify` run once per document, so each call fits the 16k-token local context; the
  workflow's last step merges visits seen in several documents (repair-order number, then invoice number,
  then date and odometer) before running the checks, which also flag odometer going backwards and
  conflicting values. The VIN check digit is a warning: it is mandatory only for North American VINs.
- `vision` runs over every document's weak pages through a new `*` template segment
  (`${steps.parse.result.*.low_quality}`); each transcription starts with a `=== document page N ===` line.
- `source` is kept per vehicle, visit, line and extra (document + page), not per individual field.
- Form uploads: repeated parts become a list, and so does one file for an `array` property; up to 20 files.
- `max_parallel: 4` (LM Studio, 4 parallel slots), `timeout_s: 900`.
- The component and panel lists in `vehicle_service_history/taxonomy.py` are a starting point until the data dictionary
  sheet is read; canonical field names still need the "OEM Data Intelligence Report" sheet.

**Contract update (2026-11-25):** the output contract was realigned to the Vahan Service History report
template and the data dictionary's canonical names; it replaces the `events[]` block above. The extraction
step is now `visits`, the list is `service_visits[]`, and fields use dictionary names
(`repair_order_number`, `service_date`, `odometer_reading`, `dealer_name`, `total_invoice_amount`,
`operation_description`, `part_description`, ...) plus template-only fields (registration record,
ownership and finance, `discount_amount`, `action`, `body_panel`, `key_work` as up to three bullets).
New checks: `REGISTRATION_FORMAT` and `DATE_ORDER`. Every template field and its source or derivation:
[vahan-report-field-mapping.md](vahan-report-field-mapping.md).

To run it locally, the tool executor also needs `HUB_TOOL_RESULT_INLINE_MAX_BYTES=1048576` (a long history
exceeds the 64 KB default), and the calling role needs grants for `doc.parse` and
`vehicle.assemble_history` plus the `vision` alias in the tenant's `allowed_model_aliases`.

## Phase 4 — Validation on real documents

- Run 15–20 real invoices and job cards (clean PDF, DOCX, XLSX, scanned, photographed).
- Score field-level accuracy using `config/evals/`.
- Compare Qwen 3.5 9B with Gemma 3 12B by switching the alias; tune prompts.
- Record per-document timing to settle the timeout decision.

**Status (2026-11-25):** tooling ready (scoring in
`src/agent_hub/workflows/library/vehicle_service_history/evaluation.py`), runs pending (needs Phase 0 and the sample documents). Label each
case in `config/evals/vehicle-service-history.json`, save each workflow response as
`<responses>/<case id>.json`, then:

```bash
uv run agent-hub eval-extraction config/evals/vehicle-service-history.json responses/ report.json
```

The report gives accuracy per field and overall, visit recall and precision, and total, per-step and
per-document timings. Compare models by changing `model:` in `config/model_aliases.local.yaml`.

## Open decisions

1. **Embeddings:** in direct mode the knowledge/search features would also call Ollama (e.g.
   `nomic-embed-text`), which changes vector size and requires re-ingesting documents. Alternative: leave
   knowledge features out of the local setup for now.
2. **Long runs:** raise the 900 s workflow cap or switch to async invocation.

## Inputs needed

- Sheet 2, "Parameters - Data Dictionry", for brand-specific label variants.
- 15–20 real sample documents for Phase 4.

**Spreadsheet path and batched classification (2026-11-25):** a 21-visit DMS export (Audi.xlsx) could not
finish: the `visits` step had to write every visit and line (8k+ tokens) in one answer at about 18
tokens/s, past the output cap and the Hub's per-call timeout, and the 30,000-character input cut held only
about 9 of the 21 visits. Spreadsheet exports are now read by column with no model (`vehicle.read_table`,
`vehicle_service_history/table.py` and `columns.py`), and classification runs in small batches
(`vehicle.plan_classification`, `batches.py`) whose answers group lines by component. The workflow steps
are now `tables`, `parse`, `vision`, `visits`, `batches`, `classify`, `checks`. Details:
[vahan-report-field-mapping.md](vahan-report-field-mapping.md#how-documents-are-read).

**Update 2026-12-05:** the steps are now `tables`, `columns`, `maps`, `parse`, `vision`, `split`, `vehicle`,
`visits`, `batches`, `classify`, `repairs`, `repair`, `checks` ([HLD section 4](../hld/vehicle-service-history-hld.md)).
Text runs on gpt-oss-20b on vLLM (`config/model_aliases.vllm-gptoss.yaml`, since 2026-11-29); the `vision` alias
can have its own `base_url`, a small vision model in LM Studio on the Mac
(`config/model_aliases.gptoss-mac-vision.yaml`). The Ollama / Qwen choice above is history.

