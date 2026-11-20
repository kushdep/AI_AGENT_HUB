# AI Agent Hub — Scenario Handbook

**Audience:** engineers and product owners who need a single map of *what happens* for every major request shape.  
**Sources of truth:** [HLD](../hld/HLD.md), [decision log](../hld/decision-log.md), [LLD index](../lld/README.md), [R2–R4 status](../implementation/r2-r4-status.md).  
**Status note:** This handbook describes *designed* behavior. Code for most paths exists; live stack acceptance (Postgres/Redis/chaos/capacity) is tracked in the status ledger and is not assumed complete here.

---

## 1. One rule for everything

Every product path converges on the same abstractions:

```text
Identity → Policy → Admit Run (or Tool Call) → Queue / Execute → Events → Audit
```

| Abstraction | Meaning |
|-------------|---------|
| **Principal** | Tenant + user + roles/scopes from gateway (or partner token) |
| **Run** | One execution of a versioned agent; queued on `hub:runs`; workers execute it |
| **Tool call** | Always through Policy → Tool Executor → Audit (agent-driven or direct API) |
| **Events** | Ordered per-run stream (`lifecycle`, deltas, tools, approvals, usage, errors) |

The API process never runs agents. Workers do. That is true for chat, jobs, events, schedules, and A2A.

---

## 2. Universal request pipeline

Applies before any agent or tool logic.

| Step | What happens | Failure / edge |
|------|----------------|----------------|
| 1. Ingress | Client API via gateway + AMS; partner paths (A2A/MCP/events) on separate listener | Bad token → `UNAUTHENTICATED` |
| 2. Identity | Service token verified; tenant/user/roles from headers → Principal | Bad headers → `IDENTITY_HEADERS_INVALID`; unknown tenant → `TENANT_NOT_PROVISIONED`; suspended → `TENANT_SUSPENDED` |
| 3. Authorize | Role → scopes (see `config/role_mapping.yaml`) | Missing scope → `FORBIDDEN` |
| 4. Validate | Body/schema, idempotency key rules | `VALIDATION_ERROR`; write tools without key → `IDEMPOTENCY_KEY_REQUIRED`; key reuse mismatch → `IDEMPOTENCY_KEY_REUSED` |
| 5. Admit | Quotas, concurrency, budgets | Over limit → `RATE_LIMITED` (or deferred claim for workers) |
| 6. Guard (input) | PII / injection / topic checks when configured | Block → run/tool fails with guard / content codes |
| 7. Execute | Worker graph or tool executor | See §§4–8 |
| 8. Guard (output) | Output checks before final answer | Block → failed / sanitized per guard policy |
| 9. Observe | Trace, metrics, audit, usage events | Always attempted; audit is append-only |

Tenant id is never taken from user body fields for authorization; it comes from identity context and is enforced with Postgres RLS.

---

## 3. Entry-point scenarios

### 3.1 Chat / sync stream (`POST /runs` + SSE)

| Scenario | Handling |
|----------|----------|
| Happy path | Admit → enqueue → SSE opens → worker runs graph → stream `assistant.delta` / tool events → `run.completed` |
| Client reconnect | Replay run events from last sequence number |
| Explicit `agent_id` | That agent version runs; **router is bypassed** |
| Target `hub-router` | L0 routing chooses domain agent / mode (see §5) |
| Session conflict | Active run already in session → `CONFLICT` (per API rules) |

### 3.2 Async job (`POST /jobs`)

| Scenario | Handling |
|----------|----------|
| Submit | 202 + `run_id`; same Run path as chat |
| Completion | Signed webhook `run.completed` / failure events with retry |
| Client follow-up | Poll `GET /runs/{id}` and/or consume webhooks |
| Cancel | Same cancel machine as chat (§8) |

### 3.3 Direct tool (`POST /tools/{name}/invoke`)

