# AI Agent Hub: High-Level Design

**Status:** approved (2026-11-15), updated with LLD round decisions (2026-11-16).
**Interactive version:** the HLD Canvas `agentic-ai-hub-hld.canvas.tsx` contains the same content with clickable diagrams.
**Decisions:** see [decision-log.md](decision-log.md).

A multi-customer agent platform built on LangGraph plus a custom runtime, with LiteLLM as the model gateway and Redis Streams for execution and events. It sits behind an API gateway that authorizes with AMS. It is a modular monolith on a shared Postgres database with row-level security. It is API-first, deployed with Docker Compose first, and ready for Kubernetes later.

---

## 1. Requirements captured

| Dimension | Decision | Design implication |
|-----------|----------|--------------------|
| Scope | Full AI Agent Hub platform | Control plane + execution plane; shared by dashboards, CRM and future apps |
| Models | LiteLLM for all model traffic | Hub holds no provider keys; one LiteLLM virtual key per tenant per agent for cost tracking and budgets |
| Client interfaces | REST + SSE, Embed SDK, Async jobs, Events, MCP / A2A | One Run abstraction behind all five entry points |
| Tenancy | External customers, strict isolation | Shared Postgres with `tenant_id` on every row, enforced by row-level security |
| Identity | API gateway authorizes with AMS and calls the Hub with a service token | Client APIs accept only gateway service tokens; A2A / MCP / events use a separate partner-token ingress |
| Message bus | Redis Streams | Run queue with consumer groups and per-run event streams |
| Knowledge | Docs, SQL, CRM / internal APIs, Web search | Knowledge Service with a pluggable connector interface |
| Interface | API only (UI later) | Everything API-first; admin UI deferred |
| Scale target | 100+ tenants, thousands of concurrent runs | Stateless API and workers; Compose first, Kubernetes path |
| Agent authoring | LangGraph + custom (OpenClaw ideas) | Graph templates + versioned agent specs; offered vs callable tools |

> **Deployment tension:** the first deployment is Docker Compose, but the target is 100+ tenants and thousands of concurrent runs. Every component is designed stateless or horizontally scalable so the move to Kubernetes needs no rewrite.

## 2. Key design decisions

- **One execution path.** Chat, async jobs, events and A2A calls all become a Run on a Redis Stream, executed by workers. The API layer never runs agents, so API and workers scale independently.
- **Ordered run event stream.** Every run publishes sequenced events (`lifecycle`, `assistant.delta`, `tool.started/completed`, `approval.required`, `usage`, `error`). Clients consume them via SSE, WebSocket, webhook or polling, and replay from a sequence number on reconnect.
- **Direct tool execution.** `tools.invoke` shares the policy, approval and audit path with agent tool calls. Short tools run synchronously; long ones become jobs.
- **Offered vs callable tools.** Tools offered to the model are fixed per agent version (stable prompts, caching). A policy check runs on every individual call.
- **Model access only via LiteLLM.** Each tenant and agent pair has its own LiteLLM virtual key, provisioned at onboarding. Budgets, rate limits, fallback and model-side guardrails are enforced at the gateway.
- **Tenant context everywhere.** `tenant_id` travels with every request, run, checkpoint, memory row, vector, audit row and Redis key prefix.
- **Registry-driven agents.** Agents are versioned specs: graph type, prompts, tools, model alias, limits, autonomy level. Custom graphs are registered by reference.
- **Pluggable adapters.** Identity context, knowledge connectors, tool sources, memory backends and vector stores sit behind interfaces.
- **Modular monolith.** One Python codebase deployed as separate processes: API, agent worker, tool executor, event ingestor, scheduler. Module boundaries allow later extraction into services.

## 3. System context

