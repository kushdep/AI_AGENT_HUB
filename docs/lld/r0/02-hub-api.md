# LLD 02: Hub API

**Release:** R0 (R1 endpoints listed in their own docs). **Status:** Draft.
**HLD component:** Hub API.

## 1. Purpose and scope

**In scope (R0)**
- Session and run endpoints, including SSE streaming and event replay.
- Run cancellation.
- Read-only agent listing and tenant settings.
- Platform admin endpoints: tenants, settings, agent enablement, key rotation.
- Health, readiness and metrics on an internal port.

**Out of scope**
- Tool, approval, job, webhook and audit endpoints (R1, see [13](../r1/13-direct-tool-api.md), [14](../r1/14-approvals-hitl.md), [16](../r1/16-audit-log.md), [17](../r1/17-async-jobs-webhooks.md)).
- WebSocket transport (R3, with the embed SDK). SSE covers R0 and R1.

## 2. Responsibilities and module

`agent_hub.api` owns the FastAPI application: routing, request validation, authentication dependencies ([LLD 01](01-identity-and-tenancy.md)), error mapping ([LLD 00 section 7](../00-overview.md)), and the SSE relay. Business logic lives in `runs`, `tenancy` and `events`; routers stay thin.

```
api/
  app.py            # create_app(): routers, middleware, exception handlers, lifespan (pools, fan-out)
  deps/             # auth, tenant_session, pagination, idempotency
  sse.py            # SSE response helper, heartbeat
  routers/
    sessions.py runs.py events.py agents.py settings.py admin.py health.py
```

**Middleware order:** request id → OpenTelemetry → access log → body size limit (1 MiB, configurable) → exception mapping.

