# Agent Hub and LiteLLM working context

Prepared on 2026-11-17 from the two local projects. This is a source-based architecture and navigation guide. Runtime deployment, provider access, correctness, and release acceptance were not verified in this pass.

## Project boundaries

| Project | Location | Responsibility |
|---|---|---|
| Agent Hub | `/Users/anshulgupta/Desktop/Agentic_AI/agent-hub` | Tenant-facing agent platform, sessions, durable runs, graph orchestration, tools, approvals, knowledge, and application governance |
| LiteLLM | `/Users/anshulgupta/Desktop/LLM_AI_GW/litellm` | Model gateway and SDK, provider normalization, deployment selection, retries/fallbacks, virtual keys, budgets, spend tracking, and gateway administration |

Agent Hub calls LiteLLM over HTTP. It does not depend on this LiteLLM checkout as a Python package. The HTTP API, model group names, key permissions, usage reporting, and network topology are the important integration contracts.

Agent Hub has an existing [project guide](PROJECT_CONTEXT.md), [decision log](docs/hld/decision-log.md), [scenario handbook](docs/guides/scenario-handbook.md), and [implementation ledger](docs/implementation/r2-r4-status.md). Use those for deeper Hub context. This companion note adds the gateway implementation and cross-project boundary.

## Agent Hub architecture

Agent Hub is a modular Python monolith deployed as several processes from one package/image. Python 3.12, FastAPI, Pydantic, SQLAlchemy/asyncpg, Alembic, LangGraph, PostgreSQL/pgvector, and Redis Streams form the core stack. The TypeScript SDK provides a client, resumable SSE consumption, and a chat web component.

The default Compose services include API, agent worker, tool executor, webhook dispatcher, migration, PostgreSQL, and Redis. Optional profiles add knowledge ingestion, event ingestion, scheduling, a partner protocol gateway, and sandbox egress. The public API defaults to port 8080. The protocol listener defaults to 8081 and internal health/metrics endpoints use 9000.

### Main run flow

1. The existing API gateway/AMS supplies a service credential and identity headers. Hub verifies the credential, maps roles/scopes, and resolves an active tenant into a trusted principal.
2. The API passes run admission to `RunManager`, which handles ownership, idempotency, session exclusivity, limits, and immutable agent-version selection.
3. PostgreSQL commits the durable run before publication to Redis. Maintenance repairs queued database rows whose publication was missed. Queue messages signal work, while the database holds durable lifecycle state.
4. A worker claims the run with a lease and tenant concurrency slot. `RunExecutor` loads its spec, settings, tools, budget, memory, and checkpoint, then invokes its graph with injected dependencies.
5. Model calls pass through the budget-aware model client to LiteLLM. Tool calls pass through Hub policy, approvals, the tool gateway, and the separate tool executor.
6. Approval and child-run waits checkpoint and release execution capacity. Completion or an approval decision resumes the durable parent.
7. Sequenced events reach clients through SSE/polling and asynchronous job notifications use signed webhooks. Child token streams remain separate from parent lifecycle/result events.

The run lifecycle includes `queued`, `running`, `waiting_approval`, `waiting_children`, `succeeded`, `failed`, and `cancelled`. Recovery may return an interrupted running run to the queue.

Six graph templates are registered through Python entry points. `chat` handles conversation, `react` handles a bounded model/tool loop, `router` selects a specialist, `workflow` executes a declared DAG, `orchestrator` discovers and coordinates specialists, and `plan_execute` generates and revises bounded plans. The four control graphs share `graphs/templates/multi.py` and require the `fast` model alias.

Published agents use strict `hub/v1` specs and immutable versions. Publication validates graph types, aliases, tools, target availability, tenant bounds, and applicable evaluation gates. Platform agents must be enabled for each tenant. Hospital discovery is a concrete prototype built on the same specialist/workflow/tool paths.

### Persistence and trust boundaries

Application data lives in the `hub` schema and LangGraph checkpoints in `lg`. Transaction-local `app.tenant_id` selects tenant context for RLS. Application, privileged administration, checkpoints, and tool credentials have distinct database responsibilities. Trusted tenant/run rows determine checkpoint thread IDs.

