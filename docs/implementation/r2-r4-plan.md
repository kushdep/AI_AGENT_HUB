# R2 to R4 Implementation Plan: multi-agent, memory and interoperability, scale

**Status:** Implementation in progress; see [execution status](r2-r4-status.md). R2 component contracts are drafted and the technical proposals are recorded as D-038–D-047 in the [decision log](../hld/decision-log.md). R3/R4 contract drafts and substantial implementation are now present; verification and remaining delivery work are tracked milestone by milestone in the execution ledger. Durations are set after LLD estimation, as the [HLD roadmap](../hld/HLD.md#11-roadmap) requires.

**Inputs**
- [HLD](../hld/HLD.md) sections 5 (components), 8 (patterns, multi-agent structure, memory model) and 11 (roadmap and exit criteria).
- Decisions D-012 to D-021 (pattern selection), D-027 (second ingress), D-028 (LiteLLM key per tenant and agent), D-031 (document service).
- The [R1 plan](r1-plan.md) gap ledger (section 6), which hands items to R2 and R3.
- The open questions in the [LLD index](../lld/README.md#open-questions-collected-from-all-docs).

## 1. Scope by release

| Release | Theme | Components (HLD section 11) | Patterns enabled | Carried over from R1 |
|---------|-------|-----------------------------|------------------|----------------------|
| R2 | Multi-agent and knowledge | Agent Registry, Context Engine, Knowledge Service | #27 Hierarchical, #13 Routing, #14 Conditional Branching, #15 Parallelization, #16 Fan-Out / Fan-In, #18 Orchestrator-Workers, #5 Plan-and-Execute, #6 Replanning, #19 Evaluator-Optimizer, #42 Agentic RAG, #53 Compaction, #74 Bounded Autonomy, #77 Agent Registry, #78 Capability Discovery | `research.deep`, `skills.search`, `skills.read` |
| R3 | Memory, triggers and interoperability | Memory Service, Prompt Registry, Event Ingestor, Scheduler, Protocol Gateway, Embed SDK | #49 Long-Term, #50 Episodic, #51 Semantic, #52 Procedural Memory, #82 MCP, #83 A2A, #79 Plugins, #80 Adapters, #66 Sandboxed Execution | `web.browser` (needs the sandbox), `web.x_search` (needs a model-backed transport) |
| R4 | Scale and hardening | Eval Service | #76 Evaluation (regression gates), #85 Workspace Isolation | Integration and live tests beyond Brave |

**Exit criteria** (from the HLD, unchanged):
- **R2:** router accuracy measured on a golden set and above an agreed threshold; domain orchestrators fan out to parallel specialists and aggregate results; plan and final evaluators run within iteration and token caps; RAG answers over tenant documents, SQL and CRM APIs with citations.
- **R3:** semantic and episodic memory persist per scope and never cross tenants; procedural changes require human approval and can be rolled back; a business event and a cron schedule each trigger a run; an external agent calls a Hub agent over A2A and a Hub tool over MCP; code and browser tools run only inside the sandbox.
- **R4:** eval regression gates block changes that degrade quality; the capacity test meets the concurrent-run target; Kubernetes deployment with autoscaled API and workers; the tenant isolation model is enforced and penetration-tested.

## 2. Baseline snapshot before R2 (verified when the plan was drafted)

Current implementation and evidence are in the [execution ledger](r2-r4-status.md).

- **Graph types:** `chat` and `react` only, registered through the `agent_hub.graphs` entry-point group. `AgentBody.graph` is `Literal["chat", "react"]`, so every new graph type needs a spec change.
- **Agents:** two platform agents (`general-assistant`, `research-assistant`) loaded from `config/agents/*.yaml` by the CLI. Tenants can only enable, disable and rotate keys (`/admin/v1/tenants/{id}/agents/...`). There is no tenant-authored agent, no capability metadata and no discovery API.
- **Runs:** flat. No parent or child relationship, no shared budget across runs. Interrupt and resume already work for approvals, which is the mechanism child runs will reuse.
- **Context:** `select_window` trims history by an approximate token count. No summarization and no precise tokenizer.
- **Knowledge and memory:** none. Postgres ships with pgvector, but no vector tables exist. The Model Client has no embeddings call.
- **Processes:** `api`, `worker`, `tool-executor`, `webhook-dispatcher`, `migrate`. Migrations `0001_r0_initial` and `0002_r1`.
- **Unproven items:** the R0 plan lists RLS against real Postgres, the Alembic migrations, `AsyncPostgresSaver` checkpointing and the worker-kill chaos test as written but not verified. R1 milestone M25 (final checks) is still open. Multi-agent runs multiply every one of these risks, so they are closed first (milestone M26).

## 3. Proposed decisions (to confirm before the LLDs)

| # | Topic | Proposal | Why | Alternative rejected |
|---|-------|----------|-----|----------------------|
| P1 | How specialists run | Every L2 specialist call is a **child run**: its own `runs` row with `parent_run_id`, `root_run_id` and `depth`, queued on `hub:runs`, executed by any worker. The parent uses a new LLD 03 status `waiting_children` (same interrupt/checkpoint/resume mechanics as R1 `waiting_approval`) and resumes when its children finish | Keeps one execution path; each specialist bills to its own LiteLLM key (D-028); checkpoints, cancellation and crash recovery already work per run | In-process LangGraph subgraphs: cheaper per hop, but lose per-agent cost tracking, isolation and independent recovery |
| P2 | Where router, planner and evaluators run | As nodes inside the root run, on the `fast` alias, billed to the entry agent's key | They are not agents with tools; separate runs would add queue latency to every request | Separate router and evaluator agents |
| P3 | When the router runs | Only when the client targets the platform agent `hub-router`. An explicit `agent_id` always bypasses it | D-016 is rules first, and an explicit agent is the strongest rule | Router in front of every run |
| P4 | Spec format | Stay on `hub/v1` with additive optional sections (`capabilities`, `orchestrator`, `planner`, `evaluators`, `knowledge`, `bounds`). New graph types: `router`, `orchestrator`, `plan_execute`, `workflow`. Agentic RAG is a `react` agent with `kb.*` tools, not a separate graph | Existing specs keep parsing and hashing the same; RAG where the agent chooses the retriever is exactly ReAct with retrieval tools | `hub/v2` spec; a dedicated `rag` graph |
| P5 | Reflection (Plan-Act-Reflect-Repeat) | No separate Reflection pattern (the HLD excludes Reflection and Reflexion from v1). The loop is plan, execute, evaluate, then replan only on failure (D-013, D-014, D-017). Agents that want a check after every step set `evaluators.after_step: true`, which D-017 already allows | Gives the Plan-Act-Reflect shape where it pays off, without paying for a reflection call on every step by default | Reflection after every step for every agent (cost, latency) |
| P6 | Slots for waiting runs | Same rule as R0/R1 `waiting_approval` ([LLD 03](../lld/r0/03-run-manager-and-queue.md)): a parent in `waiting_children` does not hold a `max_concurrent_runs` slot (it still counts toward inflight depth); children do. Admission rejects a spawn that would exceed `bounds.max_fanout`, `bounds.max_depth` (3) or the root's remaining budget | Otherwise a tenant at its concurrency limit deadlocks: parents hold slots while their children wait in the queue. Extends open question 28's current design to the new status | Count waiting parents against running slots (deadlock risk) |
| P7 | Knowledge storage | Source files go to the existing document service (D-031) under Hub-owned records; chunks and embeddings live in Hub Postgres (pgvector) under RLS; embeddings go through LiteLLM with a new `embed` alias | No new storage system; the model gateway still owns all model traffic (D-002) | MinIO or a separate vector database in R2 (Qdrant stays the scale path) |
| P8 | Procedural memory activation | An approved procedural change publishes a **new agent version**; rollback re-enables the previous version | Agent versions stay immutable (D-011) and offered prompts stay stable (D-037) | Prompts that change under a running version |
| P9 | Identity of event and schedule runs | Each trigger and schedule runs as a tenant-created **service principal** with explicit roles and scopes, never as the human who created it | A cron job must not keep a user's permissions after that user leaves; actions stay attributable in the audit log | Inherit the creator's identity |
| P10 | Deployment target | Compose stays the development and first-production path; Kubernetes arrives in R4 as a Helm chart with KEDA autoscaling on stream lag | Matches D-006 and the HLD's tracked migration risk | Kubernetes in R2 |

## 4. LLDs to write

Numbering continues the existing scheme: R2 uses 30s, R3 40s, R4 50s. Shared docs 90 to 92 get amendments per release.

| Release | Doc | Covers |
|---------|-----|--------|
| R2 | `r2/30-agent-registry.md` | Tenant agent CRUD, versions, publish-time checks, `capabilities`, discovery API |
| R2 | `r2/31-context-engine.md` | Token counting, compaction with versioned summaries, task briefs for child runs |
| R2 | `r2/32-child-runs.md` | Spawn, fan-in resume, cancellation down the tree, budget rollup, bounds (P1, P6) |
| R2 | `r2/33-router.md` | Rules, LLM classifier `{domain, mode, confidence}`, fallback, golden set |
| R2 | `r2/34-orchestrator-and-workflows.md` | `orchestrator` (specialist selection, `Send` fan-out, aggregation) and `workflow` (pipeline, prompt chain, branches) |
| R2 | `r2/35-plan-and-execute.md` | Planner output schema, plan and final evaluators, step DAG execution, replanner, optional per-step evaluation (P5) |
| R2 | `r2/36-knowledge-service.md` | Collections, ingestion pipeline, chunking, embeddings, `knowledge-worker` process |
| R2 | `r2/37-retrievers-and-rag.md` | `kb.search`, `kb.sql_query`, CRM via OpenAPI tools, web via `web.*`, citation contract |
| R2 | `r2/38-research-and-skills.md` | `research.deep` as a child async run with receipts; skill catalog for `skills.search` and `skills.read` |
| R3 | `r3/40-memory-service.md` | Semantic and episodic memory, extraction, dedupe, retention, deletion on request, `recall` and `memorize` nodes |
| R3 | `r3/41-prompt-registry.md` | Prompt versions, procedural proposals through approvals, activation as a new agent version (P8) |
| R3 | `r3/42-partner-ingress.md` | Second listener (D-027): partner tokens, signed webhooks, rate limits, service principals (P9) |
| R3 | `r3/43-event-ingestor.md` | Receivers, trigger rules, input mapping, dedupe |
| R3 | `r3/44-scheduler.md` | Cron schedules, leader lock, misfire policy |
| R3 | `r3/45-mcp-server.md` | Hub tools exposed over MCP through the existing policy and audit path |
| R3 | `r3/46-a2a.md` | Agent cards from registry capabilities, task-to-run mapping, streaming; outbound A2A as a tool source |
| R3 | `r3/47-sandbox.md` | Runtime choice (Docker, gVisor or Firecracker), `code.exec`, `web.browser`, tenant MCP servers inside the sandbox |
| R3 | `r3/48-embed-sdk.md` | TypeScript client and widget over SSE through the gateway |
| R3 | `r3/49-plugins-and-adapters.md` | Entry-point groups for knowledge connectors, memory backends, guards and tool sources |
| R4 | `r4/50-eval-service.md` | Golden sets, LLM-as-judge, replay with recorded tool results, regression gates |
| R4 | `r4/51-capacity-and-scaling.md` | Load harness, fair per-tenant queueing, partitioning, Redis durability, Kafka trigger |
| R4 | `r4/52-kubernetes.md` | Helm chart, KEDA, disruption budgets, drain, network policies, secrets |
| R4 | `r4/53-isolation-hardening.md` | Workspace isolation, cross-tenant fuzzing, tenancy tier, key rotation, penetration test |
| R4 | `r4/54-operations.md` | Backups and restore drills, disaster recovery, runbooks, SLO alerts |

## 5. How a multi-agent run executes (R2)

Reuses the R0/R1 interrupt and resume path from [LLD 03](../lld/r0/03-run-manager-and-queue.md) and [HLD 6.5](../hld/HLD.md#65-human-approval): checkpoint in Postgres, release the running slot, XADD `kind=resume` on `hub:runs`, any worker continues. R2 adds a sibling status `waiting_children` next to `waiting_approval` (same slot and inflight rules: counts toward depth, not `max_concurrent_runs`). Child runs are ordinary `create_run` rows on the same `hub:runs` stream.

```mermaid
sequenceDiagram
  participant P as Parent worker
  participant RM as RunManager
  participant DB as Postgres
  participant Q as Redis hub runs
  participant C as Child worker
  P->>RM: spawn_child agent, brief, budget
  RM->>RM: check depth, fan-out, slots, root budget
  RM->>DB: insert child run queued
  RM->>Q: XADD start
  P->>DB: checkpoint parent graph
  P->>RM: running to waiting_children
  Note over RM: release lease and slot
  Q->>C: XREADGROUP deliver
  C->>C: claim, run specialist graph
  C->>RM: complete child with result and usage
  RM->>DB: roll usage to root
  alt last child finished
    RM->>RM: waiting_children to queued
    RM->>Q: XADD resume
    Q->>P: any worker claims parent
    P->>DB: load checkpoint, fan-in child results
  end
```

Cancelling a run cancels its whole subtree (propagate `hub:run:{id}:cancel` as in LLD 03). A failed child returns a failure result to the parent instead of failing the parent, so the replanner (plan mode) or the orchestrator can decide what to do. Child runs use `session_id = null` so they do not hit the R0 "one active run per session" rule on the parent's session.

## 6. Milestones

Each milestone ends with its unit tests green and ruff, mypy and import-linter passing. Numbering continues from R1 (M25). Each release follows the R1 process: LLDs first, then review, then code.

### R2: multi-agent and knowledge

| # | Milestone | Main contents | Exit tests |
|---|-----------|---------------|------------|
| M26 | Baseline before R2 | Close R1 M25. Testcontainers suite for RLS on every table, migrations 0001 and 0002, `AsyncPostgresSaver`, and the worker-kill chaos test; Compose smoke test against real LiteLLM | Every "written but not proven" item from the R0 and R1 plans passes against real Postgres and Redis |
| M27 | Migration `0003_r2` and spec additions | `runs.parent_run_id`, `root_run_id`, `depth`; status `waiting_children` in CHECK, state machine, unique active-session index and cancel paths; capability columns on `agents` / `agent_versions` (tenant rows already allowed); `kb_collections`, `kb_documents`, `kb_chunks`; additive spec sections (P4) | RLS on new tables; existing platform specs hash the same; one-active-per-session still holds for session-bound roots |
| M28 | Agent Registry | Tenant agent create, version, publish and archive; publish checks (graph registered, aliases allowed, tools resolvable, bounds sane); `GET /v1/agents?capability=` | Publishing an invalid spec fails with a field pointer; versions are immutable |
| M29 | Context Engine | Real tokenizer per alias; compaction node with a versioned summary in the checkpoint; task briefs for children | Context stays under budget over a long session; summary survives a crash |
| M30 | Child runs | `spawn_child`, fan-in resume, subtree cancel, usage rollup, bounds and admission (P1, P6); `child.started` and `child.completed` events on the parent stream | No deadlock at the tenant concurrency limit; a duplicate resume is ignored; cancel reaches grandchildren |
| M31 | `workflow` template | Sequential pipeline, prompt chain and conditional branches declared in the spec (#11, #12, #14) | Branch selection is deterministic given step outputs |
| M32 | `orchestrator` template | Specialist selection by capability, parallel fan-out to child runs, aggregation (#15, #16, #18) | Partial failure aggregates the successful results and reports the failed ones |
| M33 | `plan_execute` template | Planner with structured output (steps, dependencies, assigned agent), plan evaluator, DAG execution, replanner on failure or unexpected result only, final evaluator, optional per-step evaluation (#5, #6, #19, #74) | Evaluators stop at their iteration and token caps; the replan count is bounded |
| M34 | Router | `router` template and platform agent `hub-router`; rules, then classifier, then fallback; router golden set and accuracy metric (#13) | Accuracy above the agreed threshold on the golden set (R2 exit criterion) |
| M35 | Knowledge ingestion | Embeddings in the Model Client (`embed` alias); document upload through the document service; parse, chunk and embed in a new `knowledge-worker` process on `hub:ingest`; re-index and delete | Two-tenant isolation on vector search; deleting a document removes its chunks |
| M36 | Retrievers and Agentic RAG | `kb.search`; `kb.sql_query` (read-only role, statement timeout, table allowlist per tenant connection); CRM through OpenAPI tools; platform agent `knowledge-assistant` with a citation contract (#42) | Answers cite sources from documents, SQL and CRM (R2 exit criterion) |
| M37 | R1 carry-overs | `research.deep` as a child async run with receipts and a budget; skill catalog with `skills.search` and `skills.read` | A deep-research job respects its budget and can be cancelled |
| M38 | R2 deployment and exit checks | Compose `knowledge-worker` service; metrics per graph level (router, planner, evaluator, specialist); import-linter contracts for new packages; exit-criteria mapping | All four R2 exit criteria mapped to passing tests |

### R3: memory, triggers and interoperability

| # | Milestone | Main contents | Exit tests |
|---|-----------|---------------|------------|
| M39 | Migration `0004_r3` | Memory tables, prompt registry, triggers, schedules, partners, service principals, A2A tasks | RLS on every new table |
| M40 | Semantic memory | Post-run fact extraction on a cheap alias, dedupe, retention, user deletion API, filters by tenant and user (#51, #49) | Memory never crosses tenants or users (R3 exit criterion) |
| M41 | Episodic memory | Run outcomes per agent; `recall` and `memorize` nodes in the templates; few-shot examples injected through the Context Engine (#50) | Recall respects agent scope and the context budget |
| M42 | Prompt Registry and procedural memory | Agent proposes a change, a new approval kind routes it to an approver, approval publishes a new agent version, rollback (#52, P8) | Unapproved changes never reach a run; rollback restores the previous version |
| M43 | Partner ingress | Separate listener and network (D-027), per-partner tokens, signed webhook verification, rate limits, service principals (P9) | Gateway service tokens are rejected on this listener and partner tokens on the client listener |
| M44 | Event Ingestor | `event-ingestor` process; webhook receivers and Redis stream consumers; trigger rules with input mapping; dedupe by event id | One business event creates exactly one run (R3 exit criterion) |
| M45 | Scheduler | `scheduler` process; cron schedules; Redis leader lock; misfire policy | One tick creates one run with two scheduler replicas (R3 exit criterion) |
| M46 | MCP server | Hub tools exposed over MCP through the policy, approval and audit path (#82) | An external MCP client calls a Hub tool and the call is audited (R3 exit criterion) |
| M47 | A2A | Agent cards generated from registry capabilities; A2A tasks become runs with streamed updates; outbound A2A as a tool source (#83) | An external agent calls a Hub agent over A2A (R3 exit criterion) |
| M48 | Sandbox | Runtime chosen in LLD 47; `code.exec` and `web.browser`; tenant-registered MCP servers run inside it (#66) | Code and browser tools cannot run outside the sandbox; egress policy applies to every subresource (R3 exit criterion) |
| M49 | Plugins and adapters | Entry-point groups for knowledge connectors, memory backends, guards and tool sources (#79, #80); `web.x_search` if the model-backed transport is ready | A plugin registers without code changes in core packages |
| M50 | Embed SDK | TypeScript client (sessions, runs, events with `Last-Event-ID` reconnect, approvals) and a chat widget | Reconnect resumes from the last event without duplicates |
| M51 | R3 deployment and exit checks | Compose services `event-ingestor`, `scheduler`, `protocol-gateway`, sandbox runtime; exit-criteria mapping | All five R3 exit criteria mapped to passing tests |

### R4: scale and hardening

| # | Milestone | Main contents | Exit tests |
|---|-----------|---------------|------------|
| M52 | Eval Service | Langfuse datasets; golden sets per agent (the router set from M34 first); LLM-as-judge rubrics; replay with recorded tool results so evals need no live providers | Eval scores are reproducible across two runs of the same version |
| M53 | Regression gates | CI gate and a publish-time gate on agent versions | A version that drops below its baseline cannot be published (R4 exit criterion) |
| M54 | Capacity | Load harness with a fake LiteLLM and fake tools; fair per-tenant queueing (open question 27); partitioning for `runs`, `tool_calls` and audit (open question 41); Redis AOF and trimming; Kafka trigger decision | Meets the concurrent-run target with one noisy tenant present (R4 exit criterion) |
| M55 | Kubernetes | Helm chart; KEDA autoscaling on stream lag for workers and executors, HPA for api; disruption budgets; drain using the existing abandon-on-shutdown path; network policies mirroring the Compose networks | Rolling upgrade under load loses no runs (R4 exit criterion) |
| M56 | Isolation hardening | Per-tenant sandbox workspaces (#85); cross-tenant fuzz suite over every API and tool; optional dedicated-database tier (open question 21); key-encryption-key rotation drill; external penetration test | Penetration test findings closed or accepted (R4 exit criterion) |
| M57 | Operations | Backups and restore drills, disaster-recovery plan, runbooks, SLO alerts | Restore drill meets the agreed recovery targets |
| M58 | R4 exit checks | Exit-criteria mapping, README and HLD status updates | All four R4 exit criteria mapped to passing checks |

## 7. Dependencies and critical path

```mermaid
flowchart TB
  M26["M26 baseline"] --> M27["M27 schema"]
  M27 --> M28["M28 registry"]
  M27 --> M29["M29 context"]
  M28 --> M30["M30 child runs"]
  M29 --> M30
  M30 --> M31["M31 workflow"]
  M30 --> M32["M32 orchestrator"]
  M32 --> M33["M33 plan-execute"]
  M33 --> M34["M34 router"]
  M27 --> M35["M35 ingestion"]
  M35 --> M36["M36 RAG"]
  M30 --> M37["M37 research, skills"]
  M31 --> M38["M38 R2 exit"]
  M34 --> M38
  M36 --> M38
  M37 --> M38
  M38 --> R3["R3 memory, triggers, protocols, sandbox, SDK"]
  R3 --> R4["R4 evals, capacity, Kubernetes, hardening"]
```

- **Critical path in R2:** M26, M27, M28, M29, M30, M32, M33, M34. Child runs (M30) are the single primitive every multi-agent pattern depends on; Context Engine (M29) feeds them with task briefs.
- **Parallel tracks in R2:** knowledge (M35, M36) needs only M27; workflow (M31) and research/skills (M37) need M30 and can run beside the orchestrator path.
- **R3 tracks:** memory and prompts (M40 to M42) depend on R2's Context Engine and Agent Registry. Partner ingress (M43) unblocks the Event Ingestor, the MCP server and A2A. The sandbox (M48) can start as soon as the runtime is chosen and blocks `web.browser` and tenant MCP servers.
- **Pulled forward into R2:** the router golden set and the per-level cost metrics, so R4's eval gates and capacity work have data to start from.

## 8. Fit against R0 and R1 (will it land cleanly?)

**Verdict:** the plan fits the R0/R1 architecture if the touch points below are treated as required amendments to existing LLDs and code. It does not require a rewrite of the run queue, tool path, or graph registry.

### 8.1 What already fits

| Plan idea | R0/R1 anchor |
|-----------|--------------|
| Child runs on `hub:runs`, any worker claims | LLD 03 queue; HLD "one execution path" |
| Parent pauses, checkpoints, releases slot, resumes | Same path as `waiting_approval` (LLD 03, HLD 6.5, ReAct `interrupt`) |
| `session_id = null` for children | Partial unique index `runs_one_active_per_session` only applies when `session_id IS NOT NULL` |
| New graph types via entry points | `agent_hub.graphs` plugin group; only `AgentBody.graph` Literal needs widening |
| Tenant-authored agents | `agents.tenant_id` already nullable (NULL = platform); no separate tenant-agent table needed |
| Knowledge files in document service | D-031 / R1 artifacts path |
| R3 processes | Stubbed in LLD 00 (`event-ingestor`, `scheduler`, `protocol-gateway`) |
| KEDA on stream lag | Already sketched in LLD 92 |

### 8.2 Required R0/R1 amendments (must be in LLD 32 / shared 90)

1. **New run status `waiting_children`.** Today the CHECK, `RunStatus`, `TRANSITIONS`, `ACTIVE_STATUSES`, `runs_one_active_per_session`, cancel (`QUEUED` / `WAITING_APPROVAL` only), and webhook event map only know `waiting_approval`. All of those must gain the sibling status with the same slot rule (release running slot; keep inflight depth).
2. **Resume is approval-shaped today.** LLD 03 `resume` messages carry `approval_id`; `RunManager.resume_run` is approval-driven. Child completion needs a second resume trigger (for example `kind=resume` with `reason=children_done`) that does not require an approval row.
3. **LangGraph interrupt payload.** Approvals resume with decision maps. Orchestrator / plan-execute nodes need an interrupt that stores pending child ids and, on resume, loads child outputs from Postgres (not from the resume message alone).
4. **Principal on child runs.** `runs.principal` is snapshotted at create. Spawn must copy the root caller's identity (or a documented subset) so tool policy and audit still attribute the human or service principal; the LiteLLM key stays the child's agent key (D-028).
5. **Cross-run events.** LLD 04 publishes only to a run's own stream. `child.started` / `child.completed` on the **parent** stream need an explicit cross-publish helper (and SSE must treat `run.waiting_children` like `run.waiting_approval`: keep the stream open).
6. **Inflight depth under fan-out.** Parent in `waiting_children` plus N children are all inflight. A fan-out of 4 can exhaust `max_concurrent_runs + max_queued_runs` quickly. Bounds admission (P6) must reserve inflight for the planned children, not only running slots.
7. **HLD wording vs P1.** HLD 8.2 says orchestrators fan out with LangGraph `Send`. This plan uses child runs instead. That is deliberate (cost isolation, D-028) and must be recorded as a decision that updates the HLD diagram text.
8. **`knowledge-worker` process.** Not listed in D-024. Add it beside the R1 processes (or fold ingestion into `worker` / `tool-executor` before LLD 36 freezes).
9. **Nested waits.** A child may enter `waiting_approval` while its parent is in `waiting_children`. That is fine (separate runs). The parent graph itself should not need approval in the same step as a fan-out unless LLD 32 defines transitions between the two waiting states; default rule: router / orchestrator / planner agents are `read_only` or tool-less.

### 8.3 What does not fit without a product choice

| Gap | Options |
|-----|---------|
| Should SSE clients of the root see specialist token deltas? | (a) only parent events + child summaries; (b) multiplex child deltas onto the parent stream with `child_run_id` |
| May a session-bound root spawn session-bound children? | Plan forbids this (`session_id null`). Keep that unless product wants shared session history for specialists |
| Who authors the first domain orchestrators? | Open question 3; registry APIs can ship while authoring stays platform-only |

## 9. Risks specific to R2 to R4

| Risk | Release | Mitigation |
|------|---------|------------|
| Cost and latency multiply with depth (router, planner, evaluators, specialists) | R2 | `fast` alias for control nodes (P2); per-root budget enforced at spawn (P6); per-level latency and cost metrics from M38 |
| Concurrency deadlock between parents and children | R2 | Waiting parents release their slot (P6); covered by an M30 exit test |
| SQL retriever executes harmful or expensive queries | R2 | Read-only database role, statement timeout, table allowlist, row cap; `kb.sql_query` classified as `read` with its own scope |
| Memory leaks facts across users or tenants | R3 | Scope filters at the repository layer under RLS; tenancy suite extended to memory; deletion API |
| Event and schedule runs act with stale or excessive permissions | R3 | Service principals with explicit scopes (P9); audit records the principal |
| Sandbox escape from code or browser tools | R3 | Runtime choice in LLD 47; no credentials inside the sandbox; per-tenant workspaces in R4 |
| Eval gates are flaky and block every release | R4 | Replay with recorded tool results; thresholds with confidence intervals |

## 10. Open questions to answer before the LLDs

**Answered (2026-11-17, D-048–D-053)** — see `config/targets.yaml` and the decision log.
1. Router ≥ **0.85**; labels by **platform-engineering** (D-048).
2. First domains **knowledge** + **crm** (D-050).
4. SQL source **crm_readonly**; CRM OpenAPI fixture until real CRM import (D-050).
9. Sandbox default **gVisor runsc**; Kata optional (D-051).
12. Concurrent **20**, capacity concurrency **100**, success ≥ **99%**, p95 TTFT ≤ **5s** (D-049).
13. **No** dedicated DB tier in v1 (D-052). Recovery: RPO ≤ **15m**, RTO ≤ **2h** (D-053).

**Still open**
3. Can tenant admins author agents in R2, or only platform admins until the R4 eval gates exist?
5. Default `bounds` already coded (depth 3, fan-out 4, 64k tokens, $1); confirm or change.
6. Embedding model behind the `embed` alias, and whether it must run locally for some tenants.
7. Retention period and deletion SLA for semantic memory.
8. Who approves procedural changes: the tenant approver role or a dedicated role.
10. Embed SDK authentication: how a browser obtains a gateway-acceptable token without holding the service token.
11. Which external agents and partners are the first A2A and MCP consumers.
14. Penetration test provider and scope.

## 11. Documentation updates when this plan is approved

1. Decision log: P1 to P10 as D-038 onward, with options and rationale (including child runs instead of LangGraph `Send`, and `knowledge-worker` in the process list).
2. HLD: section 8.2 fan-out text updated for child runs; section 8.1 notes `evaluators.after_step` (P5); section 11 links this plan.
3. Existing LLDs amended when R2 starts: 03 (status + resume), 04 (waiting_children + cross-run child events), 00 / 92 (knowledge-worker), shared 90 (columns and CHECKs).
4. LLD index: R2, R3 and R4 sections with the docs in section 4 marked "Not started".
5. README: release table links this plan.
