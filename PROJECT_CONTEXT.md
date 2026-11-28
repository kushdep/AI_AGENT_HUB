# Agent Hub project context

Prepared on 2026-11-17 from the local source, configuration, migrations, tests, and design documents. This is a navigation and working-context guide; release acceptance is tracked in [the implementation ledger](docs/implementation/r2-r4-status.md).

## Purpose and current state

Agent Hub is a shared, multi-tenant backend for AI agents used by dashboards, an internal CRM, and future client applications. It provides REST APIs, streaming responses, direct tool calls, asynchronous jobs, business-event and scheduled execution, and partner MCP/A2A interfaces. The main product is an API; `sdk/` also contains a small TypeScript client and chat web component.

The architecture is a modular monolith: one Python package and container image, deployed as several processes. LangGraph manages graph execution and checkpoints; custom services manage admission, tenancy, tools, governance, events, and recovery.

**Source is present across R0–R4, but release acceptance remains incomplete.** The README still says R3/R4 are not started. The newer implementation ledger and the source show memory, triggers, protocols, sandboxing, evaluation, operations, and draft Kubernetes deployment code. Treat the ledger as the current status record and the HLD/LLDs as design intent, checking the source when they differ.

## Technology and entry points

- Python `>=3.12,<3.13`, `uv`, FastAPI/Uvicorn, Pydantic v2, PyMongo async.
- MongoDB 8 replica set (transactions, `$vectorSearch`); application data in database `hub`, LangGraph checkpoints in `hub_lg`. Postgres was removed on `feat/mongo-migration`; see [the migration plan](docs/implementation/nosql-migration-plan.md). SQLAlchemy/asyncpg remain only for tenant SQL sources (`kb.sql_query`).
- Redis 7 Streams for run, tool, ingestion, trigger, and webhook delivery; Redis also supports leases, quotas, cancellation, and event fan-out.
- LangGraph templates plus LangChain model messages; core chat, structured-output, and embedding calls use LiteLLM through `llm/client.py`.
- LiteLLM virtual keys are scoped to each tenant/agent pair. Native web-provider tools also have separate tool credentials and provider clients.
- The installed CLI entry point is `agent-hub`, defined in [pyproject.toml](pyproject.toml) and implemented in [cli.py](src/agent_hub/cli.py).

| Process | Main responsibility | Deployment |
|---|---|---|
| `api` | Client APIs, identity, admission, SSE, administration | Default Compose; port 8080 |
| `worker` | Consume runs and execute checkpointed agent graphs | Default Compose |
| `tool-executor` | Execute governed native, MCP, and OpenAPI tool calls | Default Compose |
| `webhook-dispatcher` | Deliver signed webhook notifications with retries | Default Compose |
| `migrate` | Apply database migrations and synchronize platform agent specs | One-shot before services start |
| `knowledge-worker` | Chunk and embed uploaded documents | `knowledge` profile |
| `event-ingestor`, `scheduler` | Dispatch trigger receipts and scheduled runs | `r3` profile |
| `protocol-gateway` | Separate partner authentication, events, MCP, and A2A | `r3` profile; port 8081 |
| `sandbox-proxy` | Restrict sandbox browser egress | `sandbox` profile |

Internal probes and metrics use port 9000 in the main service processes. Deployment wiring is in [compose.yaml](compose.yaml), with optional document-service wiring in [compose.artifacts.yaml](compose.artifacts.yaml).

## Main execution flow

```mermaid
flowchart LR
  Client[Client application] --> Gateway[API gateway and AMS]
  Gateway --> API[Hub API]
  Partner[Partner events / MCP / A2A] --> PG[Protocol gateway]
  PG --> Services[Shared run and tool services]
  API --> Services
  Services --> DB[(MongoDB)]
  Services --> Queue[Redis queues]
  Queue --> Worker[Agent worker]
  Worker --> Graph[Versioned LangGraph]
  Graph --> Models[LiteLLM]
  Graph --> Tools[Policy / approvals / tool gateway]
  Tools --> Executor[Tool executor]
  Executor --> Sources[Native tools / MCP / APIs / knowledge]
  Worker --> Events[Run event streams]
  Events --> API
```