```mermaid
flowchart LR
  Dashboards --> Gateway
  CRM["Internal CRM"] --> Gateway
  EmbedSDK["Embed SDK in apps"] --> Gateway
  Gateway["API Gateway"] --> AMS["AMS access management"]
  Gateway -->|"service token + identity"| Hub["AI Agent Hub"]
  ExtAgents["External agents A2A / MCP"] -->|"partner token"| Hub
  Events["Business events"] -->|"signed webhook"| Hub
  Hub --> LiteLLM["LiteLLM gateway :4000"]
  LiteLLM --> Providers["Model providers: cloud and local"]
  Hub --> Knowledge["Knowledge sources: docs, SQL, CRM, web"]
  Hub --> ExtTools["External tools: MCP servers, APIs"]
```

Client APIs reach the Hub through the API gateway, which authorizes with AMS and calls the Hub with a service token. External agents (A2A / MCP) and business events use a separate ingress with partner tokens or signed webhooks. All model traffic leaves through LiteLLM.

## 4. Logical architecture

```mermaid
flowchart TB
  subgraph iface [Interface Layer]
    HubAPI["Hub API"]
    EmbedSDK2["Embed SDK"]
    JobsAPI["Async Jobs API"]
    ProtoGW["Protocol Gateway"]
    EventIngest["Event Ingestor"]
    Scheduler["Scheduler"]
  end
  subgraph gov [Security and Governance]
    IdAdapter["Identity Context Adapter"]
    Policy["Policy Engine"]
    Guard["Guardrails"]
    Approvals["Approvals Service"]
  end
  subgraph control [Control Plane]
    AgentReg["Agent Registry"]
    ToolReg["Tool and Skill Registry"]
    PromptReg["Prompt Registry"]
    TenantCfg["Tenant Config and Quotas"]
  end
  subgraph exec [Execution Plane]
    RunMgr["Run Manager"]
    Workers["Agent Workers"]
    ToolExec["Tool Executor"]
    EventBus["Run Event Bus"]
    Ckpt["Checkpointer"]
  end
  subgraph intel [Intelligence Services]
    ModelClient["Model Client"]
    LiteLLMGW["LiteLLM Gateway"]
    CtxEng["Context Engine"]
    Memory["Memory Service"]
    KnowSvc["Knowledge Service"]
  end
  subgraph obs [Observability and Evaluation]
    Tracing["Tracing and Metrics"]
    Evals["Eval Service"]
    Audit["Audit Log"]
  end
  iface --> gov --> RunMgr
  RunMgr --> Workers
  Workers --> control
  Workers --> intel
  Workers --> ToolExec
  Workers --> EventBus --> iface
  exec --> obs
```

Requests enter at the interface layer, pass security and governance, and become runs in the execution plane. Workers read the control plane and use the intelligence services.

## 5. Component catalog

27 components mapped to the 12 agentic building blocks.

