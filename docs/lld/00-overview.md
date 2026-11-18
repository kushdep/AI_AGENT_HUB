# LLD 00: Overview and Conventions

**Applies to:** all releases. **Status:** Draft.

This document defines the code layout, process model and cross-cutting rules that every component LLD relies on. Component docs reference these rules instead of repeating them.

## 1. Goals of the R0 / R1 design

- **R0:** a tenant-scoped run can be submitted through the gateway, executed on a worker through LiteLLM, streamed back over SSE, cancelled, and resumed after a worker crash.
- **R1:** tools can be invoked directly or by a ReAct agent through one registry, one policy engine, one approval flow and one audit log; async jobs deliver signed webhooks.

## 2. Technology baseline

| Concern | Choice |
|---------|--------|
| Language | Python 3.12 |
| Packaging | `uv`, single `pyproject.toml`, src layout |
| HTTP | FastAPI, Uvicorn, `sse-starlette` for SSE |
| Validation | Pydantic v2, `pydantic-settings` |
| Database | Postgres 16 + pgvector, SQLAlchemy 2 (async) + asyncpg, Alembic |
| Queue / events | Redis 7 (Streams), `redis.asyncio` |
| Agents | `langgraph`, `langgraph-checkpoint-postgres`, `langchain-openai` |
| MCP | `mcp` SDK, `langchain-mcp-adapters` |
| HTTP client | `httpx` (async) |
| Durable files | Existing FITSIB document service through a thin `httpx` client (optional, `HUB_ARTIFACTS_ENABLED`); no object store of our own |
| Web extraction | `trafilatura` + `lxml` (readable content), `markdownify` (R1 web tools) |
| IDs | `python-ulid` |
| Observability | OpenTelemetry SDK, `prometheus-client`, `structlog`, Langfuse SDK |
| Tests | `pytest`, `pytest-asyncio`, `testcontainers` (Postgres, Redis), `respx` |

## 3. Process model

One codebase, one container image, several entrypoints. Each process is stateless and horizontally scalable.

| Process | Entrypoint | Release | Consumes | Responsibilities |
|---------|-----------|---------|----------|------------------|
| `api` | `agent-hub api` | R0 | HTTP from the gateway | Identity, admission, sessions, runs, SSE relay, tools API, approvals API, jobs API, admin API |
| `worker` | `agent-hub worker` | R0 | `hub:runs` stream | Executes LangGraph runs, publishes events, maintenance loop (delayed runs, approval expiry) |
| `tool-executor` | `agent-hub tool-executor` | R1 | `hub:tools` stream, `hub:toolcancel` | Executes tool calls with deadlines, idempotency, cancellation, circuit breakers; artifact sweeper when artifacts are enabled |
| `webhook-dispatcher` | `agent-hub webhook-dispatcher` | R1 | `hub:webhooks` stream | Signs and delivers webhooks with retry |
| `migrate` | `agent-hub migrate` | R0 | - | One-shot Alembic migrations and RLS policy setup |
| `event-ingestor`, `scheduler`, `protocol-gateway` | - | R3 | - | Not designed yet |

### R0 runtime picture

```mermaid
flowchart LR
  Gateway["API Gateway (AMS)"] -->|"service token + identity headers"| ApiProc["api process"]
  ApiProc --> Pg[("Postgres + RLS")]
  ApiProc --> RunsStream["Redis hub:runs"]
  RunsStream --> WorkerProc["worker process"]
  WorkerProc --> LiteLLM["LiteLLM :4000"]
  WorkerProc --> Pg
  WorkerProc --> EventStream["Redis run events"]
  EventStream --> ApiProc
```

### R1 additions

```mermaid
flowchart LR
  ApiProc["api process"] -->|"direct invoke"| ToolsStream["Redis hub:tools"]
  WorkerProc["worker process"] -->|"agent tool call"| ToolsStream
  ToolsStream --> ToolExec["tool-executor process"]
  ToolExec --> Targets["Native / MCP / OpenAPI targets, web providers"]
  ToolExec -.->|"optional artifacts"| DocSvc["existing document service"]
  ToolExec -->|"reply list"| ApiProc
  ToolExec -->|"reply list"| WorkerProc
  WorkerProc --> WebhookStream["Redis hub:webhooks"]
  ApiProc --> WebhookStream
  WebhookStream --> Dispatcher["webhook-dispatcher process"]
  Dispatcher --> Receivers["Client webhook endpoints"]
```

