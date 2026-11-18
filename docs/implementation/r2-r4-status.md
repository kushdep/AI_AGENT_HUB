# R2–R4 implementation ledger

Updated **2026-11-17, 01:50 IST** against the files in `/Users/anshulgupta/Desktop/Agentic_AI/agent-hub`.

**R2–R4 remains incomplete.** Substantial R2/R3/R4 source is present. Live database, capacity, sandbox escape, Kubernetes rollout and penetration acceptance are still open. No release exit is claimed.

“Implemented” describes code present on disk. “Partial” identifies missing implementation or verification. “Acceptance pending” requires execution against services or a production acceptance decision; a design document is not implementation evidence.

## Current verification

Checks below were rerun on 2026-11-17 at approximately 01:48 IST unless noted.

| Check | Result | Evidence / limitation |
|---|---|---|
| Python test suite | **611 passed, 4 skipped** | `.venv/bin/pytest -q --disable-warnings`; ~8 s |
| Failing Python test | **Closed** | R1 schema test asserts migration columns ⊆ metadata |
| SDK Node tests | **2 passed** (earlier) | `node --test sdk/test/client.test.ts` |
| Import boundaries | **5 contracts passed** | `.venv/bin/lint-imports` |
| Python typing | **Clean** | `.venv/bin/mypy src/agent_hub` |
| Ruff lint / format | **Clean** | `.venv/bin/ruff check|format --check` |
| Compose profiles | **Config validates** | `--profile r3 --profile sandbox --profile knowledge` |
| Router engineering replay | **5/5 score 1.0** | `eval-replay` on `config/evals/router.json` rev 2 (min_score 0.85); not live classifier accuracy |
| Database / deployment acceptance | **Not run** | No live Postgres/Redis/chaos/K8s/capacity acceptance |

## Progress in this continuation

| Item | Change |
|---|---|
| Verification blockers | Schema subset assertion, `kek-rotate` mypy, partition/backup lint, R4 migration format |
| M49 `web.x_search` | Native tool + xAI Responses client; disabled until tenant enable + credential |
| M51 Compose | Profiles `r3` / `sandbox` (event-ingestor, scheduler, protocol-gateway, sandbox-proxy) |
| M55 Kubernetes | Draft Helm chart in `deploy/k8s/` |
| M56/M57 ops tests | Partition SQL, KEK rewrap, PG URL parsing |
| **D-048–D-053 owner targets** | Locked in `config/targets.yaml`, decision log, HLD exit criteria, capacity/eval defaults, CRM agents/fixtures, `docs/operations/slo-and-recovery.md` |

## Owner targets (locked)

| ID | Decision |
|---|---|
| D-048 | Router ≥ **0.85**; labels by **platform-engineering** |
| D-049 | Concurrent **20**; capacity **100** / success ≥ **99%** / p95 TTFT ≤ **5s** |
| D-050 | First domains **knowledge + crm**; SQL `crm_readonly`; CRM OpenAPI fixture |
| D-051 | Sandbox default **gVisor `runsc`**; Kata optional |
| D-052 | **No** dedicated DB tier in v1 |
| D-053 | RPO ≤ **15 min**; RTO ≤ **2 h** |

Canonical file: [`config/targets.yaml`](../../config/targets.yaml).

## R2 milestones

