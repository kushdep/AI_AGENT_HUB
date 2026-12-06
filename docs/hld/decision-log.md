# Decision Log

Each entry records what was decided, the options considered, why, and the consequences. Decisions are numbered in the order they were made. A superseded decision keeps its entry and links to the decision that replaced it.

| ID | Date | Area | Decision |
|----|------|------|----------|
| D-001 | 2026-11-15 | Scope | Build a full AI Agent Hub platform |
| D-002 | 2026-11-15 | Models | LiteLLM for all model traffic |
| D-003 | 2026-11-15 | Framework | LangGraph plus custom runtime, inspired by OpenClaw |
| D-004 | 2026-11-15 | Interfaces | Five entry points: REST + SSE, embed SDK, async jobs, events, MCP / A2A |
| D-005 | 2026-11-15 | Tenancy | External customers; strict multi-tenancy |
| D-006 | 2026-11-15 | Deployment | Docker Compose first, Kubernetes-ready |
| D-007 | 2026-11-15 | Messaging | Redis Streams for queue and events |
| D-008 | 2026-11-15 | Knowledge | Docs, SQL, CRM / APIs, web search behind a pluggable connector layer |
| D-009 | 2026-11-15 | Interface | API only; admin UI later |
| D-010 | 2026-11-15 | Scale | Target 100+ tenants and thousands of concurrent runs |
| D-011 | 2026-11-15 | Authoring | Agents built with LangGraph plus custom code |
| D-012 | 2026-11-15 | Patterns | Multi-agent: hierarchical (3 levels) |
| D-013 | 2026-11-15 | Patterns | Router picks ReAct or Plan-and-Execute per request |
| D-014 | 2026-11-15 | Patterns | Replan only on failure or unexpected result |
| D-015 | 2026-11-15 | Patterns | Merge supervisor and orchestrator-workers into a domain orchestrator |
| D-016 | 2026-11-15 | Patterns | Routing: rules first, then LLM classifier |
| D-017 | 2026-11-15 | Patterns | Evaluator-Optimizer on plans and final answers, more per agent spec |
| D-018 | 2026-11-15 | Patterns | Retrieval: Agentic RAG |
| D-019 | 2026-11-15 | Patterns | Procedural memory: agent proposes, human approves |
| D-020 | 2026-11-15 | Patterns | Memory scopes: per user, per tenant, per agent |
| D-021 | 2026-11-15 | Patterns | Reliability and security baseline required on every agent |
| D-022 | 2026-11-15 | Data | Tenant isolation: shared Postgres with row-level security |
| D-023 | 2026-11-15 | Identity | Hub sits behind the API gateway, which authorizes with AMS |
| D-024 | 2026-11-15 | Code | Modular monolith |
| D-025 | 2026-11-15 | Process | LLD by release; Markdown source of truth plus Canvas overview |
| D-026 | 2026-11-16 | Identity | Gateway service token plus identity headers |
| D-027 | 2026-11-16 | Ingress | Only client APIs pass through the gateway |
| D-028 | 2026-11-16 | Models | One LiteLLM virtual key per tenant per agent |
| D-029 | 2026-11-16 | Repo | Code and docs live in `Agentic_AI/agent-hub` |
| D-030 | 2026-11-16 | Tools | R1 web tool suite, OpenClaw-compatible, pure-search providers only |
| D-031 | 2026-11-16 | Storage | Reuse the existing document service; no MinIO, MongoDB or GridFS in the Hub |
| D-032 | 2026-11-16 | Tools | Inline-first tool results (64 KB) with `TOOL_RESULT_TOO_LARGE` |
| D-033 | 2026-11-16 | Executor | Absolute deadlines, retry ownership and interruptible tools |
| D-034 | 2026-11-16 | Policy | Grant tokens bind the execution context and effect class |
| D-035 | 2026-11-16 | Executor | Executor-local cache scoped by tenant, user, credential and settings revision |
| D-036 | 2026-11-16 | Policy | Separate `web:search` and `web:fetch` scopes |
| D-037 | 2026-11-16 | Tools | Dotted names with `__` wire mapping; availability checked at call time |
| D-038 | 2026-11-17 | Runtime | Specialists are child runs (not LangGraph Send) |
| D-039 | 2026-11-17 | Runtime | Router/planner/evaluator run as control nodes on `fast` |
| D-040 | 2026-11-17 | Routing | Explicit agent_id bypasses the router |
| D-041 | 2026-11-17 | Specs | Additive hub/v1 sections; RAG via ReAct + kb tools |
| D-042 | 2026-11-17 | Patterns | Evaluate plans/finals; replan on failure only |
| D-043 | 2026-11-17 | Admission | waiting_children releases running slot |
| D-044 | 2026-11-17 | Knowledge | Doc service + pgvector + knowledge-worker |
| D-045 | 2026-11-17 | Memory | Procedural changes publish new agent versions |
| D-046 | 2026-11-17 | Identity | Events/schedules use service principals |
| D-047 | 2026-11-17 | Deploy | Compose first; Helm/KEDA in R4 |
| D-048 | 2026-11-17 | Evals | Router min score 0.85; platform-engineering labels |
| D-049 | 2026-11-17 | SLO | Concurrent 20 / capacity 100 / 99% / p95 TTFT 5s |
| D-050 | 2026-11-17 | Domains | First domains knowledge + CRM; crm_readonly SQL |
| D-051 | 2026-11-17 | Sandbox | Production default gVisor runsc; Kata optional |
| D-052 | 2026-11-17 | Tenancy | No dedicated DB tier in v1 |
| D-053 | 2026-11-17 | Recovery | RPO ≤ 15 min; RTO ≤ 2 h |
| D-056 | 2026-11-25 | Models | Optional direct backend for local models (LiteLLM stays the default) |
| D-057 | 2026-11-25 | Egress | Internal services (docling-serve) get their own pinned client |
| D-058 | 2026-12-05 | VSH | One vehicle per file (`MULTIPLE_VEHICLES`) |
| D-059 | 2026-12-05 | VSH | Visit starts without a format profile ("repeats") |
| D-060 | 2026-12-05 | Models | An alias may have its own endpoint (`base_url`): text and vision on different servers |