| Component | Layer | Building block | Responsibility | Technology |
|-----------|-------|----------------|----------------|------------|
| Hub API | Interface | Hub API & UI | REST, SSE and WebSocket for sessions, runs, tools, approvals; reconnect and replay | FastAPI, Pydantic v2 |
| Embed SDK | Interface | Hub API & UI | Chat widget and client SDK for embedding agents inside dashboards and CRM | TypeScript SDK over SSE |
| Async Jobs API | Interface | Task & Job Manager | Submit, poll and cancel long-running runs; signed webhooks with retry | FastAPI + webhook dispatcher |
| Protocol Gateway | Interface | Agent Communication | Exposes Hub agents as A2A agents and Hub tools as an MCP server | MCP SDK, A2A protocol |
| Event Ingestor | Interface | Task & Job Manager | Consumes business events and maps them to agent triggers | Redis Streams consumers, webhook receivers |
| Scheduler | Interface | Task & Job Manager | Cron-based triggers that create runs (leader-locked) | Python scheduler + Redis lock |
| Identity Context Adapter | Security & Governance | Security & Guardrails | Verifies the gateway service token, reads forwarded user and tenant context, builds a principal; separate partner-token check for A2A / MCP / events | Service-token verification |
| Policy Engine | Security & Governance | Security & Guardrails | RBAC, scopes, tool grants, quotas; evaluated per request and per tool call | Custom, OPA-compatible later |
| Guardrails | Security & Governance | Security & Guardrails | Input and output checks: PII, prompt injection, topic limits, schema validation | LiteLLM guardrails + graph guard nodes |
| Approvals Service | Security & Governance | Security & Guardrails | Human-in-the-loop queue: approve, edit, reject; resumes paused runs | Postgres + LangGraph `interrupt()` |
| Agent Registry | Control Plane | Agent Registry | Versioned agent specs, graph references, autonomy limits, capability discovery | Postgres |
| Tool & Skill Registry | Control Plane | Tool Registry | ToolSpec catalog from native, MCP and OpenAPI sources plus on-demand skills | Postgres, MCP adapters |
| Prompt Registry | Control Plane | Prompt & Context | Versioned prompts and procedural-memory versions with rollback | Postgres |
| Tenant Config & Quotas | Control Plane | Security & Guardrails | Tenant settings, LiteLLM key mapping, concurrency and budget limits | Postgres |
| Run Manager | Execution Plane | Orchestrator / Runtime | Run admission, per-tenant concurrency, cancellation, lifecycle states | Python + Redis |
| Agent Workers | Execution Plane | Orchestrator / Runtime | LangGraph runtime: router, planner, domain orchestrators, specialists | LangGraph |
| Tool Executor | Execution Plane | Tool Registry | Sandboxed execution with timeouts, idempotency keys and circuit breakers | Worker pool + containers |
| Run Event Bus | Execution Plane | Agent Communication | Ordered per-run event streams with replay from a sequence number | Redis Streams |
| Checkpointer | Execution Plane | State & Checkpoint | Durable graph state for resume, approvals and crash recovery | langgraph-checkpoint-postgres |
| Model Client | Intelligence | Model Gateway | Maps model aliases to LiteLLM models, attaches the tenant-and-agent virtual key, structured output | langchain-openai to LiteLLM |
| LiteLLM Gateway | Intelligence | Model Gateway | Routing, fallback, budgets, spend tracking, model-side guardrails (existing) | LiteLLM proxy :4000 |
| Context Engine | Intelligence | Prompt & Context | Prompt assembly, token budgeting, summarization / compaction | Custom (pluggable) |
| Memory Service | Intelligence | Memory & Knowledge | Semantic, episodic and procedural memory with write and retention policies | Postgres + pgvector |
| Knowledge Service | Intelligence | Memory & Knowledge | Ingestion (parse, chunk, embed) and retrievers: vector, SQL, CRM API, web (reusing the R1 `web.*` tools through the tool gateway) | Existing document service, pgvector, connectors |
| Tracing & Metrics | Observability | Observability & Evaluation | Traces across API, run, graph node, tool and model call; service metrics | OpenTelemetry, Prometheus, Grafana |
| Eval Service | Observability | Observability & Evaluation | Golden sets, LLM-as-judge, router evals, regression gates | Langfuse (self-hosted) |
| Audit Log | Observability | Observability & Evaluation | Append-only record of tool calls, approvals and admin changes | Postgres (append-only) |

## 6. Main flows

All entry points converge on the same Run path. Dashed arrows are responses or asynchronous events.

### 6.1 Chat (sync stream)

```mermaid
sequenceDiagram
  participant C as Client
  participant G as APIGateway
  participant A as HubAPI
  participant P as AuthPolicy
  participant R as RunManager
  participant Q as RedisStreams
  participant W as AgentWorker
  participant L as LiteLLM
  participant T as ToolExecutor
  C->>G: POST /runs + token
  G->>G: authorize with AMS
  G->>A: service token + identity headers
  A->>P: verify identity, authorize
  A->>R: admit (quota, limits)
  R->>Q: enqueue run
  A-->>C: SSE opened (run_id, via gateway)
  Q->>W: deliver (consumer group)
  W->>L: model call (tenant-agent key)
  W->>T: tool call (policy-gated)
  W->>Q: publish events (seq)
  Q-->>A: read run events
  A-->>C: stream events
```

### 6.2 Async job