| Scenario | Handling |
|----------|----------|
| Short read tool | Sync result; same policy + audit as agent tools |
| Long tool | Becomes a job; client polls / webhook |
| Write / destructive | May require approval; idempotency key required |
| Schema invalid | Denied / `TOOL_ARGS_INVALID` (or API validation error) |
| Not granted / not offered | `FORBIDDEN` / tool policy deny |
| Tenant not configured (e.g. web.search off) | `TOOL_UNAVAILABLE` at call time |

### 3.4 Business event (Event Ingestor)

| Scenario | Handling |
|----------|----------|
| Matched trigger | Map payload → agent input → create run as **service principal** (not the human who registered the rule) |
| No matching rule | Event ignored / logged per receiver config |
| Write tool in triggered run | May pause for approval like any other run |
| Duplicate delivery | Idempotent create/start using persisted identities |

### 3.5 Scheduled (Scheduler)

| Scenario | Handling |
|----------|----------|
| Cron tick | Leader lock → create run as service principal |
| Leader failover | Another replica takes lease; misfire policy applies |
| Digest / notify | Run completes; optional webhook to business system |

### 3.6 Embed SDK

| Scenario | Handling |
|----------|----------|
| In-app chat | Same Run + SSE path through gateway; widget is a client of Hub API |

### 3.7 A2A (external agent → Hub agent)

| Scenario | Handling |
|----------|----------|
| Inbound task | Partner token → Protocol Gateway → create Run → stream task updates |
| Outbound | Hub may call external agents as a tool source (when enabled) |

### 3.8 MCP (external client → Hub tool)

| Scenario | Handling |
|----------|----------|
| Tool call | Partner auth → Policy → Tool Executor → Audit (no silent bypass of Hub governance) |

---

## 4. Agent graph scenarios

Platform agents live under `config/agents/`. Graph types: `chat`, `react`, `router`, `orchestrator`, `plan_execute`, `workflow`.

### 4.1 Plain chat (`general-assistant`)

| Scenario | Handling |
|----------|----------|
| Q&A, no tools | `chat` graph: model stream → answer |
| Multi-turn | Short-term memory via checkpoints; context window trimmed / compacted when over budget |
| Doesn’t know | Prompt instructs honesty; no tool fallback unless routed elsewhere |

### 4.2 ReAct specialist (`research-assistant`, `knowledge-assistant`, `crm-assistant`)

Loop: **agent → policy_gate → [approval] → execute_tools → agent → … → output_guard → finalize**.

| Scenario | Handling |
|----------|----------|
| Model needs tools | Emits tool calls (wire names `web__search`, etc.) |
| Tool allowed | Executor runs; result wrapped as untrusted `tool_result`, truncated to `tool_result_tokens` |
| Tool needs approval | Interrupt → `waiting_approval` → human decide → resume |
| Tool denied / not offered | Model sees structured deny (`NOT_PERMITTED`); loop may continue |
| Tool unavailable (no credential) | Failure payload `TOOL_UNAVAILABLE`; counts toward tool errors |
| Too many tools in one step | Extra calls truncated per `max_tool_calls_per_step` |
| Tool call budget exhausted | One last model call **without** tools; answer with what it has |
| Too many tool failures | After `max_tool_errors`, best-effort answer + warning |
| Parallel tools | Up to `max_parallel_tools` via Tool Gateway |
| Search then fetch | Typical research path: `web.search` → optional `web.fetch` / scrape → cite |

### 4.3 Router (`hub-router`)

| Scenario | Handling |
|----------|----------|
| Keyword / `client_app` rule hits | Route to that `agent_id` + declared `mode` |
| No rule | LLM classifier (`fast`) returns `{domain, mode, confidence}` |
| Confidence ≥ `min_confidence` and route exists | Spawn child / hand off to that agent |
| Low confidence / unknown domain | `fallback_agent_id` (usually `general-assistant`) |
| Explicit agent on client request | Router never runs |
| Mode `react` vs `plan_execute` | Classifier or rule picks mode; **only modes declared in routes are selectable** |

**Current config note:** `hub-router.yaml` routes are all `mode: react`. `research-planner` (`plan_execute`) exists but is not wired into router routes until you add a `plan_execute` route.

### 4.4 Orchestrator (`knowledge-orchestrator`, `crm-orchestrator`)