Native, MCP, and OpenAPI tools share versioned contracts and a governed execution path. Policy checks scopes, grants, argument constraints, side effects, autonomy, quotas, and approvals. Execution grants bind a call to its tenant, tool version, arguments, and execution context. Direct writes require idempotency and direct destructive calls require confirmation. Audit events form a verifiable hash chain.

Knowledge ingestion stores private UTF-8 documents through the external document service, chunks and embeds them, and retrieves tenant-scoped pgvector results with verified citation markers. Memory, prompts, events, schedules, partner protocols, evaluation, sandboxing, and operations have source implementations, with acceptance gaps recorded in the ledger. Built-in memory recall currently uses term overlap and recency.

## LiteLLM architecture in this checkout

The inspected checkout is on `main` at `6fc9555f83`, with project version `1.109.0` and no reported working-tree changes. Python supports versions 3.10 through 3.15. The dashboard uses Next.js 16 and React 19, and the Rust workspace declares Rust 1.88 or newer.

The unified FastAPI proxy exposes inference, management, authentication, health, and administration. A chat request enters `litellm/proxy/proxy_server.py`, authenticates through `user_api_key_auth`, and passes through `ProxyBaseLLMRequestProcessing` and request routing before SDK/provider execution. Provider-specific modules normalize requests and responses. Shared hooks handle guardrails, logging, streaming, and spend reporting.

The current `Router` is a Python facade over `router_rust/core.py` and the native Rust router core. Rust owns the deployment registry, selection, retries, fallbacks, and cooldowns. Python host modules supply execution attempts, callbacks, settings, and external services. Changes to routing must follow this path rather than assuming an older Python-only Router implementation.

Provider execution has a separate Python/Rust dispatch boundary in `litellm/rust_bridge`. Its catalog uses ordered route/provider/feature rules. Optional paths respect `LITELLM_RUST`, while Python-only and Rust-required rules have explicit behavior. Admission can choose Python before native execution begins. Failure after native execution starts is terminal and must not replay the call through Python.

PostgreSQL stores keys, teams, users, organizations, model configuration, spend, and other gateway resources. Prisma owns schema migrations today. Repository interfaces and per-repository dependencies are the direction for new Python database access, while native repositories use Rust/SQLx. Redis supports shared coordination and router state. These resources are distinct from Hub's database and Redis.

Three deployment shapes need to be distinguished.

| Shape | Entry point | Consequence |
|---|---|---|
| Unified Python proxy | `litellm.proxy.proxy_server:app` / proxy CLI | Inference and management share one listener |
| Split Python services | `gateway/main.py` and `backend/main.py` | Each reuses the proxy and filters routes after startup, separating inference from management |
| Standalone Rust gateway | `litellm-rust/crates/gateway` | Separate native binary whose supported features must be checked independently |

The standalone Rust gateway README explicitly lists incomplete MCP/management features, including MCP OAuth, database-backed server management, guardrails, and spend accounting. Presence of a parsed configuration section does not establish that the corresponding native service is implemented.

## Cross-project integration contracts

| Concern | Current contract |
|---|---|
| Transport | Hub `LiteLLMModelClient` uses LangChain `ChatOpenAI` against `HUB_LITELLM_BASE_URL`, defaulting to `http://litellm:4000` |
| Model selection | Hub aliases resolve to LiteLLM model groups, then tenant permissions and agent specs further constrain use |
| Tenancy | Each Hub tenant maps to a LiteLLM team and each tenant/agent pair receives a virtual key |
| Provisioning | Hub's API uses the LiteLLM administrative credential for team/key APIs, while workers use scoped virtual keys |
| Key storage | Hub encrypts virtual keys with tenant/agent associated data and caches decrypted values in process memory |
| Correlation | Hub sends request ID, tenant/agent/run/trace metadata, tags, and a hashed user identifier |
| Budgets | Hub limits run/tree usage and LiteLLM applies gateway key/team budgets, so both layers matter |
| Usage | Hub consumes token metadata and LiteLLM response cost headers for accounting and metrics |
| Retries | `ChatOpenAI` automatic retries are disabled. Hub has bounded error/retry handling and LiteLLM owns provider retry/fallback behavior |
| Network | Hub Compose joins the external `litellm_default` network. Existence of that network alone does not establish a working model gateway |