```mermaid
sequenceDiagram
  participant C as Client
  participant A as HubAPI
  participant R as RunManager
  participant Q as RedisStreams
  participant W as AgentWorker
  participant PG as Postgres
  participant H as Webhooks
  C->>A: POST /jobs
  A->>R: authorize + admit
  R->>Q: enqueue run
  A-->>C: 202 Accepted (run_id)
  Q->>W: deliver run
  W->>PG: checkpoint + result
  W->>H: run.completed
  H-->>C: signed webhook (retry)
  C->>A: GET /runs/{id} (optional poll)
```

### 6.3 Event-driven

```mermaid
sequenceDiagram
  participant B as BusinessSystem
  participant E as EventIngestor
  participant AR as AgentRegistry
  participant R as RunManager
  participant Q as RedisStreams
  participant W as AgentWorker
  participant AP as Approvals
  B->>E: event (lead.created)
  E->>AR: match trigger rule
  AR-->>E: agent + input mapping
  E->>R: create run (tenant)
  R->>Q: enqueue
  Q->>W: deliver
  W->>AP: write action needs approval
  W->>B: act via tool (after approval)
```

### 6.4 Scheduled

```mermaid
sequenceDiagram
  participant S as Scheduler
  participant R as RunManager
  participant Q as RedisStreams
  participant W as AgentWorker
  participant L as LiteLLM
  participant H as Webhooks
  S->>S: cron tick (leader lock)
  S->>R: create run
  R->>Q: enqueue
  Q->>W: deliver
  W->>L: model calls
  W->>H: deliver digest
```

### 6.5 Human approval

```mermaid
sequenceDiagram
  participant W as AgentWorker
  participant PG as Postgres
  participant Q as RedisStreams
  participant A as HubAPI
  participant U as Approver
  participant R as RunManager
  W->>W: interrupt() before write tool
  W->>PG: save checkpoint
  W->>Q: approval.required
  Q-->>A: event
  A->>U: notify (SSE / webhook)
  U->>A: approve, edit or reject
  A->>R: resume run
  R->>Q: enqueue resume
  Q->>W: any worker picks up
  W->>PG: load checkpoint, continue
```

### 6.6 Direct tool

```mermaid
sequenceDiagram
  participant C as Client
  participant A as HubAPI
  participant P as AuthPolicy
  participant AP as Approvals
  participant T as ToolExecutor
  participant X as TargetSystem
  participant AU as AuditLog
  C->>A: POST /tools/{name}/invoke
  A->>P: validate schema, scopes
  A->>AP: confirm (if required)
  A->>T: execute (idempotency key)
  T->>X: call API / MCP
  T->>AU: record call
  A-->>C: result or job id
```

### 6.7 Inbound A2A / MCP

```mermaid
sequenceDiagram
  participant X as ExternalAgent
  participant PG as ProtocolGateway
  participant P as AuthPolicy
  participant R as RunManager
  participant W as AgentWorker
  participant T as ToolExecutor
  X->>PG: A2A task / MCP call
  PG->>P: verify partner token
  PG->>R: A2A: create run
  R->>W: execute (via queue)
  W-->>PG: task updates
  PG->>T: MCP: invoke tool
  PG-->>X: result / stream
```

## 7. Data architecture

Hub data and LiteLLM data are kept in separate databases. Every Hub store is keyed or filtered by `tenant_id`.

| Store | Holds | Access pattern | Scale path |
|-------|-------|----------------|------------|
| Postgres (Hub) | Tenants, agent / tool / prompt registries, runs, approvals, audit, LangGraph checkpoints | Transactional; row-level security on `tenant_id` via a per-transaction session variable | Read replicas; time-partition runs and audit |
| pgvector | Semantic and episodic memory, document embeddings | Similarity search with tenant / user / agent filters | Move to a dedicated vector DB (e.g. Qdrant) if needed |
| Redis | Run queue, per-run event streams, cancel flags, rate limits, semantic cache | Streams with consumer groups; TTL keys | AOF persistence, Redis Cluster; Kafka evaluation trigger |
| Existing document service (external, optional) | Large tool outputs, fetch spills, audit exports (R1); uploaded documents later | Private uploads with Agent Hub's own key; every read authorized against a tenant-scoped Postgres record first ([D-031](decision-log.md)) | Owned and scaled by the document-service team |
| LiteLLM Postgres | Virtual keys, teams, budgets, spend | Owned and written by LiteLLM only | Separate lifecycle from the Hub |