| Scenario | Handling |
|----------|----------|
| Capability match | Discover enabled specialists → fan-out as **child runs** |
| Parent while waiting | Status `waiting_children`; releases running slot; still counts toward depth |
| Partial child failure | Aggregate successes; report failures in summary |
| No specialists enabled | `AGENT_NOT_FOUND` / equivalent bounded error |
| Cancel parent | Cancel propagates down the child tree |
| Bounds | `max_depth`, `max_fanout`, token/cost budgets enforced on spawn |

### 4.5 Plan-and-Execute (`research-planner`)

| Scenario | Handling |
|----------|----------|
| Plan | Structured DAG of steps with assigned agent ids |
| Plan evaluator | Accept / revise within iteration + token caps |
| Execute | Steps as child runs respecting dependencies |
| Step failure / unexpected result | **Replan only then** (not every step); bounded `max_replans` |
| Optional after-step eval | If `evaluators.after_step: true` |
| Final evaluator | Pass → answer; fail → revise / re-orch within caps |
| Budget / depth exceeded | Run fails or stops with bounded autonomy error |

### 4.6 Workflow (pipeline / prompt chain / branches)

| Scenario | Handling |
|----------|----------|
| Sequential / chain | Spec-declared steps; deterministic given step outputs |
| Conditional branch | Edges choose next step from prior outputs |

---

## 5. Multi-agent hierarchy (end-to-end examples)

```text
L0 Router → L1 Orchestrator / Planner → L2 Specialists (child runs) → Fan-in → Final answer
```

| User intent (example) | Path |
|-----------------------|------|
| “Say hello” | Router → classifier → `general-assistant` |
| “Research X with citations” | Rule/classifier → `research-assistant` → `web.search` / fetch |
| “Find travel policy in our wiki” | → `knowledge-assistant` → `kb.search` (+ citations) |
| “Pipeline for account Acme” | → `crm-assistant` → CRM OpenAPI tools |
| “Our refund policy vs competitors” | Orchestrator → parallel `knowledge-assistant` + `research-assistant` → aggregate |
| Multi-step investigative plan | `plan_execute` planner → ordered/parallel children → eval / replan on failure |

Depth is capped (design: max hierarchy depth **3**). Each specialist bills to its own LiteLLM tenant×agent key.

---

## 6. Knowledge, web, and memory scenarios

### 6.1 Web tools (R1)

| Scenario | Handling |
|----------|----------|
| `web.search` | Provider from tenant settings; fallback chain; cache; cancel/deadline aware |
| Provider down | Try next candidate; if none → structured error to model |
| `web.fetch` / scrape / extract | Needs `web:fetch`; URL fetch risk separated from search scope |
| Admin search test | Forced provider + cache bypass; still requires grants |
| Disabled / no creds | `TOOL_UNAVAILABLE` |

### 6.2 Knowledge / RAG (R2)

| Scenario | Handling |
|----------|----------|
| Doc Q&A | Ingest → chunk → embed → `kb.search`; agent cites sources |
| SQL | `kb.sql_query` with read-only role, timeout, table allowlist |
| CRM | OpenAPI tools + CRM agents/fixtures |
| Cross-tenant vector hit | Blocked by tenant filters + RLS |

### 6.3 Memory (R3)

| Type | Scenario | Handling |
|------|----------|----------|
| Short-term | Multi-turn / crash | Checkpoints; resume |
| Compaction | Context over budget | Versioned summary in checkpoint |
| Semantic | “Remember that my region is APAC” | Extract/dedupe; user-scoped; never cross tenant |
| Episodic | Reuse past run outcomes | Recall into context within budget |
| Procedural | Agent proposes prompt change | Approval → **new agent version**; rollback supported |
| Delete | User requests deletion | Memory Service delete APIs honor scope |

---

## 7. Governance scenarios

### 7.1 Roles and scopes (default mapping)