The configured Hub aliases are `default`, `fast`, `smart`, `router`, `evaluator`, `embedding`, and `embed`. They currently map to `gpt-4o`, `gpt-4o-mini`, `claude-sonnet`, and `text-embedding-3-small`. These are local configuration values, not claims about current provider recommendations. Control graphs use `fast` directly even though a separate `router` alias exists.

Hub currently has one LiteLLM base URL for both model calls and administrative provisioning. A deployment using the split Python services must route both surfaces behind that address or introduce distinct configured URLs in Hub. Pointing the existing setting only at the inference listener leaves team/key administration unavailable.

The root LiteLLM sample configuration includes test deployments, wildcards, and database-backed model settings. It is not sufficient evidence that the running deployment exposes every Hub alias. Verify the serving model inventory and each virtual key's permitted models before claiming interoperability. Allow the embedding alias before provisioning the relevant agent key.

Some Hub native web/search tools use their own provider HTTP clients and credentials. Model gateway provisioning does not configure those tool providers or the external document/CRM services.

Provider-only usage fields are an explicit LiteLLM architecture concern. Its ADR 001 requires them to survive normalization/endpoint bridges as usage extras so cost tracking can consume them without reshaping the public endpoint schema. Streaming, endpoint translation, cancellation, and partial output are therefore relevant to cross-project billing changes.

## Where to start future changes

| Task | Agent Hub entry points | LiteLLM entry points |
|---|---|---|
| Identity and tenant access | `identity/`, `tenancy/`, `api/deps.py` | `proxy/auth/`, team/key management endpoints |
| Agent behavior | `common/specs.py`, `registry/`, `graphs/`, `config/agents/` | Provider/parameter support only when the change reaches the gateway |
| Runs, recovery, children | `runs/manager.py`, `runs/queue.py`, `worker/`, `store/run_tree.py` | Router retries, coordination, and streaming when implicated |
| Model calls and usage | `llm/client.py`, `llm/aliases.py`, `llm/budget.py`, `llm/usage.py` | `proxy/common_request_processing.py`, `proxy/route_llm_request.py`, `router_rust/`, `rust_bridge/`, `llms/` |
| Tools and approvals | `tools/`, `policy/`, `approvals/`, `audit/` | Gateway tool/MCP paths only if explicitly used |
| Knowledge and memory | `knowledge/`, `memory/`, `context/`, `store/knowledge.py` | Embedding provider support and usage reporting |
| Schema and persistence | `store/`, `alembic/versions/` | `proxy/schema.prisma`, `repositories/`, `proxy/deps/`, Rust `crates/db` |
| Deployment and UI | `compose.yaml`, `deploy/`, `sdk/` | `gateway/`, `backend/`, `docker/`, `helm/`, `ui/litellm-dashboard/` |

Read the nearest applicable `AGENTS.md` before changes. Agent Hub enforces import boundaries and dependency injection across API, worker, graphs, store, and common code. LiteLLM has detailed root and subtree instructions for typing, immutable data, database ownership, native boundaries, and meaningful behavior tests.

## Verification and remaining uncertainty

Agent Hub source extends across R0-R4 and migration head is `0005_r4`. Its README still says R3/R4 have not started, so the implementation ledger and inspected source provide more accurate implementation status. Source presence does not establish release readiness.

The ledger records 611 passing Python tests, four skipped tests, clean lint/typing, five passing import contracts, earlier SDK checks, and a recorded router replay. Those are prior recorded results and were not rerun for this pass. Live migrations/RLS, real Redis/crash recovery, provider/document/CRM integration, router accuracy, capacity, sandbox isolation, Kubernetes rollout, restore drills, and penetration acceptance remain open there.

Hub's normal development gate is `make check`. PostgreSQL integration tests require an empty disposable database and intentionally remove the schemas they create. LiteLLM tests distinguish mocked unit tests, scripted-upstream integration, and real-provider E2E. Its dashboard instructions prohibit running the entire unit suite locally, so future changes should select affected test files.

No services, tests, migrations, provider requests, or deployment changes were run in this analysis. Application source was unchanged. This note captures working context rather than a comprehensive code/security audit or production-readiness assessment.