## 8. Agentic patterns

### 8.1 Selected patterns (41 of the 85-item catalog)

- **Agent reasoning:** #1 Tool Use, #2 ReAct, #5 Plan-and-Execute, #6 Replanning (on failure only).
- **Multi-agent:** #27 Hierarchical Agents (3 levels).
- **Workflow and orchestration:** #11 Sequential Pipeline, #12 Prompt Chaining, #13 Routing (rules, then LLM), #14 Conditional Branching, #15 Parallelization, #16 Fan-Out / Fan-In, #18 Orchestrator-Workers (merged with supervisor), #19 Evaluator-Optimizer (plans + final answers).
- **Memory and retrieval:** #42 Agentic RAG, #48 Short-Term Memory, #49 Long-Term Memory, #50 Episodic Memory, #51 Semantic Memory, #52 Procedural Memory (human-approved), #53 Summarization / Compaction.
- **Required baseline on every agent:** #62 Human-in-the-Loop, #64 Guardrails, #65 Least-Privilege Tool Access, #66 Sandboxed Execution, #67 Schema-Constrained Output, #69 Checkpoint and Resume, #70 Retry with Backoff, #71 Fallback, #72 Idempotent Execution, #73 Circuit Breaker, #74 Bounded Autonomy, #76 Observability and Evaluation.
- **Integration:** #77 Agent Registry, #78 Capability Discovery, #79 Plugin Architecture, #80 Adapter, #81 Model Routing (via LiteLLM), #82 MCP Tool Integration, #83 A2A Interoperability, #84 Asynchronous Task Queue, #85 Workspace Isolation.
- **Optional step evaluation:** `evaluators.after_step` enables evaluation after each child wave; replanning remains failure-driven (D-042).
- **Not in v1:** Reflection, Reflexion, Supervisor-only, Swarm / Handoff, Debate, Voting, Blackboard, Contract-Net, Map-Reduce, Corrective RAG, Adaptive RAG, Query Decomposition, Tree / Graph of Thoughts, Saga.

### 8.2 Multi-agent structure

```mermaid
flowchart TB
  Req[Request] --> Router["L0 Hub Router: rules, then LLM classifier"]
  Router -->|"simple: ReAct"| Orch
  Router -->|complex| Planner["Planner: Plan-and-Execute mode"]
  Planner --> PlanEval["Plan Evaluator"]
  PlanEval -->|approved| Orch
  PlanEval -.->|revise| Planner
  Orch["L1 Domain Orchestrator: routes + fans out"] --> SpecA["L2 ReAct Specialist"]
  Orch --> SpecB["L2 RAG Specialist"]
  Orch --> Pipe["L2 Workflow: pipeline / prompt chain"]
  SpecA --> FanIn["Fan-in: aggregate"]
  SpecB --> FanIn
  Pipe --> FanIn
  FanIn -->|"step failed"| Replan["Replanner"]
  Replan -.->|"new plan"| Orch
  FanIn --> FinalEval["Final Evaluator"]
  FinalEval -->|pass| Resp[Response]
  FinalEval -.->|"revise, max N"| Orch
```

