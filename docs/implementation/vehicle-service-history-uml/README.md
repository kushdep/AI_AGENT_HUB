# Vehicle service history: behavioral UML

Mermaid sources for the behavior of the `vehicle-service-history` workflow. They were drawn from
`config/workflows/vehicle-service-history.yaml`, `src/agent_hub/workflows/runner.py`,
`src/agent_hub/store/format_profiles.py` and the [steps doc](../vehicle-service-history-steps.md).
The step IDs (S, T, C, E, A) follow the steps doc.

| File | Diagram | What it shows |
|---|---|---|
| [01-use-case.mmd](01-use-case.mmd) | Use case | Five actors: client app, tenant admin, text model (gpt-oss on vLLM), vision model (LM Studio on the Mac), backend. Splitting into visits needs no model; a file with two vehicles is rejected. «include» marks what is always part of a run; «extend» marks what happens only when the case arises (T4 column mapping, D3 vision re-read) |
| [02-activity-workflow.mmd](02-activity-workflow.mmd) | Activity | The YAML steps, their `if` / `for_each` guards, the spreadsheet / document fork, the `split` step (per section: profile, repeats or windows; tables read by code; `MULTIPLE_VEHICLES` stops the run), the `vehicle` step and the `when: always` steps. LLM steps are shaded |
| [03-activity-spreadsheet-path.mmd](03-activity-spreadsheet-path.mmd) | Activity | T1–T11 inside `vehicle.read_table`, including the T3 format match (≥ 0.8, hinted ≥ 0.6, unknown → T4 queue) |
| [04-sequence-invoke.mmd](04-sequence-invoke.mmd) | Sequence | One synchronous invoke across router, file store, runner, tool gateway, the text and vision models and MongoDB; `split` stops a two-vehicle file before any model call |
| [05-sequence-model-unload.mmd](05-sequence-model-unload.mmd) | Sequence | The 2026-11-25 failure (LM Studio, when it served every alias; today only `vision`): HTTP 400 "Model unloaded." is not retried, one failed batch fails `classify`, and `checks` still builds an output (roadmap phase 3) |
| [06-state-step-and-run.mmd](06-state-step-and-run.mmd) | State machine | `StepStatus` and `WorkflowStatus`. `waiting` / `running` are drawn for clarity only; the code records the end states |
| [07-state-format-profile.mmd](07-state-format-profile.mmd) | State machine | A T4 draft in `format_profiles`: pending → approved / rejected; a rejected draft becomes pending again when re-drafted |
| [08-state-field-evaluator.mmd](08-state-field-evaluator.mmd) | State machine | One field through E1–E9: ok / missing / invalid, the E7 Tier 1 decision, the E8 budget (6 records, 8 requests), and E9 accept or reject |

To render the diagrams to SVG locally, run:

```bash
npx -y @mermaid-js/mermaid-cli -i 02-activity-workflow.mmd -o 02-activity-workflow.svg
```

Keep these files in step with the steps doc when a step's flow changes.