| Milestone | Implementation present | Remaining work / acceptance |
|---|---|---|
| M26 — Baseline integration | Opt-in disposable-Postgres checks | Every-table RLS, real Redis, chaos, Compose/LiteLLM smoke |
| M27 — Schema/spec additions | `0003_r2` lineage, `waiting_children`, knowledge tables | Apply migration on real Postgres |
| M28 — Agent Registry | Tenant publish/archive/discovery | Live authoring acceptance |
| M29 — Context Engine | Tokenizer, compaction, child briefs | Long-session crash/recovery |
| M30 — Child runs | Admission, wait/resume, cancel, usage rollup | Multi-worker contention / kill recovery |
| M31 — Workflow graph | Dependency steps + branches | Tenant-authored workflow acceptance |
| M32 — Orchestrator | Fan-out + aggregation; knowledge + **crm** orchestrators | Live specialist fan-out |
| M33 — Plan/execute | DAG + bounded replan/eval | Live evaluator caps |
| M34 — Router | Rules/classifier; **threshold + label owner locked (D-048)**; rev-2 golden set | Live classifier measurement |
| M35 — Knowledge ingestion | Upload/chunk/embed worker | Live doc-service/pgvector |
| M36 — Retrievers/RAG | `kb.search`, `kb.sql_query`; **crm_readonly + CRM fixtures (D-050)** | Live SQL/CRM against real systems |
| M37 — Research/skills | `research.deep`, skills tools | Budget/cancel/recovery acceptance |
| M38 — Deployment/metrics | Knowledge-worker profile; role metrics | Full smoke + R2 exit mapping |

## R3 milestones

| Milestone | Implementation present | Remaining work / acceptance |
|---|---|---|
| M39 — R3 persistence | `0004_r3` | Execute migration + RLS verify |
| M40 — Semantic memory | Extract/dedupe/recall/delete | Vector similarity; live persistence |
| M41 — Episodic memory | Outcomes + hooks | Live worker/checkpoint |
| M42 — Procedural memory | Proposal → new version | E2E approval/rollback |
| M43 — Partner ingress | Separate listener | Isolation + network acceptance |
| M44 — Events | Triggers + consumer | Live recovery |
| M45 — Scheduler | Cron + leader lease | Live two-replica failover |
| M46 — MCP | Streamable HTTP MCP | External client acceptance |
| M47 — A2A | Cards/tasks/streaming | External-agent interoperability |
| M48 — Sandbox | Isolated tools; **default runtime `runsc` (D-051)** | Escape/egress + prod isolation |
| M49 — Plugins | Entry points; **`web.x_search` implemented** | Live xAI acceptance |
| M50 — Embed SDK | TS client + widget | TSC, a11y, gateway auth |
| M51 — R3 deployment/exit | CLI + Compose profiles | Prod overlays; R3 exit mapping |

## R4 milestones

| Milestone | Implementation present | Remaining work / acceptance |
|---|---|---|
| M52 — Eval Service | Replay/CLI/API; router set rev 2 | Negatives, Langfuse, judge |
| M53 — Regression gates | Publish-time gate | CI workflow + negative tests |
| M54 — Capacity/scaling | Fair delivery + driver; **SLO defaults from D-049** | Run gate against agreed stack; apply partition SQL |
| M55 — Kubernetes | Draft Helm/KEDA | Install + rolling-upgrade test |
| M56 — Isolation | Workspaces + KEK rewrap; **no dedicated DB (D-052)** | Fuzz, rewrap drill, pen test |
| M57 — Operations | Backup/restore CLI; **RPO/RTO doc (D-053)** | Real restore drill, alerts |
| M58 — Release exit | This ledger | Full acceptance + README/HLD exit claims |

## Reviewable source files (recent)

- [`config/targets.yaml`](../../config/targets.yaml), [`docs/operations/slo-and-recovery.md`](../operations/slo-and-recovery.md)
- CRM: [`config/agents/crm-assistant.yaml`](../../config/agents/crm-assistant.yaml), [`config/agents/crm-orchestrator.yaml`](../../config/agents/crm-orchestrator.yaml), [`config/fixtures/`](../../config/fixtures/)
- [`config/evals/router.json`](../../config/evals/router.json) rev 2, [`src/agent_hub/common/targets.py`](../../src/agent_hub/common/targets.py)
- xAI / Compose / Helm / ops tests as in prior continuation

## Remaining acceptance (still open)

Live migrations, chaos, capacity run on a real stack, sandbox escape, Helm rollout, restore drill, pen test. Product/ops still to decide: tenant agent authoring, embed model locality, memory retention SLA, procedural approver role, embed-SDK auth, first A2A/MCP partners, pen-test vendor.