1. Client requests arrive through the existing API gateway. Hub verifies its service token, parses identity headers, maps AMS roles/scopes, and resolves an active tenant to a `Principal`. Platform administration uses a separate platform-tenant check.
2. A caller selects an enabled agent or uses an existing session. `RunManager` checks ownership, idempotency, session exclusivity, and tenant admission limits, then stores a run pinned to an agent version. Sessions permit one active run at a time.
3. The database commit happens before Redis publication. If publication fails, maintenance can recover the queued database row. MongoDB is the durable authority; queue messages are delivery signals.
4. A worker claims the run with a lease and tenant concurrency slot. `RunExecutor` loads the immutable spec, tenant settings, resolved tools, memory, budgets, and checkpoint, then invokes the graph.
5. Graphs receive infrastructure through `RunContext` and `GraphDeps`. Ordinary model calls use a budget-aware model client; tools use the common registry, policy, approval, and executor path.
6. Approval and child-run waits interrupt the graph, persist state, and release execution capacity. Resume re-enters the checkpoint after approval decisions or child completion.
7. Sequenced run events reach clients through SSE and polling; job notifications use webhooks. Parent events expose child lifecycle/results; child token streams remain separate.

The lifecycle is `queued → running → succeeded | failed | cancelled`, with `waiting_approval` and `waiting_children` returning to `queued` on resume. Retry/recovery can also return a running run to `queued`. See [state_machine.py](src/agent_hub/runs/state_machine.py).

## Agents and multi-agent behavior

Agents use strict `hub/v1` specs validated by [common/specs.py](src/agent_hub/common/specs.py). Specs define graph type, model aliases, prompt, tools, autonomy, limits, and optional routing, planning, context, knowledge, and memory settings. Tenant admins create drafts and publish immutable versions. Publication validates graph availability, model aliases, tool versions, target agents, tenant bounds, and applicable evaluation gates.

Six graph types are registered through Python entry points:

| Graph | Behavior |
|---|---|
| `chat` | Plain conversational model execution |
| `react` | Bounded model/tool loop with guards and approval interrupts |
| `router` | Match client-app/keyword rules, then structured classification and fallback; dispatch a child agent |
| `workflow` | Execute a declared dependency DAG with conditional branches |
| `orchestrator` | Discover enabled specialists by capability, fan out, then aggregate |
| `plan_execute` | Generate an allowed-agent DAG, evaluate, execute, and replan within bounds |

The four control graphs share [graphs/templates/multi.py](src/agent_hub/graphs/templates/multi.py). Their control-model calls use `fast`. Specialists are durable child runs, with lineage, idempotent batch keys, bounded depth/fan-out, token/cost allocations, cancellation, and usage roll-up. Effective root bounds cannot exceed tenant settings.

Eleven platform specs live in [config/agents](config/agents): `general-assistant`, `research-assistant`, `knowledge-assistant`, `crm-assistant`, `hub-router`, `knowledge-orchestrator`, `crm-orchestrator`, `research-planner`, `hospital-research-assistant`, `hospital-consolidator`, and `hospital-discovery-workflow`. Platform references use `platform:<name>` and must be enabled for the tenant. Explicit specialist calls bypass the router. Hospital discovery uses governed web tools plus `geo.*` / `hospital.filter_shortlist`; see [hospital-discovery-workflow.md](docs/implementation/hospital-discovery-workflow.md).

## Governance, knowledge, and extensions

