# Vehicle service history: speed plan

What we found while trying to cut the Audi.xlsx run time, what the tests showed, and the plan, in order.
State as of 2026-11-27. Nothing here is built yet; every number marked "estimate" still has to be measured.

## 1. The problem

- **Audi.xlsx takes about 4 minutes** (250 s on the 2026-11-27 live run). Reading the file and assembling
  the result take about a second; almost all the time is the **6 `classify` calls**, run one after another.
- One call ≈ 7 s reading the prompt (~1,200 tokens at ~160 tok/s) + ~24 s writing the answer (~435 tokens at
  ~18 tok/s). **The cost is the tokens the model writes.** (Estimate from the steps doc; not timed per call.)
- Reliability: when LM Studio unloads the model under memory pressure, one failed batch fails the whole run.

## 2. What the model is actually doing

For Audi, `classify` gets the lines that the wording rules (`rules.rule_label`, step C1) cannot label: 85 of
248 lines. Its job is **translation**: messy workshop text → one of ~30 fixed component labels. Service type,
settlement type and key work are already decided by code for 20 of 21 visits (T10, C2, C3).

## 3. What we tested

All tests ran offline from scripts in the scratchpad; the repo was not changed.

### 3.1 Embeddings on Audi.xlsx (harrier-oss-v1-0.6b)

Model: `harrier-oss-v1-0.6B-Q8_0.gguf`, served by LM Studio's bundled `llama-server` in embedding mode (LM
Studio itself types harrier as an LLM, so its `/v1/embeddings` refuses it). nomic-embed-text-v1.5 was not
tested.

| Finding | Number |
|---|---|
| Unlabelled lines | 85 lines, but only **34 unique texts** |
| Known components (leave-one-out on rule-labelled lines, instruct prefix) | 77% correct overall; **100% when the margin to the runner-up ≥ 0.06**, which covers 38 of 79 lines |
| The 34 unlabelled texts | only ~5 of the 13 most confident were right |

Why it failed on the leftovers: they are mostly **hardware and consumables** (NUT, BOLT, SCREW, BRACKET,
PASTE, GREASE, ADDITIVE), which have no class in the reference set; **fragments** from comma splitting
("PLUG WITH", "WATERTIGHT"); and a few real jobs whose components (tyres, wheels, body) had no Audi example.

### 3.2 Embeddings on maruti 2.xlsx

A visit-level export: 17 visits, 7 columns, no lines. Today the sheet is **skipped**: `columns.py` does not
know "JC Number", "JC Date" or "Bill Amount", so no visit key is found.

| Test | Result |
|---|---|
| Header → field (405 known spellings) | 5/7, but missed the two that matter: JC Number, Bill Amount (margins 0.008, 0.001) |
| Service type word → template value (instruct) | BODY REPAIR, RUNNING REPAIR, PMS2–PMS10 right; **FR1–FR3 wrong** (they are Free Service); CDS12 unknown |

### 3.3 The real brand files (`~/Documents/Projects/*`)

| File | What it is | Our reader today |
|---|---|---|
| Volkswagen.xlsx | flat table, 20 visits, 35 lines | read; matched `audi_dms_v1` at 0.88 (same DMS group) |
| KIA 2.xlsx | flat table, 12 visits | read, `kia_dms_v1` 0.94, 0 lines |
| Skoda.xlsx | flat table, 8 visits, 19 lines | unknown format (0.56) → T4 model call |
| FORD (1).xlsx | flat table, 33 visits, no lines | unknown format (0.38) |
| maruti 2.xlsx | flat table, 17 visits | skipped (unknown headers) |
| KIA 1.xlsx, Maruti.xlsx | report layout (key-value sections) | skipped: needs its own reader |
| BYD, Mahindra, Tata, Isuzu, Nissan, Renault, MG, Volvo (PDF) | text PDFs | document path (Docling + model) |
| TOYOTA.pdf (83 pages), Honda.docx, JLR.docx | images only | vision model only |

These files hold real customer names, phones and addresses: **never commit them**; anonymise before using
any as a test fixture.

### 3.4 The data dictionary workbook

It describes column headers (669 raw names → 42 canonical fields), not line contents. Useful for header
mapping (T4) and dropdown words (T10); not a reference set for line → component.

## 4. What we learnt

1. Embeddings work on **clean English** ("Body Repair", "Workshop Name") and fail on **codes and short
   forms** (JC, FR1, BOLT, PLUG WITH). Our data has many codes, so embeddings are not the first fix.