| Hub role | Typical scopes |
|----------|----------------|
| `hub.user` | `runs:*`, `tools:read`, `web:search`, `web:fetch`, `kb:read`, `kb:sql`, `geo:read` |
| `hub.tool_invoker` | `tools:invoke` (tenant grants still required, e.g. `geo.*` / `hospital.*` for hospital-finder) |
| `hub.approver` | `approvals:decide` |
| `hub.admin` | tenant admin, audit, webhooks, grants |
| `hub.platform_admin` | platform admin |

Offered tools are fixed per **agent version**. Callable permission is still checked **every call**.

### 7.2 Approvals (HITL)

| Scenario | Handling |
|----------|----------|
| Write / destructive tool | Policy → `require_approval` → checkpoint → `approval.required` |
| Approve | Fresh policy check on final args → execute → continue |
| Edit then approve | Same, with edited args |
| Reject / expire | Tool result `NOT_APPROVED`; model continues or finalizes without that effect |
| Cancel while waiting | Approval cancelled; run → `cancelled` |

### 7.3 Autonomy levels

| Level | Behavior |
|-------|----------|
| `read_only` | Read tools only (research/knowledge defaults) |
| Higher levels | Write tools allowed subject to policy + approvals + bounds |

Bounded autonomy also enforces max steps, tool calls, fan-out, depth, replans, tokens, cost, timeouts.

---

## 8. Lifecycle, reliability, and recovery

### 8.1 Run state machine (core)

```text
queued → running → succeeded
                 → failed
                 → cancelled
                 → waiting_approval → queued (resume) | cancelled
                 → waiting_children → queued (children done) | cancelled
```

### 8.2 Scenario matrix

| Scenario | Handling |
|----------|----------|
| User cancel (queued / waiting) | Immediate `cancelled` |
| User cancel (running) | Cancel flag; worker stops between nodes / while streaming → `cancelled` |
| Parent cancel with children | Children cancelled; tree cleans up |
| Worker crash mid-run | Lease expires; reclaim; resume from checkpoint; attempts++ |
| Attempts exhausted | `failed` (e.g. `WORKER_LOST`) |
| Retryable infra blip | Re-queue with backoff |
| Non-retryable (validation, budget, guard, max steps) | `failed` immediately |
| Wall-clock / agent timeout | `failed` `RUN_TIMEOUT` |
| LiteLLM 5xx | Client retries then run retry policy |
| Model content filter | Non-retryable fail |
| Dependency down (PG/Redis/LiteLLM) | `DEPENDENCY_UNAVAILABLE` at edge; workers fail/retry per class |
| Duplicate queue delivery | Conditional status update / lease → idempotent no-op |
| SSE drop | Client reconnects; event replay from sequence |
| Webhook delivery fail | Dispatcher retries with signed payloads |

Checkpoints are retained so a cancelled or failed session can start a **new** run with history where product allows.

---

## 9. Failure and client-visible error catalog (cross-cutting)

Shared HTTP envelope: `{ "error": { "code", "message", "request_id", "details" } }`.

| Code (examples) | When |
|-----------------|------|
| `VALIDATION_ERROR` | Bad request body |
| `UNAUTHENTICATED` / `FORBIDDEN` | AuthZ |
| `TENANT_NOT_PROVISIONED` / `TENANT_SUSPENDED` | Tenancy |
| `RATE_LIMITED` | Quotas / concurrency |
| `CONFLICT` / `IDEMPOTENCY_KEY_*` | Duplicates / state |
| `RUN_NOT_FOUND` / `*_NOT_FOUND` | Missing or cross-tenant id (404) |
| `RUN_TIMEOUT` / `RUN_BUDGET_EXCEEDED` / `MAX_STEPS_EXCEEDED` | Bounds |
| `TOOL_UNAVAILABLE` / `TOOL_FORBIDDEN` / `TOOL_ARGS_INVALID` | Tools |
| `NOT_APPROVED` / `NOT_PERMITTED` | Policy / HITL (often inside tool messages to the model) |
| `INPUT_BLOCKED` / `OUTPUT_BLOCKED` / guard codes | Guardrails |
| `INTERNAL_ERROR` / `DEPENDENCY_UNAVAILABLE` | Platform |