## 4. Package layout

```
agent-hub/
  pyproject.toml
  alembic/                      # migrations (DDL + RLS policies)
  config/
    model_aliases.yaml
    role_mapping.yaml
    agents/                     # platform agent specs (YAML)
  src/agent_hub/
    cli.py                      # entrypoints: api, worker, tool-executor, webhook-dispatcher, migrate
    common/                     # ids, errors, time, settings, pagination, crypto, json
    identity/                   # service-token verifiers, header parsing, Principal
    tenancy/                    # tenant resolution, settings, LiteLLM key provisioning
    store/                      # SQLAlchemy models, session factory with tenant context, repositories
    api/                        # FastAPI app, routers, dependencies, SSE, error handlers
      routers/                  # sessions, runs, events, tools, tool_calls, approvals, jobs, webhooks, audit, admin
    runs/                       # Run Manager: state machine, admission, queue producer, cancellation
    events/                     # event envelope, publisher (Lua), reader, archiver
    worker/                     # consumer loop, leases, heartbeat, recovery, maintenance loop
    graphs/                     # graph registry and templates: chat (R0), react (R1)
      nodes/                    # reusable nodes: guards, model call, policy gate, tool exec, approval
    llm/                        # Model Client, alias resolver, key cache, usage accounting
    tools/                      # ToolSpec, registry, sources (native, mcp, openapi), executor, circuit breaker
      native/                   # built-in native tools (hub.echo, web.*)
      search/                   # web.search service and providers (LLD 19)
      retrieval/                # web.fetch pipeline (LLD 20)
      providers/                # shared Firecrawl and Tavily clients (LLD 19, 20)
    policy/                     # Policy Engine, grants, scopes, grant tokens
    approvals/                  # approvals service and expiry
    guardrails/                 # Guard protocol, built-in guards, LiteLLM guardrail mapping
    audit/                      # audit writer, hash chain, verifier
    jobs/                       # async jobs, webhook subscriptions, dispatcher
    observability/              # tracing, metrics, logging, Langfuse callbacks
  tests/
    unit/ integration/ e2e/ tenancy/
```

### Module dependency rules

Enforced with `import-linter` in CI.

```mermaid
flowchart TB
  apiPkg[api] --> runsPkg[runs]
  apiPkg --> toolsPkg[tools]
  apiPkg --> approvalsPkg[approvals]
  apiPkg --> jobsPkg[jobs]
  apiPkg --> identityPkg[identity]
  workerPkg[worker] --> graphsPkg[graphs]
  workerPkg --> runsPkg
  graphsPkg --> llmPkg[llm]
  graphsPkg --> toolsPkg
  graphsPkg --> policyPkg[policy]
  graphsPkg --> approvalsPkg
  graphsPkg --> guardrailsPkg[guardrails]
  toolsPkg --> policyPkg
  runsPkg --> eventsPkg[events]
  graphsPkg --> eventsPkg
  approvalsPkg --> eventsPkg
  toolsPkg --> auditPkg[audit]
  approvalsPkg --> auditPkg
  runsPkg --> storePkg[store]
  toolsPkg --> storePkg
  approvalsPkg --> storePkg
  auditPkg --> storePkg
  llmPkg --> tenancyPkg[tenancy]
  identityPkg --> tenancyPkg
  tenancyPkg --> storePkg
  storePkg --> commonPkg[common]
```

- `api` is the only package that imports FastAPI. No other package depends on `api`.
- `graphs` never imports `api` or `worker`; it receives dependencies through `GraphDeps` (see [LLD 05](r0/05-agent-worker-runtime.md)).
- `store` exposes repositories; only repositories issue SQL.
- `common` depends on nothing inside `agent_hub`.
- `tools.search`, `tools.retrieval` and `tools.providers` import only `common`, `tools.spec` and the executor context protocols; they never import `graphs`, `api` or `store`.
- Only `tools.executor` and `api` import the document-service client (`tools.executor.artifacts`); only `tools.executor` imports credential decryption.