- **Tools:** native Python tools, imported OpenAPI operations, and connected MCP tools share versioned `ToolSpec` contracts. Offered tool versions are resolved at agent publication; authorization still runs for every call.
- **Policy:** required scopes, grants/argument constraints, side-effect class, autonomy, quotas, and approval rules determine allow/deny/approval. Execution grants bind the tenant, call, tool version, arguments, execution context, and effect class. Direct write/destructive calls require idempotency keys; destructive direct calls require explicit confirmation.
- **Isolation:** every repository reaches MongoDB through `ScopedCollection`, which filters, stamps and guards each read and write by the transaction's tenant (the replacement for Postgres RLS). Privileged administration and the executor use separate database users/URLs. Checkpoint thread IDs derive from trusted tenant/run records. Credentials and keys are encrypted with a rotating key ring.
- **Audit and guards:** audit records form a verifiable hash chain. Guard pipelines and streaming controls apply configured content rules. Request IDs and tracing metadata connect API, model, tool, and webhook activity.
- **Knowledge:** private UTF-8 text uploads go to the existing document service; ingestion chunks and embeds them into tenant-scoped MongoDB vector indexes (`$vectorSearch`, one index per embedding size). Retrieval returns verified `[kb:document:chunk]` markers. Collection restrictions, tool policy, embedding aliases, and tenant scoping all matter. SQL retrieval has its own governed source configuration.
- **Context:** token accounting, complete-turn windows, summaries, and bounded child briefs live in `context/` and `graphs/nodes/compact.py`; local token framing is estimated.
- **Memory:** semantic fact extraction and episodic outcomes are persisted with scope, deduplication, retention, and recall budgets. Current built-in recall ranks by query-term overlap and recency; vector similarity remains pending.
- **Prompts and skills:** prompt proposals can produce a new approved agent version; activation/rollback and evaluation gates are separate concerns. The skill catalog and `research.deep` use shared storage/run services.
- **Triggers and protocols:** events/schedules run as constrained service principals. Partner bearer credentials and signed event verification are separate from client gateway authentication. The public API's reserved `/partner/v1/*` returns 501; actual partner routes are mounted on the separate protocol listener.
- **Sandbox:** Docker/Kubernetes backend code supports code/browser/MCP workloads with bounded resources and workspaces. `runsc` is the configured default, with Kata optional. Live isolation and escape acceptance are still open.

## Source map for future work

| Concern | Start here |
|---|---|
| Public API wiring and endpoints | [api/main.py](src/agent_hub/api/main.py), [api/app.py](src/agent_hub/api/app.py), [api/routers](src/agent_hub/api/routers) |
| Authentication and tenant settings | [identity/authenticator.py](src/agent_hub/identity/authenticator.py), [tenancy](src/agent_hub/tenancy) |
| Run lifecycle, admission, children, recovery | [runs/manager.py](src/agent_hub/runs/manager.py), [runs/queue.py](src/agent_hub/runs/queue.py), [store/run_tree.py](src/agent_hub/store/run_tree.py) |
| Worker composition and execution | [worker/main.py](src/agent_hub/worker/main.py), [worker/executor.py](src/agent_hub/worker/executor.py) |
| Graph behavior and injected dependencies | [graphs/registry.py](src/agent_hub/graphs/registry.py), [graphs/context.py](src/agent_hub/graphs/context.py), [graphs/react](src/agent_hub/graphs/react), [graphs/templates](src/agent_hub/graphs/templates) |
| Tool composition and execution | [tools/factory.py](src/agent_hub/tools/factory.py), [tools/registry.py](src/agent_hub/tools/registry.py), [tools/direct.py](src/agent_hub/tools/direct.py), [tools/executor/runner.py](src/agent_hub/tools/executor/runner.py) |
| Permissions, approvals, guards, audit | [policy/engine.py](src/agent_hub/policy/engine.py), [approvals/service.py](src/agent_hub/approvals/service.py), [guardrails](src/agent_hub/guardrails), [audit](src/agent_hub/audit) |
| Models, usage, and budgets | [llm/client.py](src/agent_hub/llm/client.py), [llm/budget.py](src/agent_hub/llm/budget.py) |
| Documents, vectors, SQL, and citations | [knowledge](src/agent_hub/knowledge), [store/knowledge.py](src/agent_hub/store/knowledge.py) |
| Memory, prompts, triggers, partners, sandbox | [extensions.py](src/agent_hub/extensions.py), [api/protocol_gateway.py](src/agent_hub/api/protocol_gateway.py) |
| Persistence and schema evolution | [store/schema.py](src/agent_hub/store/schema.py), [store/db.py](src/agent_hub/store/db.py), [store/migrate.py](src/agent_hub/store/migrate.py); ObjectId `_id` + natural-key indexes (D-055, [objectid-migration-plan.md](docs/implementation/objectid-migration-plan.md)) |
| Replay evaluation, operations, deployment | [evaluation](src/agent_hub/evaluation), [operations](src/agent_hub/operations), [deploy/k8s](deploy/k8s) |
| Embed client and widget | [sdk/src/client.ts](sdk/src/client.ts), [sdk/src/widget.ts](sdk/src/widget.ts) |