- **L0 Hub Router:** rules first (explicit `agent_id`, client app, intent hints), then an LLM classifier returning `{domain, mode, confidence}`. Simple requests go to ReAct mode, complex ones to Plan-and-Execute. Low confidence falls back to a general agent or a clarifying question.
- **L1 Domain Orchestrator:** one per domain (CRM, Analytics, Knowledge...). It merges the supervisor and orchestrator-workers roles: picks specialists, fans out independent subtasks as durable child runs on `hub:runs` (D-038), releases its execution slot while waiting, and aggregates results. Conditional edges handle branching.
- **L2 Specialists:** ReAct agents with scoped tools, Agentic RAG agents, or fixed workflows (sequential pipeline, prompt chain) registered as agents.
- **Plan-and-Execute mode:** the planner writes a structured plan (steps, dependencies, assigned agent). An evaluator checks it before execution. The replanner runs only when a step fails or returns something unexpected.
- **Bounded autonomy:** max hierarchy depth 3, max fan-out width, max replans, max evaluator iterations, token and cost budget per run. Configurable per tenant and per agent.

### 8.3 Memory model

Memory never crosses tenants. Every read is filtered by `tenant_id`, plus `user_id` or `agent_id` according to scope.

| Memory type | Scope | Store | Write policy |
|-------------|-------|-------|--------------|
| #48 Short-term | Session / thread | LangGraph checkpoints (Postgres) | Written at every graph step |
| #53 Compaction | Session | Versioned summary in checkpoint | When the context token budget is exceeded |
| #51 Semantic | Tenant + user | pgvector | Extracted facts; deduplicated; retention rules |
| #50 Episodic | Agent within tenant | pgvector + Postgres | Run outcomes after completion; reused as few-shot examples |
| #52 Procedural | Agent within tenant | Prompt Registry (versioned) | Agent proposes; human approves; rollback supported |
| #49 Long-term | Umbrella service | Memory Service | Extraction, dedupe, retention, deletion on request |
| #42 Agentic RAG | Tenant | Knowledge Service | Ingestion pipeline; agent chooses the retriever at runtime |

## 9. Non-functional design

**Scalability**
- Stateless API and worker replicas, scaled independently.
- Redis consumer groups distribute runs across workers.
- Per-tenant concurrency limits in the Run Manager.
- Compose `--scale` first; Kubernetes once past a single host.

**Reliability**
- Runs survive worker crashes via checkpoints and Redis re-delivery.
- Idempotency keys on every tool call.
- Circuit breakers on tools and connectors.
- Model failover handled by LiteLLM.

**Security**
- Identity from the API gateway (AMS-authorized); Policy Engine for authorization.
- Postgres row-level security on every tenant table.
- Scoped tool grants; secrets never placed in prompts.
- Sandbox for code and browser tools.
- PII guardrails and a full audit trail.

**Observability**
- OpenTelemetry traces: API, run, graph node, tool, LiteLLM call.
- Prometheus metrics with Grafana dashboards.
- Self-hosted Langfuse for traces and evals.
- Usage and cost events per tenant and per run.

## 10. Risks and open decisions

| Risk | Severity | Why it matters | Direction |
|------|----------|----------------|-----------|
| Tenant isolation (decided: shared + RLS) | High | A missing tenant filter would leak data across customers | RLS policies on every tenant table, tenant set per transaction, cross-tenant tests in CI |
| Compose vs large scale | High | A single host is a hard ceiling for thousands of concurrent runs | Define Kubernetes migration trigger and capacity tests |
| Gateway identity trust | Medium | The Hub relies on the user and tenant context forwarded with the gateway service token | Confirm service-token format; restrict client-API ingress to the gateway |
| Second ingress for A2A / MCP / events | Medium | These bypass the gateway, so the Hub authenticates partners itself | Per-partner service tokens, signed webhooks, rate limits, separate listener |
| Hierarchical cost and latency | Medium | 3 levels + 2 evaluators multiply model calls per request | Cheap models for router and evaluators; latency budgets per level |
| Router accuracy | Medium | A wrong domain or mode choice affects every step after it | Confidence threshold, fallback agent, router evals |
| Redis Streams durability | Medium | Queue and event loss under failure or memory pressure | AOF, retention, trimming; Kafka evaluation trigger |
| Sandbox technology | Medium | Code and browser tools run untrusted actions | Docker vs gVisor vs Firecracker |
| Key sprawl (tenant x agent) | Low | Hundreds of tenants times many agents means many LiteLLM keys | Automated provisioning and rotation; key cache in Model Client |
| Vector store at scale | Low | pgvector performance at high tenant and vector counts | Benchmark pgvector; Qdrant as the scale path |
| Tool policy ownership | Low | Hub registry and LiteLLM MCP gateway overlap | Hub owns policy; LiteLLM MCP as an upstream source |
| Procedural memory approvals | Low | Self-modifying instructions in a multi-customer system | Per-tenant approver role; test before activation |