2. Most of the 4 minutes can go with **rules and duplicate removal**, no new model.
3. Qwen is good at expanding short forms (JC = job card), but should run **once per new term**, not on every
   upload. Its answers are kept and reused, like T4 format drafts.

## 5. The plan

Rules first, then remember what the model answered, then embeddings. Measure after each step.

### Step 0: Measure the baseline

- Time each step and each classify call for one Audi run (workflow `duration_ms`, LM Studio log).
- Done when: a table of step → seconds and calls → tokens in / out exists.

### Step 1: Audi quick wins (target: classify 6 calls → 1–2; estimate)

| # | Change | Where |
|---|---|---|
| 1a | Rule for hardware and consumables → no component: `nut, bolt, screw, bracket, clip, washer, paste, grease, lubricant, additive, sealant` | `rules.py` `_RULES` |
| 1b | Send each **unique** line text once (85 → 34) and copy the answer back to every line with that text | `batches.plan`, `assemble.labels_for` |
| 1c | Shorter answer: line number → label id only; no text the code already has | classify prompt and schema in `config/workflows/vehicle-service-history.yaml`, `labels_for` |
| 1d | Stop splitting upper-case part names at commas ("BUTT CONNECTOR, WATERTIGHT") | `table.py` (T8) |

Done when: Audi gives the same 21 visits and 248 lines, tests pass, and the run time is measured again.

### Step 2: maruti 2.xlsx and service codes

| # | Change | Where |
|---|---|---|
| 2a | Header spellings: `jc number`, `jc no`, `jc date`, `bill amount` | `columns.py` |
| 2b | Patterns in value maps: `^FR\d+$` → Free Service, `^PMS\d+$` → Regular Service, plus BODY REPAIR / RUNNING REPAIR | `formats.ValueMap` (new `patterns`), `table._apply_value_maps`, `formats/maruti_suzuki.yaml` |
| 2c | CDS12: meaning needed from the user | — |

Done when: maruti 2.xlsx reads 17 visits with service types and no model call.

### Step 3: Glossary of short forms

- `glossary.yaml` (common + per brand): JC → job card, R+R → remove and reinstall, REPL, CHK, FRT, RR, LH, RH,
  ASSY, BRK, FR1, PMS, …
- `expand(text, brand)` applied before rules, embeddings and the model: in `columns.normalise_header` for
  headers and `rules._description` for lines.
- **Qwen once per new term**: unknown terms of an upload go to one short Qwen call ("meaning, or unknown");
  answers are saved per tenant as *pending*, an admin approves, and approved terms are used without a model
  from then on. Same pattern as T4 drafts (`store/format_profiles.py`, `/v1/format-profiles`).

### Step 4: Label cache and review

- Every classify answer (line text → label) is saved per tenant as *pending*; approved ones are used directly
  on later uploads, so a repeat upload makes **0 classify calls**.
- Review API next to `/v1/format-profiles`.

### Step 5: Reliability (HLD roadmap phase 3)

- Treat "model unloaded", "failed to load model", "channel error" as transient; retry after 2, 5, 10, 20 s
  (`llm/errors.py`, `llm/client.py` `_execute`).
- Let one failed `for_each` item become `null` instead of failing the step (`workflows/runner.py`).

### Step 6: Embeddings again, after the glossary

- Re-run the Audi and Maruti tests on expanded text, with nomic and harrier side by side.
- Reference set: rule-labelled lines + anonymised lines from the brand files, with a "no component" class.
- Use only when the margin ≥ 0.06; below that, the model decides.
- Serving: set harrier's type to embedding in LM Studio, or use nomic; add an `embed` alias in
  `config/model_aliases.lmstudio.yaml`; tools need access to the model client's `embed()` (`tools/context.py`).

### Step 7: More brands

- Reader for report-layout exports (KIA 1, Maruti).
- Trim the format signatures against the real exports (VW, Kia, Skoda, Ford, Maruti).
- Code extractors for frequent PDF layouts (BYD, Mahindra, Tata, Nissan, Renault: steps D4 / D5a).

## 6. Open questions for the user

- What does Maruti's **CDS12** mean (and other brand codes we have not met yet)?
- Who approves glossary terms and cached labels: tenant admins, as for format drafts?
- Glossary and label cache per tenant or shared across tenants?