---

## D-001 Scope: full AI Agent Hub
- **Options:** a single shared AI service (chat + tools); a full Agent Hub platform; Hub as target with a single service first.
- **Decision:** a full Agent Hub platform (registry, runtime, tools, memory, governance), while still using LiteLLM.
- **Rationale:** many consumers (dashboards, CRM, future apps) and many agents need shared governance and reuse.
- **Consequences:** control plane and execution plane are designed from day one; the roadmap delivers it incrementally (R0 to R4).

## D-002 Models: LiteLLM for all model traffic
- **Options:** local models only; cloud only via LiteLLM; hybrid behind LiteLLM.
- **Decision:** all model calls go through LiteLLM.
- **Rationale:** routing, fallback, budgets, spend tracking and guardrails already exist there; provider keys stay out of the Hub.
- **Consequences:** the Hub's Model Client is thin; provider changes are LiteLLM configuration. See D-028 for keys.

## D-003 Framework: LangGraph plus custom
- **Options:** LangGraph; OpenAI Agents SDK; Google ADK; fully custom.
- **Decision:** LangGraph for graphs, state and checkpoints; custom code for the run lifecycle, tool registry, policy and events, borrowing ideas from OpenClaw (offered vs callable tools, direct `tools.invoke`, sequenced run events, pluggable context engine).
- **Rationale:** LangGraph covers durable state and human-in-the-loop well; platform concerns need custom control.
- **Consequences:** graph templates live in `agent_hub.graphs`; the runtime around them is ours.

## D-004 Interfaces: five entry points
- **Options considered:** any subset of REST + SSE, async jobs, events, embed SDK, MCP / A2A.
- **Decision:** all five.
- **Rationale:** dashboards need streaming chat, back-office jobs need async, CRM needs event triggers, apps need embedding, other agents need interoperability.
- **Consequences:** a single Run abstraction behind every entry point ("one execution path").

## D-005 Tenancy: strict multi-tenancy for external customers
- **Options:** single organization; multiple business units; external customers.
- **Decision:** external customers with strict isolation.
- **Consequences:** `tenant_id` on every record and key; isolation mechanism decided in D-022.

## D-006 Deployment: Docker Compose first
- **Options:** Compose on one host; Kubernetes on-prem; Kubernetes / managed cloud.
- **Decision:** Docker Compose first.
- **Consequences:** conflicts with D-010; every component must be stateless or horizontally scalable, and the Kubernetes migration trigger is tracked as a high risk.