**Request id middleware:** reads and validates `X-Request-Id` ([LLD 01 section 3](01-identity-and-tenancy.md)), falling back to a generated `req_<ULID>`, binds it to the structlog context, and sets `X-Request-Id` on every response (JSON, SSE and error responses alike) to the effective value. Full lifecycle: [LLD 00 section 9a](../00-overview.md#9a-request-id-lifecycle).

## 3. Interfaces (HTTP)

All `/v1` routes require the gateway identity ([LLD 01 section 3](01-identity-and-tenancy.md)). Role column shows the minimum Hub role.

### 3.1 Endpoint summary

| Method | Path | Role | Description |
|--------|------|------|-------------|
| POST | `/v1/sessions` | hub.user | Create a chat session with an agent |
| GET | `/v1/sessions` | hub.user | List own sessions (admins: all, with `?user_id=`) |
| GET | `/v1/sessions/{session_id}` | hub.user | Get a session |
| GET | `/v1/sessions/{session_id}/messages` | hub.user | Conversation history |
| DELETE | `/v1/sessions/{session_id}` | hub.user | Archive a session |
| POST | `/v1/sessions/{session_id}/runs` | hub.user | Start a run in a session (JSON or SSE) |
| POST | `/v1/runs` | hub.user | Start a session-less run (single-shot) |
| GET | `/v1/runs` | hub.user | List runs (`session_id`, `status`, `agent_id` filters) |
| GET | `/v1/runs/{run_id}` | hub.user | Get a run |
| GET | `/v1/runs/{run_id}/events` | hub.user | Replay or stream events (JSON or SSE) |
| POST | `/v1/runs/{run_id}/cancel` | hub.user | Cancel a run |
| GET | `/v1/agents` | hub.user | Agents enabled for the tenant |
| GET | `/v1/agents/{agent_id}` | hub.user | Agent details (current version summary) |
| GET | `/v1/settings` | hub.admin | Tenant settings (read-only for tenants) |
| POST | `/admin/v1/tenants` | hub.platform_admin | Provision a tenant |
| GET | `/admin/v1/tenants/{tenant_id}` | hub.platform_admin | Get a tenant |
| PATCH | `/admin/v1/tenants/{tenant_id}` | hub.platform_admin | Update name or status (`active`, `suspended`) |
| PUT | `/admin/v1/tenants/{tenant_id}/settings` | hub.platform_admin | Replace tenant settings |
| POST | `/admin/v1/tenants/{tenant_id}/agents/{agent_id}/enable` | hub.platform_admin | Enable an agent, provision its LiteLLM key |
| POST | `/admin/v1/tenants/{tenant_id}/agents/{agent_id}/disable` | hub.platform_admin | Disable an agent, revoke its key |
| POST | `/admin/v1/tenants/{tenant_id}/agents/{agent_id}/keys/rotate` | hub.platform_admin | Rotate the LiteLLM key |

**Ownership rule:** a `hub.user` can only read and act on sessions and runs where `user_id` equals their own. `hub.admin` can access all sessions and runs in the tenant. Resources of other users return `404` (not `403`) to avoid disclosing existence.

### 3.2 Sessions

`POST /v1/sessions`

```json
{ "agent_id": "agt_01jd...", "title": "Q3 pipeline review", "metadata": { "dashboard_id": "sales-q3" } }
```

`201 Created`

```json
{
  "id": "ses_01jd...",
  "agent_id": "agt_01jd...",
  "user_id": "u-4821",
  "title": "Q3 pipeline review",
  "status": "active",
  "metadata": { "dashboard_id": "sales-q3" },
  "active_run_id": null,
  "created_at": "2026-11-16T05:30:00.123Z",
  "last_active_at": "2026-11-16T05:30:00.123Z"
}
```

- `agent_id` must be enabled for the tenant (`404 AGENT_NOT_FOUND` otherwise).
- `metadata`: max 16 keys, string values up to 256 chars. Passed to the agent as context.
- `DELETE` sets `status = archived`; new runs return `422 INVALID_STATE_TRANSITION`. Checkpoints are deleted by the nightly job after `event_retention_days`.

`GET /v1/sessions/{session_id}/messages?limit=50&cursor=` returns user inputs and final assistant messages, rebuilt from `runs.input` and `runs.output` (not from checkpoints):

```json
{ "data": [
    { "run_id": "run_01jd...", "role": "user", "content": "Summarize Q3 pipeline", "created_at": "..." },
    { "run_id": "run_01jd...", "role": "assistant", "content": "Q3 pipeline is ...", "created_at": "..." }
  ], "next_cursor": null }
```

### 3.3 Runs

`POST /v1/sessions/{session_id}/runs` (headers: optional `Idempotency-Key`; `Accept: text/event-stream` for streaming)

```json
{
  "input": { "message": "Summarize the Q3 pipeline by region" },
  "metadata": { "trigger": "dashboard-button" },
  "options": { "cancel_on_disconnect": false }
}
```

- `input.message`: 1 to 32,000 characters. Attachments arrive in R2.
- One active run per session (`queued`, `running`, `waiting_approval`). A second run returns `409 CONFLICT` with `details.active_run_id`.

**JSON response (`Accept: application/json`):** `201 Created` with the Run object.

**SSE response (`Accept: text/event-stream`):** `200 OK`, the first event is `run.queued`, then all run events until a terminal event, then the stream closes.

`POST /v1/runs` takes the same body plus `"agent_id"` and creates a session-less run (`session_id = null`, thread id `"{tenant_id}:{run_id}"`).

**Run object**

```json
{
  "id": "run_01jd...",
  "session_id": "ses_01jd...",
  "agent_id": "agt_01jd...",
  "agent_version": 3,
  "user_id": "u-4821",
  "request_id": "req_01jd...",
  "mode": "stream",
  "status": "running",
  "input": { "message": "Summarize the Q3 pipeline by region" },
  "output": null,
  "error": null,
  "usage": { "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "llm_calls": 0 },
  "attempt": 1,
  "last_event_seq": 4,
  "created_at": "2026-11-16T05:30:01.000Z",
  "started_at": "2026-11-16T05:30:01.120Z",
  "finished_at": null,
  "links": { "self": "/v1/runs/run_01jd...", "events": "/v1/runs/run_01jd.../events" }
}
```

- `request_id`: the id of the HTTP request that created the run (origin request id); unrelated to any later request that cancels it or decides an approval on it. See [LLD 00 section 9a](../00-overview.md#9a-request-id-lifecycle).
- `mode`: `stream` or `async` (R1 jobs) or `event` / `scheduled` (R3).
- `status`: `queued`, `running`, `waiting_approval` (R1), `succeeded`, `failed`, `cancelled` (state machine in [LLD 03](03-run-manager-and-queue.md)).
- `output` on success: `{ "message": "...", "structured": { ... } | null }`.
- `error` on failure: `{ "code": "MODEL_TIMEOUT", "message": "...", "retryable": false }`.

### 3.4 Events

`GET /v1/runs/{run_id}/events?after_seq=0&limit=500`

- **JSON:** returns `{ "data": [Event...], "next_after_seq": 37, "terminal": false }`.
- **SSE:** streams from `after_seq` (or the `Last-Event-ID` header, which takes precedence) and stays open until the terminal event.
- Event envelope and types: [LLD 04](04-run-event-bus.md).
- Events older than the Redis retention window are served from the Postgres archive. `assistant.delta` events are not archived; replay of an archived run returns the coalesced `assistant.message` instead.

### 3.5 SSE framing

```
id: 5
event: assistant.delta
data: {"id":"run_01jd...:5","run_id":"run_01jd...","seq":5,"type":"assistant.delta","ts":"2026-11-16T05:30:02.010Z","payload":{"text":"Q3 pipeline "}}

: ping

id: 12
event: run.completed
data: {...}

```

- `id` is the event `seq`, so browsers and SDKs reconnect with `Last-Event-ID`.
- A comment heartbeat (`: ping`) is sent after 15 s without events.
- Response headers: `Cache-Control: no-cache`, `X-Accel-Buffering: no`, `Connection: keep-alive`.
- After the terminal event the server closes the stream.
- **Client disconnect:** the run continues unless `options.cancel_on_disconnect` is true, in which case the handler calls the cancel path.
- The relay reads through the per-process event fan-out ([LLD 04 section 4.3](04-run-event-bus.md)), not one Redis connection per client.

### 3.6 Cancel

`POST /v1/runs/{run_id}/cancel` with optional `{ "reason": "user pressed stop" }`.

| Current status | Result |
|----------------|--------|
| `queued`, `waiting_approval` | Transitions to `cancelled` immediately; `200` with the run |
| `running` | Sets the cancel flag; `202` with `status: running` and `cancel_requested: true`; the worker emits `run.cancelled` within one node boundary or 2 s of token streaming |
| terminal | `422 INVALID_STATE_TRANSITION` |

### 3.7 Admin

`POST /admin/v1/tenants`

```json
{
  "external_ref": "ams-tenant-8812",
  "name": "Acme Motors",
  "settings": { "max_concurrent_runs": 50 },
  "litellm": { "max_budget_usd": 2000, "budget_duration": "30d" }
}
```

`201` returns `{ "id": "ten_01jd...", "external_ref": "...", "status": "active", ... }`. The handler creates the tenant row, default settings, and the LiteLLM team in that order; failures after the row insert leave the tenant in `status = provisioning` and the call can be retried with the same `Idempotency-Key`.

### 3.8 Health

Served on the internal port (`HUB_INTERNAL_PORT`, default 9000), not exposed to the gateway:
- `GET /healthz`: process is alive.
- `GET /readyz`: Postgres, Redis and (worker only) LiteLLM `/health/liveliness` reachable within 1 s.
- `GET /metrics`: Prometheus.

## 4. Data model

The API reads and writes `sessions`, `runs`, `run_events` (archive) and the admin tables through repositories. DDL: [shared/90-data-model.md](../shared/90-data-model.md).

## 5. Sequence diagrams

### 5.1 Start a streaming run

```mermaid
sequenceDiagram
  participant C as ClientViaGateway
  participant A as HubAPI
  participant RM as RunManager
  participant DB as Postgres
  participant Q as RedisRuns
  participant F as EventFanout
  C->>A: POST /v1/sessions/{id}/runs (Accept SSE)
  A->>RM: create_run(principal, session, input, idem_key)
  RM->>DB: admission checks + INSERT run (queued)
  RM->>Q: XADD hub:runs + publish run.queued
  RM-->>A: Run
  A->>F: subscribe(run_id, after_seq=0)
  F-->>A: run.queued, run.started, deltas...
  A-->>C: SSE events
  F-->>A: run.completed
  A-->>C: final event, close stream
```

### 5.2 Reconnect after a dropped connection

```mermaid
sequenceDiagram
  participant C as Client
  participant A as HubAPI
  participant F as EventFanout
  participant PG as PostgresArchive
  C->>A: GET /v1/runs/{id}/events, Last-Event-ID 41
  A->>F: subscribe(run_id, after_seq=41)
  alt events still in Redis
    F-->>A: seq 42..n
  else expired from Redis
    A->>PG: SELECT run_events WHERE seq > 41
    PG-->>A: archived events
    A->>F: continue live if run not terminal
  end
  A-->>C: SSE from seq 42
```

### 5.3 Admission rejected

```mermaid
sequenceDiagram
  participant C as Client
  participant A as HubAPI
  participant RM as RunManager
  C->>A: POST runs
  A->>RM: create_run
  RM-->>A: AdmissionRejected(rate or queue limit)
  A-->>C: 429 RATE_LIMITED, Retry-After
```

## 6. LangGraph

Not applicable (the API never runs graphs).

## 7. Configuration

| Env var | Default | Purpose |
|---------|---------|---------|
| `HUB_API_PORT` | 8080 | Gateway-facing listener |
| `HUB_INTERNAL_PORT` | 9000 | Health and metrics |
| `HUB_MAX_BODY_BYTES` | 1048576 | Request body limit |
| `HUB_SSE_HEARTBEAT_S` | 15 | Heartbeat interval |
| `HUB_SSE_MAX_CONNECTIONS` | 5000 | Per api replica; beyond this `503` |
| `HUB_UVICORN_WORKERS` | 1 | Scale with replicas instead of in-process workers |

## 8. Errors, retries and idempotency

Endpoint-specific codes, in addition to the shared ones:

| HTTP | Code | When |
|------|------|------|
| 404 | `SESSION_NOT_FOUND`, `RUN_NOT_FOUND`, `AGENT_NOT_FOUND` | Missing, other tenant, or other user |
| 409 | `CONFLICT` | Active run exists in the session |
| 422 | `INVALID_STATE_TRANSITION` | Cancel a finished run; run in archived session |
| 422 | `INPUT_TOO_LARGE` | `input.message` over the limit |
| 429 | `RATE_LIMITED` | Admission rejected |

- `Idempotency-Key` on run creation maps to `runs.idempotency_key`; a replay returns the original run (and, for SSE, streams it from `seq` 0).
- The API never retries run creation itself; clients retry with the same key.

## 9. Observability

- **Spans:** FastAPI auto-instrumentation plus `hub.run.create`, `hub.sse.stream` (duration = connection lifetime, attribute `hub.events_sent`).
- **Metrics:** `hub_http_requests_total{route,method,status}`, `hub_http_request_duration_seconds{route}`, `hub_sse_connections` (gauge), `hub_sse_events_sent_total`.
- **Logs:** one access log line per request with `request_id`, `tenant_id`, `route`, `status`, `duration_ms`.

## 10. Tests and open questions

**Tests**
- Contract tests generated from the OpenAPI schema (Schemathesis).
- SSE: ordering, heartbeat, reconnect with `Last-Event-ID`, archive fallback.
- Ownership: user A cannot see user B's sessions in the same tenant.
- Load: 2,000 concurrent SSE connections per replica with synthetic events.

**Open questions**
1. Should tenant admins be able to change some of their own settings (for example `approval_mode`) instead of platform admins only?
2. Message history: is the rebuilt view from runs enough for dashboards, or do clients need tool-call details in history?
