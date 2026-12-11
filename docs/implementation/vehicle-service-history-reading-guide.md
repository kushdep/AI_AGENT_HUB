# Vehicle Service History: reading the code backwards from the report

Start with a report field you can see in the PDF and follow it back, step by step, to the document text it came
from. Each stop answers one question: **who set this value, and from what?** When a value is wrong, the first
stop where it is already wrong is the step to fix.

All paths are under `src/agent_hub/workflows/library/vehicle_service_history/` unless they say otherwise.

## The chain in one picture

```
PDF page  <-  report_pdf.py (_page1 … _page8)            how a value is printed
          <-  rulebook/metrics.py, score.py (DM-001…054)  how a number is calculated
          <-  rulebook/prepare.py (Event, event_key)      visits -> events (dedup, dates)
          <-  report_tools.build_report                   reads the vehicle + ALL its saved visits
          <-  store/service_history.py (save)             saved to MongoDB (vehicle upsert, visit upsert)
          <-  report_tools.save_history                   step "store"
          <-  tool.assemble_history -> assemble.py        step "checks": joins everything, normalises, checks
               ├─ classify answers  <- assemble.labels_for  step "classify" (LLM)
               │                      <- batches.py, rules.py  step "batches" (code: what classify is asked)
               ├─ repair answers    <- repair.py            step "repairs" (code: what to ask), "repair" (LLM)
               └─ visits + vehicle  <- pieces.regroup       steps "visits" / "vehicle" (LLM)
                                     <- split.py             step "split" (cuts the text into visits)
                                     <- documents.py / docling.py (+ vision)   steps "parse" / "vision"
          or (spreadsheets) <- table.py, columns.py, formats/*.yaml        step "tables" (code)
                               + mapping.py, only for unknown columns      steps "columns" (LLM) / "maps"
```

The workflow file `config/workflows/vehicle-service-history.yaml` lists the steps in this order (top to
bottom = forwards). The LLM prompts and output schemas are in it, next to each step.

## Stop 1: the PDF page (`report_pdf.py`)

| Report section | Function | Reads |
|---|---|---|
| 01 Vehicle Overview, Sale, Warranty & Plans | `_page1(veh, on)` | `report["vehicle"]`: the saved vehicle, frozen |
| 02 Service Summary | `_page2(mx)` | metrics DM-001…019 |
| 03 Timeline | `_page3(mx)` | DM-020 `timeline` rows |
| 04 Repair & Component, repeats, expenditure | `_page4(mx)` | DM-021…042 (register = DM-027, repeats = DM-032) |
| 05 Accident & Body | `_page5(mx)` | DM-043 `body_repair_events`, DM-044 `body_panels_by_view`, DM-046 |
| 06–07 Health Score, methodology | `_page6_7(mx, report)` | `score.py` DM-047…054 |
| 08 Data Notes | `_page8(report)` | `report["warnings"]` |

Question at this stop: *is the stored number right, but printed wrong?* (Example: "Bev" was a printing bug,
`_fuel`.)

## Stop 2: the calculation (`rulebook/metrics.py`, `score.py`, `rulebook.yaml`)

- `metrics.compute(p, cfg)` makes every DM-xxx result; search the file for `"DM-020"` etc.
- `interventions()` builds the component register (one row per visit and component; billing from the lines).
- `_event_row()` is one timeline row.
- `score.py` is the health score; its limits are in `rulebook/rulebook.yaml` (many still "not approved").

Question: *are the visits it was given right, and is the formula right?*

## Stop 3: visits -> events (`rulebook/prepare.py`)

- `prepare()` turns saved visits into `Event`s; `event_key()` decides when two visits are the same RO
  (dealer + RO; without an RO: dealer + date + km).
- `component_id()` / `component_label()` name a register row.

Question: *how many events did it make, and why?* (The 13 -> 23 duplicates: old visits saved with another
dealer had another key.)

## Stop 4: what is saved (`report_tools.py`, `src/agent_hub/store/service_history.py`)

- `build_report` reads the vehicle and **every** saved visit of that vehicle, from every earlier run.
- `save_history` -> `ServiceHistoryStore.save()` (store/service_history.py): the vehicle by VIN (else registration), each visit upserted
  by `event_key`. `fit()` drops values the DB schema does not allow and lists them in `dropped`.
- DB schema: `docs/implementation/service-history-db/schema.js` (run `generate_docs.py` after a change).

Check in MongoDB:
```bash
docker compose exec -T mongo mongosh --quiet service_history --eval 'db.service_visits.find({repair_order_number: "RO2602-00204328"}).forEach(printjson)'
```

Question: *does the saved visit already hold the wrong value?* If yes, go to Stop 5.

## Stop 5: joining and checking (`assemble.py`, step `checks`)

- `assemble()` / `combine()`: one `ServiceHistory` (models.py) from the tables, visits, vehicle, classify and
  repair answers.
- `_build_line()`: one line: normalised text and numbers, `billing_type`, and the classify labels
  (`component`, `action`, `body_panel`, `view`).