## 11. Roadmap

Five releases, each ending in a usable increment. Every component and every selected pattern is assigned to exactly one release (evaluation starts as tracing in R0 and becomes regression gates in R4). Durations are set after LLD estimation.

| Release | Theme | Components | Patterns enabled |
|---------|-------|------------|------------------|
| R0 | Foundation | Hub API, Identity Context Adapter, Tenant Config & Quotas, Run Manager, Agent Workers, Run Event Bus, Checkpointer, Model Client, LiteLLM Gateway, Tracing & Metrics | #84, #69, #81, #71, #70, #48, #76 (tracing) |
| R1 | Tools and governed single agent | Policy Engine, Guardrails, Approvals Service, Tool & Skill Registry, Tool Executor, Audit Log, Async Jobs API; web tools `web.search`, `web.fetch`, Firecrawl and Tavily ([D-030](decision-log.md)) | #1, #2, #11, #12, #62, #64, #65, #67, #72, #73 |
| R2 | Multi-agent and knowledge | Agent Registry, Context Engine, Knowledge Service | #27, #13, #14, #15, #16, #18, #5, #6, #19, #42, #53, #74, #77, #78 |
| R3 | Memory, triggers and interoperability | Memory Service, Prompt Registry, Event Ingestor, Scheduler, Protocol Gateway, Embed SDK | #49, #50, #51, #52, #82, #83, #79, #80, #66 |
| R4 | Scale and hardening | Eval Service | #76 (evals), #85 |

### Exit criteria

- **R0:** a chat run streams end to end over SSE with gateway-verified tenant context; row-level security blocks cross-tenant reads in automated tests; killing a worker mid-run resumes from the last checkpoint on another worker; every run has a trace covering API, graph nodes and LiteLLM calls.
- **R1:** `GET /tools` and `POST /tools/{name}/invoke` work with schema validation and scopes; write tools pause for approval and resume correctly; every tool call, approval and admin change is in the audit log; async jobs deliver signed webhooks with retry; a ReAct agent searches and fetches the web through tenant-configured providers, with no document-service dependency unless artifacts are enabled.
- **R2:** router accuracy ≥ **0.85** on the platform-engineering golden set ([D-048](decision-log.md)); domain orchestrators fan out to parallel specialists and aggregate results; plan and final evaluators run within iteration and token caps; RAG answers over tenant documents, SQL (`crm_readonly`) and CRM APIs with citations ([D-050](decision-log.md)).
- **R3:** semantic and episodic memory persist per scope and never cross tenants; procedural changes require human approval and can be rolled back; a business event and a cron schedule each trigger a run; an external agent calls a Hub agent over A2A and a Hub tool over MCP; code and browser tools run only inside the sandbox (default runtime gVisor `runsc`, [D-051](decision-log.md)).
- **R4:** eval regression gates block changes that degrade quality; capacity gate: concurrency **100**, success ≥ **99%**, p95 TTFT ≤ **5s** ([D-049](decision-log.md)); Kubernetes deployment with autoscaled API and workers; shared Postgres + RLS only in v1 ([D-052](decision-log.md)); restore drills meet RPO ≤ **15m** / RTO ≤ **2h** ([D-053](decision-log.md)); penetration-tested.


### R2–R4 implementation tracking

The [implementation plan](../implementation/r2-r4-plan.md) records the release sequence. The [execution ledger](../implementation/r2-r4-status.md) separates implemented code, local tests and unverified release gates. The R2 slice does not imply R3 or R4 completion.