Component LLDs add more codes; treat this table as the shared spine.

---

## 10. Observability scenarios

| Need | Handling |
|------|----------|
| “What did the agent do?” | Run event stream + audit (tools, approvals, admin) |
| “Correlate a support ticket” | `X-Request-Id` / `request_id` on run, tool call, audit, webhooks, LiteLLM metadata |
| “Did quality regress?” | Eval Service golden sets / gates (R4); router eval set rev 2 |
| “Is the tenant isolated?” | RLS + cross-tenant fuzz (R4 acceptance) |
| “Can we restore?” | Backup/restore drills; RPO ≤ 15m / RTO ≤ 2h targets (D-053) |

---

## 11. Platform agents quick reference

| Agent | Graph | Typical scenario |
|-------|-------|------------------|
| `hub-router` | `router` | Decide domain / mode |
| `general-assistant` | `chat` | Fallback chat, no tools |
| `research-assistant` | `react` | Web search & fetch |
| `knowledge-assistant` | `react` | `kb.search` / SQL with citations |
| `crm-assistant` | `react` | CRM tools |
| `knowledge-orchestrator` | `orchestrator` | Fan-out knowledge + research |
| `crm-orchestrator` | `orchestrator` | CRM multi-specialist |
| `research-planner` | `plan_execute` | Planned multi-step research |

---

## 12. Pattern coverage (41 selected)

Selected from the 85-item catalog ([HLD §8](../hld/HLD.md#8-agentic-patterns)):

- **Reasoning:** Tool Use, ReAct, Plan-and-Execute, Replanning (failure-only)
- **Multi-agent:** Hierarchical (3 levels)
- **Orchestration:** Sequential, Prompt Chaining, Routing, Conditional Branching, Parallelization, Fan-Out/Fan-In, Orchestrator-Workers, Evaluator-Optimizer
- **Memory / RAG:** Agentic RAG, short/long-term, episodic, semantic, procedural, compaction
- **Baseline:** HITL, guardrails, least privilege, sandbox, schema output, checkpoint/resume, retry, fallback, idempotency, circuit breaker, bounded autonomy, observability/evals
- **Integration:** Registry, discovery, plugins, adapters, model routing, MCP, A2A, async queue, workspace isolation

**Not in v1:** Reflection/Reflexion, Swarm/Handoff, Debate, Voting, Corrective/Adaptive RAG, Tree/Graph-of-Thoughts, etc.

---

## 13. How to use this handbook

1. Find the **entry point** (§3).
2. Find the **agent/graph** (§4) or **tool** (§6).
3. Check **governance** (§7) and **lifecycle** (§8) for pauses, cancels, and failures.
4. For design detail, open the linked LLD; for “is it accepted live?”, open the [status ledger](../implementation/r2-r4-status.md).

### Primary LLD map

| Topic | Doc |
|-------|-----|
| Identity / tenancy | [lld/r0/01](../lld/r0/01-identity-and-tenancy.md) |
| Runs / cancel / recovery | [lld/r0/03](../lld/r0/03-run-manager-and-queue.md) |
| Events / SSE | [lld/r0/04](../lld/r0/04-run-event-bus.md) |
| Policy | [lld/r1/11](../lld/r1/11-policy-engine.md) |
| Tool executor | [lld/r1/12](../lld/r1/12-tool-executor.md) |
| Approvals | [lld/r1/14](../lld/r1/14-approvals-hitl.md) |
| ReAct | [lld/r1/18](../lld/r1/18-react-agent-template.md) |
| Web search | [lld/r1/19](../lld/r1/19-web-search.md) |
| Router / children / plan | [lld/r2/33](../lld/r2/33-router.md), [32](../lld/r2/32-child-runs.md), [35](../lld/r2/35-plan-and-execute.md) |
| Knowledge / RAG | [lld/r2/36](../lld/r2/36-knowledge-service.md), [37](../lld/r2/37-retrievers-and-rag.md) |
| Memory / MCP / A2A / sandbox | [lld/r3/40+](../lld/r3/40-memory-service.md) |