- `visit_rules()` (rules.py) decides service type and settlement before the model's answer is used.
- `review` items (`DATE_UNREADABLE`, `CLASSIFICATION_INVALID`, …) say what it changed or doubted.

Question: *was the value already wrong in the step's input, or did assemble change it?*

## Stop 6a: the classification (step `classify`, LLM)

- Step `batches` (`vehicle.plan_classification`, code) cuts the visits into small batches, one `classify`
  call each. A batch with no answer leaves its visits unclassified.
- `batches.py`: what the model sees: `visit_text()` writes each visit as numbered lines ("line 0 …").
- `rules.py`: `label_lines()` labels lines by their words before the model ("(labelled: Battery, Replaced)");
  `visit_rules()` sets the type and payer from the workshop's words (`SERVICE_WORDS`, `BILLING_WORDS`).
- The model's answer comes back as `components[].lines` numbers; `assemble.labels_for()` maps them back.
- Prompt and allowed values: the `classify` step in the workflow YAML.

Question: *did a code rule decide it (labelled), or the model? Did the model get the right line numbers?*

## Stop 6b: reading the visits and the vehicle (steps `vehicle`, `visits`, LLM)

- The prompts and the output schema for both are in the workflow YAML (`vehicle`, `visits`).
- `pieces.regroup()` joins the model's answers per document. Here the summary-table facts overwrite the model
  (`facts`), the workshop words become `hints`, false RO numbers are dropped (`_drop_false_ros`) and lines are
  cleaned (`_clean_lines`).

Question: *did the model read the field from its piece, and did regroup keep it?*

## Stop 6c: the repair (steps `repairs`, `repair`)

- `repairs` (`vehicle.plan_repairs`, code) assembles once and lists the fields that are unreadable, badly
  formatted, not allowed or missed (`repair.repair_requests`).
- `repair` (LLM) runs only when something was listed. `checks` keeps an answer only if it passes
  `repair.recheck`; an unanswered request keeps its review items (`REPAIR_UNANSWERED`).

Question: *did the repair answer change this value?*

## Stop 7: cutting the text into visits (`split.py`, step `split`)

- `split_sections()` -> `detect_document()` picks a format profile (`formats/*.yaml`, signature words), then
  `split_visits()` cuts by the summary table's RO numbers (`_summary`), a profile pattern or repeated labels.
- Each piece carries `key` (RO), `facts` (summary values) and its text: exactly what the `visits` model sees.

Question: *does each piece hold one whole visit and nothing of the next?*

## Stop 8: the document text (steps `parse`, `vision`; or `tables`)

- PDFs/Word: `src/agent_hub/tools/native/builtin/documents.py` (`doc.parse`) -> Docling
  (`src/agent_hub/documents/docling.py`) -> Markdown with `--- page N ---` markers. Scanned pages go to the
  vision model (`vision` step).
- Spreadsheets: `table.py` (`read_sheets`, `read_blocks`), `columns.py` (header words -> fields),
  `formats/*.yaml` (brand formats). Known columns are read by code only.
- Unknown format with unknown columns that hold data: `columns` (LLM) maps each one to a target, `maps`
  (`vehicle.apply_column_maps`, `mapping.py`) checks the answer, stores a draft format (admin review,
  `/v1/format-profiles`) and reads the sheet again. So a wrong spreadsheet value is a code bug, unless its
  column was mapped by the model.

Question: *is the value in the text at all, and in the right table cell?* (Citroën's VOC sits inside table
header cells, so the model often skips it.)

## How to trace one field (recipe)

1. Find the value in the report, and its section above (Stop 1).
2. Save the run's response: add `-o vsh-results/<case>.json` to the curl. It holds every step's result
   (`steps.split`, `steps.visits`, `steps.classify`, `steps.checks`, …).
3. Look for the value in each step, from `checks` back to `split`; the first step where it is wrong is the one
   to fix.
4. Spreadsheet or code-only steps can be re-run offline (`uv run python -c ...` on `read_sheets`,
   `split_sections`, `visit_rules`); LLM steps need a live run.

## Suggested order for your first read (about 2 hours)

| # | Read | Why |
|---|---|---|
| 1 | The workflow YAML, top to bottom (skim the prompts) | the whole pipeline and every LLM prompt |
| 2 | `models.py` | the output contract: every field name the rest uses |
| 3 | `report_pdf._page1`, `_page3`, `_page4` | what the customer sees |
| 4 | `rulebook/metrics.compute` (page 2–4 parts), `prepare.event_key` | how numbers are made |
| 5 | `report_tools.py`, `store/service_history.save` | what is saved, and why duplicates happen |
| 6 | `assemble._build_line`, `labels_for`, `rules.visit_rules`, `rules.label_lines` | where classes come from |
| 7 | `batches.visit_text`, the `classify` prompt | what the classify model sees |
| 8 | `pieces.regroup`, `split.split_visits`, `split._summary` | how visits are cut and joined |
| 9 | `table.read_sheets` / `read_blocks` (spreadsheets) | the no-LLM path |

Bring questions per stop ("why did X become Y at stop N?"): that is the fastest way to plan improvements
together.