## D-007 Messaging: Redis Streams
- **Options:** Redis Streams; RabbitMQ; Kafka; NATS JetStream.
- **Decision:** Redis Streams.
- **Rationale:** simplest to operate on Compose; consumer groups give at-least-once delivery.
- **Consequences:** AOF persistence and trimming policies required; Kafka is the escalation path (tracked risk).

## D-008 Knowledge sources
- **Decision:** documents, SQL / warehouses, CRM and internal REST APIs, web search, behind a pluggable connector layer (Knowledge Service, R2).

## D-009 Interface: API only
- **Decision:** API only for now; admin UI later.
- **Consequences:** every admin operation needs an API (tenants, agents, grants, approvals).

## D-010 Scale target: large
- **Decision:** 100+ tenants and thousands of concurrent runs.
- **Consequences:** per-tenant admission control, stateless processes, partitioned tables, capacity tests in R4.

## D-011 Authoring: LangGraph plus custom code
- **Options:** code only; code plus declarative specs; low-code builder.
- **Decision:** LangGraph graphs plus custom code; agents are configured by versioned specs that reference graph templates.

## D-012 to D-021 Pattern selection
- **D-012 Multi-agent structure:** hierarchical, three levels (router, domain orchestrators, specialists). Rejected: supervisor-only, handoff / swarm, mixed.
- **D-013 ReAct vs Plan-and-Execute:** the router chooses per request (simple goes to ReAct, complex to Plan-and-Execute). Rejected: hybrid-always, per-agent fixed.
- **D-014 Replanning:** only when a step fails or returns something unexpected. Rejected: after every step (cost), never (brittle).
- **D-015 Orchestration roles:** supervisor and orchestrator-workers merged into one domain orchestrator role.
- **D-016 Routing:** rules first (explicit agent, client app, intent hints), then an LLM classifier.
- **D-017 Evaluator-Optimizer:** on by default for plans and final answers; agent specs can add more checkpoints.
- **D-018 Retrieval:** Agentic RAG (#42). Corrective / Adaptive RAG and query decomposition deferred.
- **D-019 Procedural memory:** the agent proposes changes; a human approves before activation; rollback supported.
- **D-020 Memory scopes:** user, tenant, and agent-within-tenant; short-term memory is per session.
- **D-021 Baseline:** human-in-the-loop, guardrails, least privilege, sandboxing, schema-constrained output, checkpoint / resume, retry, fallback, circuit breaker, idempotency, bounded autonomy, observability are required platform features.

## D-022 Tenant isolation: shared Postgres with row-level security
- **Options:** shared database with RLS; schema per tenant; database per tenant; tiered.
- **Decision:** shared Postgres, `tenant_id` on every tenant table, enforced by RLS.
- **Rationale:** scales to hundreds of tenants with one migration path; RLS fails closed when the tenant variable is missing.
- **Consequences:** every transaction sets `app.tenant_id`; tables use `FORCE ROW LEVEL SECURITY`; cross-tenant tests in CI; LangGraph checkpoint tables (which have no `tenant_id`) are isolated by schema, role and thread-id prefix (see [LLD 01](../lld/r0/01-identity-and-tenancy.md)).

## D-023 Identity: behind the API gateway
- **Options:** JWT via JWKS; token introspection; pluggable adapter.
- **Decision:** the Hub is only called after the API gateway has authorized the request with AMS.
- **Consequences:** the Hub does not talk to AMS directly; it trusts the gateway (see D-026).

## D-024 Code structure: modular monolith
- **Options:** modular monolith; microservices from day one; monolith core plus separate services.
- **Decision:** one Python codebase deployed as separate processes (api, worker, tool-executor, webhook-dispatcher in R0/R1; event-ingestor, scheduler later).
- **Consequences:** strict module dependency rules (see [LLD 00](../lld/00-overview.md)) so modules can be extracted later.

## D-025 LLD process and format
- **Decision:** write the LLD by release (R0 and R1 first). Each component doc covers API contracts, data model, sequence diagrams with failure paths, module and interface design, LangGraph state, and config formats. Markdown in `docs/lld/` is the source of truth; a Canvas gives an overview.

## D-026 Identity: gateway service token plus identity headers
- **Options:** gateway-signed JWT with claims; plain headers trusted by network; forwarded AMS token; service token identifying the gateway plus identity headers.
- **Decision:** the gateway sends `Authorization: Bearer <service token>` identifying itself, and the end-user context in headers: `X-Tenant-Id`, `X-User-Id`, `X-Roles`, `X-Request-Id`.
- **Rationale:** matches how the existing gateway works.
- **Consequences:** the Hub trusts the headers only after the service token verifies; the gateway must strip these headers from inbound client requests; client-API ingress is restricted to the gateway network. Verifier is pluggable (shared secret or JWKS).

## D-027 Ingress: only client APIs through the gateway
- **Decision:** client APIs (chat, tools, jobs, approvals) pass through the gateway. Inbound A2A / MCP and business events use a separate Hub listener.
- **Consequences:** the Hub authenticates partners itself (per-partner tokens, signed webhooks) on a separate network listener, designed in R3 and stubbed in R0.

## D-028 LiteLLM keys: one virtual key per tenant per agent
- **Options:** one key per tenant; one Hub key with metadata; one key per tenant per agent.
- **Decision:** one LiteLLM team per tenant and one virtual key per (tenant, agent).
- **Rationale:** finest cost tracking and budget control, enforced by LiteLLM.
- **Consequences:** automated provisioning at agent enablement, rotation, encrypted storage, and an in-process key cache in the Model Client (key sprawl tracked as a low risk).

## D-029 Repository location
- **Decision:** `/Users/anshulgupta/Desktop/Agentic_AI/agent-hub` holds docs now and code later.

## D-030 Tools: R1 web tool suite
- **Options:** generic search only; the full OpenClaw tool suite (search, fetch, provider tools, X search, browser, deep research, skills); a web subset in R1 with the rest later.
- **Decision:** R1 ships six native tools: `web.search`, `web.fetch`, `web.firecrawl_search`, `web.firecrawl_scrape`, `web.tavily_search`, `web.tavily_extract`. Parity with OpenClaw is "compatible": same arguments, output branches, fallback rules and limits, verified with hand-written fixtures. Search providers are pure-search APIs only (Brave first, then MiniMax, Kimi, Firecrawl, Exa, Tavily, Parallel, DeepSeek, SearXNG; DuckDuckGo as explicit opt-in).
- **Rationale:** these tools need only the R1 tool path; model-backed and hosted search need governance and accounting the Model Client does not have yet; browser and code tools need the R3 sandbox.
- **Consequences:** `web.x_search`, `web.browser`, `research.deep`, `skills.search` and `skills.read` get executor hooks and gap entries only; model-backed, hosted, Codex, ClawRouter and Ollama search are deferred; differences from OpenClaw are listed in [LLD 19](../lld/r1/19-web-search.md) and [LLD 20](../lld/r1/20-web-retrieval.md). Plan: [r1-plan](../implementation/r1-plan.md).

## D-031 Storage: reuse the existing document service
- **Options:** run MinIO in the Hub Compose stack; MongoDB / GridFS; reuse the existing FITSIB document service; Postgres only.
- **Decision:** durable files (large tool results, `web.fetch` spills, audit exports) go to the existing document service, with Agent Hub's own API key, `visibility=private` and Hub-owned categories. Postgres keeps every authorization record (`tool_artifacts`, `audit_exports`). The integration is optional and off by default. OpenAPI import documents move into Postgres.
- **Rationale:** no new storage system to operate; the service already serves AMS and the main backend. Its contract was read from their clients (`/internal/documents` upload, metadata, signed link, delete).
- **Consequences:** the service has no tenant field, no range reads, no list endpoint and no retention, so the Hub enforces tenancy, slices bytes itself, runs its own retention sweeper, and accepts that a crash between upload and commit can leave an unreachable private file (raised with the service owners). The external WORM audit anchor is deferred. Supersedes the MinIO rows of the HLD data architecture.

## D-032 Tools: inline-first results
- **Decision:** tool results are stored in `tool_calls.result` up to 64 KB of serialized UTF-8 JSON. Larger results fail with `TOOL_RESULT_TOO_LARGE` unless artifacts are enabled. Web tools budget their own output so ordinary calls always fit.
- **Rationale:** the first R1 slice must not depend on file storage, and an unusable reference is worse than a clear error.
- **Consequences:** new error codes `TOOL_RESULT_TOO_LARGE` and `TOOL_STORAGE_UNAVAILABLE`; per-source budgets in the web tools.

## D-033 Executor: deadlines, retry ownership, interruptible tools
- **Decision:** every tool call has an absolute deadline set at creation that queue wait consumes. Native tools may declare `retry_owner: tool` (the executor then never retries) and `interruptible: true` (running calls can be cancelled across processes). Shutdown or lease loss abandons an attempt for recovery instead of recording a cancel.
- **Rationale:** search fallback chains must not be multiplied by executor retries, and long web calls must be cancellable when a user or run cancels.
- **Consequences:** cancel flag and pub/sub channel in Redis, a single conditional terminal update, new code `TOOL_CANCELLED`; non-interruptible tools keep the R1 behavior. Fixes the seconds-versus-milliseconds bug in the earlier LLD 12 draft.

## D-034 Policy: grant tokens bind execution context and effect class
- **Decision:** grant tokens gain `xh` (hash of server-authored execution options such as a pinned provider or cache bypass) and `fx` (effect class). Idempotent replays must match both.
- **Rationale:** admin search tests pin a provider; that choice must not be changeable after authorization. Multi-action tools (later) must not run a more severe action than the one approved.
- **Consequences:** new `tool_calls` columns `exec_context`, `exec_context_hash`, `effect_class`; optional `effect_classifier` on native tools.

## D-035 Executor: scoped cache
- **Decision:** an executor-local TTL cache whose key always includes tool, tenant, user scope, credential revision and tenant settings revision; insertion-order eviction; 100 entries per web tool namespace.
- **Rationale:** matches OpenClaw's cache semantics without ever sharing results across tenants, users or credentials.
- **Consequences:** `tool_credentials.revision`; no shared Redis cache in R1.

## D-036 Policy: separate web scopes
- **Decision:** `web:search` for the three search tools, `web:fetch` for the three tools that read arbitrary URLs.
- **Rationale:** fetching model-chosen URLs is a different risk from querying a search provider.
- **Consequences:** both scopes on `hub.user` by default; grants are still required.

## D-037 Tools: names and availability
- **Decision:** Hub tool names stay dotted (`web.search`); the model sees `web__search` (names cannot contain `__`, so the mapping is reversible). Offered tools stay frozen per agent version; whether a tool can run for a tenant (enabled, configured, credential present) is checked at call time and fails with `TOOL_UNAVAILABLE`.
- **Rationale:** immutable agent versions (D-011) and stable prompts; credential changes must not require republishing.
- **Consequences:** OpenClaw's dynamic hiding of unconfigured tools is not reproduced.

## D-048 Router accuracy gate
- **Options:** 0.85 / platform-engineering; 0.90 / product-owned labels; custom.
- **Decision:** Router golden-set score ≥ **0.85**. Cases in `config/evals/router.json` are labeled by **platform-engineering**; Product may replace the set later without lowering the floor without a new decision.
- **Consequences:** `config/targets.yaml`; eval baseline default floor 0.85; capacity/eval CLIs read the same file.

## D-049 Capacity and latency gates
- **Options:** 20/100/99%/5s; stricter 50/99.5%/2s; custom.
- **Decision:** Default `max_concurrent_runs=20`. Capacity driver concurrency **100**, success ≥ **99%**, p95 TTFT ≤ **5s**. Engineering gate only, not a customer SLA.
- **Consequences:** `tests/capacity/run.py` defaults; documented in `docs/operations/slo-and-recovery.md`.

## D-050 First domains and sources
- **Options:** knowledge+CRM; knowledge only; custom list.
- **Decision:** First domains are **knowledge** and **crm**. SQL fixture source name `crm_readonly`; CRM OpenAPI fixture at `config/fixtures/crm_openapi.json` until the real CRM document is imported.
- **Consequences:** `hub-router` routes; `crm-assistant` / `crm-orchestrator` platform agents; knowledge assistant may use `kb.sql_query`.

## D-051 Sandbox runtime
- **Options:** gVisor runsc; Kata default; Docker-only.
- **Decision:** Production default is **gVisor (`runsc`)**. `kata-runtime` remains optional via `HUB_SANDBOX_RUNTIME`.
- **Consequences:** `Settings.sandbox_runtime` is `Literal["runsc","kata-runtime"]`.

## D-052 Dedicated database tier
- **Options:** none in v1; design tier now; pilot customer path now.
- **Decision:** **No dedicated DB tier in v1.** Isolation remains shared Postgres + RLS (D-022).
- **Consequences:** `HUB_DEDICATED_DATABASE_TIER` / settings field fixed to `none`.

## D-053 Recovery objectives
- **Options:** RPO 15m / RTO 2h; RPO 5m / RTO 1h; custom.
- **Decision:** RPO ≤ **15 minutes**, RTO ≤ **2 hours** for engineering restore drills.
- **Consequences:** backup cadence and restore drill criteria in `docs/operations/slo-and-recovery.md`.

## D-038 Specialists are child runs
- **Decision:** Specialist calls create durable runs with parent/root IDs and a depth. Waiting parents release execution slots. Children inherit the caller principal and use their own agent key. This supersedes the LangGraph Send implementation detail in HLD 8.2.
- **Basis:** R2–R4 implementation request; proposals P1–P10 in the implementation plan. Product targets and external certifications remain open until measured.

## D-039 Control nodes
- **Decision:** Router, planner and evaluator calls execute inside the entry run using the fast alias and its key.
- **Basis:** R2–R4 implementation request; proposals P1–P10 in the implementation plan. Product targets and external certifications remain open until measured.

## D-040 Explicit routing
- **Decision:** Only a router graph performs routing. Explicit agent calls bypass it.
- **Basis:** R2–R4 implementation request; proposals P1–P10 in the implementation plan. Product targets and external certifications remain open until measured.

## D-041 Additive hub/v1
- **Decision:** Add optional capability, bounds, router, workflow, orchestration, planning, evaluator and knowledge sections. Preserve legacy spec hashes when the sections are absent. RAG uses ReAct and governed retrieval tools.
- **Basis:** R2–R4 implementation request; proposals P1–P10 in the implementation plan. Product targets and external certifications remain open until measured.

## D-042 Evaluation and replanning
- **Decision:** Evaluate plans and final answers; replan on failure or unexpected output only. after_step is optional. Iteration and token limits are enforced.
- **Basis:** R2–R4 implementation request; proposals P1–P10 in the implementation plan. Product targets and external certifications remain open until measured.

## D-043 Waiting-run admission
- **Decision:** waiting_children is active/inflight but does not occupy a running slot. Reserve an entire spawn batch before persistence. Serialize tree changes under the root row lock.
- **Basis:** R2–R4 implementation request; proposals P1–P10 in the implementation plan. Product targets and external certifications remain open until measured.

## D-044 Knowledge storage
- **Decision:** Private source files use the document service. RLS-protected chunks and vectors use Postgres/pgvector. Embedding calls use the LiteLLM embed alias. Add a knowledge-worker process.
- **Basis:** R2–R4 implementation request; proposals P1–P10 in the implementation plan. Product targets and external certifications remain open until measured.

## D-045 Procedural activation
- **Decision:** Human-approved prompt changes publish immutable agent versions. Rollback changes the active version pointer.
- **Basis:** R2–R4 implementation request; proposals P1–P10 in the implementation plan. Product targets and external certifications remain open until measured.

## D-046 Trigger identity
- **Decision:** Events and schedules use explicit tenant service principals, never the creator identity.
- **Basis:** R2–R4 implementation request; proposals P1–P10 in the implementation plan. Product targets and external certifications remain open until measured.

## D-047 Deployment progression
- **Decision:** Compose remains the local and initial production topology. Helm/KEDA and production verification belong to R4.
- **Basis:** R2–R4 implementation request; proposals P1–P10 in the implementation plan. Product targets and external certifications remain open until measured.

## D-055 ObjectId `_id`, natural keys via unique indexes
- **Options:** keep natural-key string `_id` (pre-Mongo convention); ObjectId `_id` with unique indexes on `spec.key`; hybrid.
- **Decision:** New documents use a server-assigned **ObjectId** `_id`. Natural-key uniqueness is enforced by `key_index()` (`*_id_uq` / `*_key_uq`). Public ids (`agt_…`, `run_…`) stay in the `id` field (or composite key fields). Upserts and maintenance match on key fields, not `_id`. Existing string `_id`s are rewritten with `agent-hub migrate-ids` (see [objectid-migration-plan.md](../implementation/objectid-migration-plan.md)).
- **Rationale:** Aligns with usual Mongo practice while keeping find-or-create semantics through indexes; repositories never expose `_id`.
- **Consequences:** Phase 0–2 code changes ship independently of the data rewrite; writers must stop for `migrate-ids`; `kb_chunks` vector indexes are recreated after rename.

## D-056 Models: optional direct backend for local models
- **Options:** keep LiteLLM in front of the local runtime; call the local runtime's OpenAI-compatible API directly from the Hub.
- **Decision:** `HUB_LLM_BACKEND=direct` makes the Model Client call one OpenAI-compatible endpoint (`HUB_LLM_BASE_URL`, for example Ollama) with one fixed key (`HUB_LLM_API_KEY`). `litellm` remains the default, so D-002 and D-028 still hold for every deployment that does not opt in.
- **Rationale:** the local document-extraction setup runs with no LiteLLM and no hosted provider ([plan](../implementation/local-llm-vehicle-service-history-plan.md)); both backends speak the same API, so one shared call path serves both.
- **Consequences:** in direct mode there are no per-agent keys: LiteLLM team/key provisioning, rotation and revocation are no-ops and admin responses return `llm_key: null`. Requests carry no LiteLLM `metadata` or `user`; `cost_usd` is 0, so dollar budgets stop applying while token budgets remain. Per-alias `extra_body` fields (such as `reasoning_effort: none`) are sent with every call, aliases live in `config/model_aliases.local.yaml`, LLM timeouts default to 300 s read and 120 s stream idle, and worker readiness checks `{HUB_LLM_BASE_URL}/models` as `llm`. See [LLD 06](../lld/r0/06-model-client.md#direct-backend-amendment-d-056).

## D-057 Egress: internal services get their own pinned client
- **Options:** add the docling host (`host.docker.internal`) to `HUB_EGRESS_ALLOW_PRIVATE`; give `doc.parse` a client that may reach only that host.
- **Decision:** the tool executor builds a named internal service (`ctx.services["docling"]`) from `HUB_DOCLING_BASE_URL`: its own egress policy allows only that host to resolve to a private address, every request is pinned to it, redirects are refused and no outbound proxy is used. The shared egress policy is unchanged.
- **Rationale:** the shared policy also serves `web.fetch` and other tools whose URLs a model chooses; allow-listing the Docker host there would expose every service on the developer machine (Ollama included).
- **Consequences:** `ToolExecContext.services` and `RunnerDeps.services`; native tools reach deployment services only through it. Plan: [local-llm-vehicle-service-history-plan](../implementation/local-llm-vehicle-service-history-plan.md).

## D-058 One vehicle per file
- **Options:** read every vehicle in a file into one history; return one history per vehicle; refuse the file.
- **Decision:** a document that prints more than one vehicle (two distinct VIN-shaped values, or two labelled registrations) fails the run with `MULTIPLE_VEHICLES` in `vehicle.split_visits`, before any model call.
- **Rationale:** the response holds one vehicle. Mixing visits of several vehicles gives a wrong history and no warning. Test uploads such as "honda 3 formats.pdf" hold three vehicles.
- **Consequences:** the user uploads one vehicle per file. Not checked yet: spreadsheets and scanned PDFs, where OCR errors could look like a second VIN.

## D-059 Visit starts without a format profile ("repeats")
- **Options:** a hand-written profile per new format; overlapping windows; find the repeated visit-start line in the text.
- **Decision:** when no profile, or no profile layout, finds a visit start, `split` looks for a line shape that repeats at every visit (a counter first, then an ID that differs each time). Each `doc.parse` section is cut on its own. Profiles still come first; windows remain the last fallback.
- **Rationale:** new formats keep arriving. Windows break visits apart and drop or repeat them; repeats found 53/53 visits in the Honda report with no profile.
- **Consequences:** a wrong pick cuts visits in the wrong place, but no text is lost. Saving a found pattern as a draft profile is planned.

## D-060 Models: an alias may have its own endpoint
- **Options:** one vision-capable model for every alias on the GPU server; a second model on the same server; a per-alias endpoint.
- **Decision:** in direct mode an alias may set `base_url`; its calls go there instead of `HUB_LLM_BASE_URL`, with the same key. The client cache key includes the URL.
- **Rationale:** gpt-oss-20b (text) reads no images, and the GPU server has no room for a second model. A small vision model (Qwen3-VL-4B) runs in LM Studio on the developer Mac for the `vision` alias only.
- **Consequences:** `config/model_aliases.gptoss-mac-vision.yaml`. The Mac must be on and reachable from the containers (`host.docker.internal`); LM Studio's "Model unloaded" handling (HLD section 12) applies to `vision` only. See [LLD 06](../lld/r0/06-model-client.md).