## Development and verification

Use [Makefile](Makefile) for the standard workflow: `make install`, `make env`, then `make up`. Configuration comes from `HUB_*` variables in `.env`. LiteLLM must be reachable on the external `litellm_default` network. `make up-artifacts` adds document-service wiring; `make up-knowledge` also enables ingestion. R3 and sandbox services have separate Compose profiles and require their external dependencies/runtime setup.

`make check` runs Ruff formatting/lint, mypy, import-linter, and pytest. Enforced boundaries keep FastAPI inside `api`, prevent core modules from depending on `api`, and prevent graph code from importing `api`, `worker`, or `store` directly. Process configuration uses `HUB_*` environment variables from `.env`; tenant settings live in the database.

Tests are concentrated in `tests/unit/`, with fake repositories, fake Redis, model stubs, and HTTP mocks. The opt-in [live storage suite](tests/integration/test_store_live.py) (`make test-mongo`) needs a MongoDB 8 replica set in `HUB_TEST_MONGO_URL`; each test uses and drops a random database. Schema setup is idempotent (`agent-hub migrate`). Live Brave checks and a capacity driver are separate from ordinary unit coverage. SDK checks are defined in [sdk/package.json](sdk/package.json).

The ledger reports **611 Python tests passed, 4 skipped**, clean typing/lint, five passing import contracts, two earlier SDK tests, and a 5/5 recorded router replay on 2026-11-17. These are recorded results, not checks rerun for this context document. Recorded replay does not establish live classifier accuracy.

## Targets and remaining acceptance

[config/targets.yaml](config/targets.yaml) records owner-approved engineering gates: router score ≥0.85; default tenant concurrency 20; capacity-driver concurrency 100; success ≥99%; p95 time to first token ≤5 seconds; knowledge and CRM as first domains; gVisor by default; shared database tenancy in v1; RPO ≤15 minutes and RTO ≤2 hours. These are targets, not demonstrated results or contractual SLAs. The router spec's per-request confidence threshold is separately set to 0.7.

The implementation ledger leaves live migrations/RLS, real Redis and worker-crash recovery, document-service/LiteLLM/CRM integration, classifier accuracy, capacity, sandbox isolation, Helm rollout, restore drills, and penetration acceptance open. Product decisions also remain around authoring UX, embedding locality, memory retention, procedural approvers, SDK authentication, and first external partners.

For changes, trace the affected API → service → repository/queue → worker/graph/tool path, preserve tenant context and idempotency, and update matching tests/config/migrations. Read [the decision log](docs/hld/decision-log.md) before changing an architectural choice; use [the scenario handbook](docs/guides/scenario-handbook.md) and component LLDs for intended behavior, and [the ledger](docs/implementation/r2-r4-status.md) for remaining delivery work.

This pass reviewed the main architecture and implementation paths without running services, migrations, or tests. It is not a full correctness or security audit.
