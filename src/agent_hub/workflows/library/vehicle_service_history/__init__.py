"""Step logic for ``config/workflows/vehicle-service-history.yaml``.

- ``taxonomy``: the fixed classification lists the ``classify`` step's schema repeats.
- ``models``: the output contract returned to the report system.
- ``assemble``: merging per-document results and the review checks.
- ``columns`` and ``table``: reading DMS spreadsheet exports by column (``vehicle.read_table``).
- ``batches``: small classification batches (``vehicle.plan_classification``).
- ``normalise``, ``required``, ``checks``, ``repair``: the central evaluator (steps E1-E9): normalise, Tier 1
  fields, format / allowed values / cross-field / across-record checks, the repair decision, the model repair
  requests (``vehicle.plan_repairs``) and the re-check of their answers.
- ``tool``: the three native tools, including ``vehicle.assemble_history`` (the ``checks`` step).
- ``report_tools``: ``vehicle.save_history`` and ``vehicle.build_report``, the ``store`` and ``report`` steps.
- ``rulebook``: the SHMS Rulebook v1.1 engine (DP, DM and SC rules) the report is calculated with.
- ``report_pdf``: draws the report PDF from a stored snapshot (``/v1/service-history/reports``).
- ``evaluation``: field-level scoring for ``agent-hub eval-extraction`` (plan Phase 4).
"""