## 5. Identifiers

- **Format:** `<prefix>_<ULID>` in lowercase, for example `run_01jd3x6v8k2q9w4e5r6t7y8u9i`. ULIDs sort by creation time, which keeps B-tree inserts local.
- **Storage:** `text` columns with a `CHECK (id ~ '^<prefix>_[0-9a-z]{26}$')`.

| Prefix | Entity | Prefix | Entity |
|--------|--------|--------|--------|
| `ten_` | tenant | `tcl_` | tool call |
| `ses_` | session | `apr_` | approval |
| `run_` | run | `aud_` | audit entry |
| `agt_` | agent | `whk_` | webhook subscription |
| `agv_` | agent version | `whd_` | webhook delivery |
| `key_` | LiteLLM key mapping | `mcp_` | MCP server |
| `tsp_` | tool spec | `grt_` | tool grant |
| `crd_` | tool credential | `req_` | request id (when the gateway sends none) |
| `oai_` | OpenAPI import | `exp_` | audit export |
| `art_` | tool artifact | | |

- **Tool names** are not ULIDs: dotted lowercase, `^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$`, without `__`, for example `crm.get_account`. Models see them with `.` replaced by `__` (`web.search` becomes `web__search`, [LLD 10](r1/10-tool-registry.md#38-llm-format)).
- **Naming exception:** the web tools' result payloads keep the OpenClaw camelCase field names (`tookMs`, `siteName`, `externalContent`, `finalUrl`) for compatibility ([LLD 19](r1/19-web-search.md), [LLD 20](r1/20-web-retrieval.md)); every Hub-owned API field stays snake_case.
- **Event ids** are `<run_id>:<seq>` (see [LLD 04](r0/04-run-event-bus.md)).

## 6. Time

All timestamps are UTC, stored as `timestamptz`, serialized as RFC 3339 with milliseconds and a `Z` suffix (`2026-11-16T05:30:00.123Z`). Durations in APIs are integers in milliseconds with an `_ms` suffix.

## 7. API conventions

- **Base path:** `/v1` for tenant APIs, `/admin/v1` for platform administration. Breaking changes require `/v2`.
- **Content type:** `application/json`; SSE responses use `text/event-stream`.
- **Field naming:** `snake_case`.
- **Pagination:** cursor-based. Request `?limit=50&cursor=<opaque>` (max 200). Response:

```json
{ "data": [ ... ], "next_cursor": "eyJpZCI6InJ1bl8wMWpk..." }
```

  `next_cursor` is `null` on the last page. Cursors are base64url-encoded `{ "id": ..., "ts": ... }` and are tenant-bound (signed with HMAC so they cannot be forged across tenants).

### Error envelope

Every non-2xx response uses this shape:

```json
{
  "error": {
    "code": "RUN_NOT_FOUND",
    "message": "Run run_01jd... was not found.",
    "request_id": "req_01jd...",
    "details": {}
  }
}
```

### Shared error codes

| HTTP | Code | Meaning |
|------|------|---------|
| 400 | `VALIDATION_ERROR` | Request body or query failed validation; `details.errors` lists fields |
| 401 | `UNAUTHENTICATED` | Missing or invalid gateway service token |
| 400 | `IDENTITY_HEADERS_INVALID` | Service token valid but identity headers missing or malformed |
| 403 | `TENANT_NOT_PROVISIONED` | `X-Tenant-Id` does not map to a provisioned tenant |
| 403 | `TENANT_SUSPENDED` | Tenant exists but is suspended |
| 403 | `FORBIDDEN` | Principal lacks the role or scope for this operation |
| 404 | `<RESOURCE>_NOT_FOUND` | Resource does not exist in this tenant (cross-tenant ids also return 404) |
| 409 | `CONFLICT` | State conflict, for example an active run already exists in the session |
| 409 | `IDEMPOTENCY_KEY_REUSED` | Same key, different request body |
| 422 | `INVALID_STATE_TRANSITION` | Operation not allowed in the resource's current state |
| 428 | `IDEMPOTENCY_KEY_REQUIRED` | `Idempotency-Key` missing where mandatory (write or destructive direct tool calls) |
| 429 | `RATE_LIMITED` | Tenant rate or concurrency limit reached; `Retry-After` header set |
| 500 | `INTERNAL_ERROR` | Unexpected failure |
| 503 | `DEPENDENCY_UNAVAILABLE` | Postgres, Redis or LiteLLM unavailable |

Component docs add their own codes (for example `TOOL_FORBIDDEN`).

## 8. Idempotency

- **HTTP:** `POST` endpoints that create resources accept an `Idempotency-Key` header (1-128 printable ASCII). It is required for direct invocation of write or destructive tools (`428 IDEMPOTENCY_KEY_REQUIRED` when missing).
  - The key is scoped by `(tenant_id, endpoint, key)` and stored with a SHA-256 hash of the canonical request body.
  - Same key and same body within 24 h returns the original response (same status code and body).
  - Same key and different body returns `409 IDEMPOTENCY_KEY_REUSED`.
  - Storage: the resource row's `idempotency_key` column with a unique index (runs, tool calls); for other endpoints, Redis `hub:idem:{tenant_id}:{endpoint}:{key}` with a 24 h TTL.
- **Queues:** delivery is at-least-once. Every consumer is idempotent: run start and resume check the run status with a conditional update, tool execution checks the `tool_calls` row, webhook delivery checks the delivery status.
- **Tool calls by agents:** idempotency key `"{run_id}:{llm_tool_call_id}"`, so a replayed graph step never executes the same tool twice.

## 9. Tenant context propagation

The tenant is resolved once at the edge and then carried explicitly or through context variables. No code path reads a tenant id from user-controlled input other than the identity headers.

```mermaid
flowchart LR
  Headers["Gateway headers"] --> Principal["Principal (contextvar)"]
  Principal --> DbTx["DB transaction: SET LOCAL app.tenant_id"]
  Principal --> RedisKeys["Redis keys and stream fields"]
  Principal --> Logs["Logs, spans, metrics"]
  RedisKeys --> WorkerCtx["Worker / executor: rebuild context from message"]
  WorkerCtx --> DbTx
```

- **Principal:** built by the Identity Context Adapter ([LLD 01](r0/01-identity-and-tenancy.md)) and stored in the contextvar `agent_hub.identity.current_principal`.
- **Database:** `store.session.tenant_session(tenant_id)` opens a transaction and runs `SELECT set_config('app.tenant_id', :tenant_id, true)` (transaction-local). Repositories accept only sessions created by this factory. Without the setting, RLS returns no rows (fail closed).
- **Redis:** every stream message carries `tenant_id`; tenant-scoped keys include it (`hub:tenant:{tenant_id}:...`).
- **Background processes:** workers and executors read `tenant_id` from the message, load the run or tool call inside a tenant session, and verify that the row's tenant matches the message. A mismatch is a security event: the message is dead-lettered and an audit entry is written.
- **Observability:** `tenant_id`, `run_id`, `request_id` are bound to the structlog context and set as span attributes.

## 9a. Request ID lifecycle

Every HTTP request has a request id, distinct from `run_id` and `trace_id`: it identifies one hop at the gateway, not the (possibly hours-long) run it creates. It is the join key between a client's support ticket, the Hub's access logs, and the audit log.

- **Source:** the gateway's `X-Request-Id` header ([LLD 01 section 3](r0/01-identity-and-tenancy.md)), validated against `^[A-Za-z0-9._:-]{1,128}$`. If absent or invalid, the api process generates `req_<ULID>` and uses that instead; an invalid value is never trusted or logged verbatim (logged as `request_id_rejected` and replaced).
- **Response:** every HTTP response, including SSE, sets `X-Request-Id` to the effective value (generated or echoed) and includes it in the error envelope's `error.request_id` ([section 7](#error-envelope)).
- **Stored on the resource it creates:** `runs.request_id` and `tool_calls.request_id` (DDL in [shared/90](shared/90-data-model.md)) hold the request id of the HTTP call that created the row, so any resource can be traced back to the originating request without scanning logs. `approvals.request_id` copies the value from the tool call it was raised for. These are returned in the corresponding API resources (Run, Tool call, Approval) and therefore also appear in webhook payloads ([LLD 17](r1/17-async-jobs-webhooks.md)) without a separate column on `webhook_deliveries`.
- **Carried through the queues:** `hub:runs` and `hub:tools` stream messages carry a `request_id` field alongside `traceparent` ([LLD 03 section 3.3](r0/03-run-manager-and-queue.md), [LLD 12 section 3.2](r1/12-tool-executor.md)), so workers and the tool-executor can bind it before the originating HTTP request has necessarily finished.
- **Origin vs. current request:** a run or tool call is often advanced by a *different* request than the one that created it (worker-driven steps have no HTTP request at all; an approval decision resumes a run from a separate request). The field stored on the row and threaded through `RunContext` ([LLD 05](r0/05-agent-worker-runtime.md)) is always the **origin** request id. The request id of whatever triggered a later transition (for example an approver's `POST /v1/approvals/{id}/decision`) is logged and audited under its own request, and cross-referenced through `approvals.tool_call_id` / `approvals.run_id` rather than overwriting the origin value. See [LLD 14 section 6](r1/14-approvals-hitl.md) for the resume case.
- **Forwarded outbound:** the Model Client includes `request_id` in the `metadata` sent to LiteLLM ([LLD 06 section 3.3](r0/06-model-client.md)); the tool-executor's OpenAPI adapter and the webhook dispatcher send it as `X-Request-Id` to tool targets and webhook receivers ([LLD 12](r1/12-tool-executor.md), [LLD 17](r1/17-async-jobs-webhooks.md)) so downstream systems can correlate a single Hub action across services.
- **Audit and observability:** every `audit_log` row has a `request_id` column ([LLD 16](r1/16-audit-log.md)); it is bound to the structlog context and set as the `hub.request_id` span attribute in every process, not only `api` ([LLD 07](r0/07-observability.md)).

## 10. Configuration

- **Process settings:** environment variables loaded by `common.settings.Settings` (pydantic-settings), prefix `HUB_`. Full list in [shared/91-config-and-specs.md](shared/91-config-and-specs.md).
- **Static config files:** `config/model_aliases.yaml`, `config/role_mapping.yaml`, platform agent specs in `config/agents/`. Loaded at startup and on `SIGHUP`.
- **Tenant config:** `tenant_settings` table, cached in-process for 30 s; invalidated through the Redis pub/sub channel `hub:config:invalidate`.
- **Secrets:** LiteLLM keys, tool credentials and webhook secrets are encrypted at rest with AES-256-GCM. The key-encryption key comes from `HUB_KEK` (from a secret store in production) and supports rotation through a key id prefix on every ciphertext.

## 11. Concurrency and transactions

- All I/O is async. CPU-heavy work (JSON Schema validation of large payloads, hashing) stays small; no thread pools in R0/R1 except where libraries require them.
- State changes use conditional updates (`UPDATE ... WHERE id = :id AND status = ANY(:allowed)`) instead of row locks; zero affected rows means the transition lost a race and must be re-read.
- Cross-store consistency (Postgres plus Redis) uses the order "commit Postgres first, then publish to Redis". Consumers tolerate a missing or duplicate message: the run row is the source of truth, and the worker maintenance loop re-enqueues `queued` runs that have no stream message after 60 s (see [LLD 03](r0/03-run-manager-and-queue.md)).

## 12. Testing strategy (all components)

- **Unit:** pure logic (state machine, policy rules, guards, schema conversion).
- **Integration:** Postgres and Redis via testcontainers; LiteLLM mocked with `respx`, plus a contract test suite against a real LiteLLM container in CI nightly.
- **Tenancy suite:** for every repository, writes as tenant A and asserts that tenant B (and a session without a tenant) reads nothing. Runs on every PR.
- **End-to-end:** Compose stack, scripted gateway headers, real LiteLLM with a cheap model alias.
- **Chaos (R0 exit criterion):** kill a worker mid-run and assert resume from checkpoint on another worker.


## R2 amendment

`knowledge-worker` consumes `hub:ingest`. New packages are `context`, `registry`, `knowledge`; run-tree storage stays under `store`. Framework imports remain in the API package. The knowledge process is optional and requires the document service and an allowed embedding alias.
