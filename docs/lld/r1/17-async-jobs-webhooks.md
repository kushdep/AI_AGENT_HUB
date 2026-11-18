# LLD 17: Async Jobs and Webhooks

**Release:** R1. **Status:** Draft.
**HLD component:** Async Jobs API. **HLD flow:** Async job (HLD section 6.2). **Patterns:** #84 Asynchronous Task Queue, #72 Idempotent Execution, #70 Retry with Backoff.

## 1. Purpose and scope

**In scope**
- Jobs: fire-and-forget agent runs for back-office work (reports, enrichment, bulk CRM updates).
- Webhook subscriptions per tenant, signed deliveries, the outbox, retries, disabling, delivery logs.
- The `webhook-dispatcher` process.

**Out of scope**
- Inbound events and schedules (R3 Event Ingestor and Scheduler; they reuse the run path with `mode = event | scheduled`).
- Per-run callback URLs (deliberately not supported: all callbacks go through registered, verified subscriptions).

## 2. Responsibilities and module

```
jobs/
  router.py         # /v1/jobs (thin layer over RunManager)
webhooks/
  router.py         # /v1/webhooks, deliveries
  service.py        # subscriptions, secrets
  outbox.py         # WebhookOutbox.enqueue (in caller's transaction)
  dispatcher/
    main.py         # process bootstrap
    consumer.py     # hub:webhooks stream + delayed zset
    sender.py       # signed HTTP POST via egress client
  signing.py
```

## 3. Interfaces

### 3.1 Jobs

A job is a run with `mode = "async"`. There is no separate job table; `job_id` equals `run_id`.

| Method | Path | Role | Description |
|--------|------|------|-------------|
| POST | `/v1/jobs` | hub.user | Create a job |
| GET | `/v1/jobs/{run_id}` | hub.user | Same representation as `GET /v1/runs/{id}` |
| POST | `/v1/jobs/{run_id}/cancel` | hub.user | Same as run cancel |
| GET | `/v1/jobs?status=&agent_id=&label=` | hub.user | Lists runs with `mode = async` |

`POST /v1/jobs` (header `Idempotency-Key` strongly recommended):

```json
{
  "agent_id": "agt_01jd...",
  "input": { "message": "Enrich all accounts created yesterday with industry and size" },
  "session_id": null,
  "labels": { "batch": "2026-11-16-enrich" },
  "priority": "normal",
  "deadline_s": 3600,
  "metadata": { "requested_by": "nightly-ops" }
}
```

| Field | Notes |
|-------|-------|
| `priority` | `normal` or `low`. Low-priority jobs are admitted only when the tenant uses under 50 % of `max_concurrent_runs` (keeps interactive chat responsive) |
| `deadline_s` | Overrides `max_run_duration_s` up to `max_job_duration_s` (tenant setting, default 3600) |
| `labels` | Up to 8 string pairs, filterable and included in webhook payloads |

Response: `202 Accepted` with the Run object (`status: queued`) and `Location: /v1/jobs/{run_id}`. Completion is observed via `GET`, `GET /v1/runs/{id}/events` (SSE also works), or webhooks.

### 3.2 Webhook subscriptions

| Method | Path | Role | Description |
|--------|------|------|-------------|
| POST | `/v1/webhooks` | hub.admin | Create; returns the signing secret once |
| GET | `/v1/webhooks` | hub.admin | List |
| GET | `/v1/webhooks/{id}` | hub.admin | Detail with health (`consecutive_failures`, `disabled_reason`) |
| PATCH | `/v1/webhooks/{id}` | hub.admin | Update `events`, `filters`, `enabled` |
| POST | `/v1/webhooks/{id}/rotate-secret` | hub.admin | New secret; the old one stays valid for 24 h (both signatures sent) |
| DELETE | `/v1/webhooks/{id}` | hub.admin | Delete |
| POST | `/v1/webhooks/{id}/test` | hub.admin | Send a `webhook.test` event |
| GET | `/v1/webhooks/{id}/deliveries?status=` | hub.admin | Delivery log (30 days) |
| POST | `/v1/webhooks/{id}/deliveries/{delivery_id}/redeliver` | hub.admin | Manual redelivery |

```json
POST /v1/webhooks
{
  "url": "https://crm.internal.example.com/hooks/agent-hub",
  "events": ["run.completed", "run.failed", "approval.required", "tool_call.completed"],
  "filters": { "agent_ids": ["agt_01jd..."], "modes": ["async"], "labels": { "batch": "*" } },
  "description": "CRM job results"
}
```

Response includes `"secret": "whsec_..."` (32 random bytes, base64url), stored encrypted under `HUB_KEK`.

### 3.3 Event catalog (webhooks)

| Event | Source | Payload `data` |
|-------|--------|----------------|
| `run.completed` | Run Manager | Run object (output included up to 64 KB; otherwise `output_truncated: true`) |
| `run.failed` | Run Manager | Run object with `error` |
| `run.cancelled` | Run Manager | Run object |
| `run.waiting_approval` | Run Manager | Run summary + `approval_ids` |
| `approval.required` | Approvals Service | Approval object |
| `approval.resolved` | Approvals Service | Approval object |
| `tool_call.completed` / `tool_call.failed` | Tool Executor (direct calls only) | Tool call resource |
| `webhook.test` | Webhooks | `{}` |

Streaming events (`assistant.delta`, `step.*`) are never sent as webhooks.

### 3.4 Delivery format

```
POST <url>
Content-Type: application/json
User-Agent: AgentHub-Webhooks/1
X-Hub-Event: run.completed
X-Hub-Delivery: whd_01jd...
X-Hub-Timestamp: 1763271001
X-Request-Id: req_01jd...
X-Hub-Signature: v1=5f2c...e9,v1=a811...04

{"id":"whd_01jd...","event":"run.completed","tenant_id":"ten_01jd...","created_at":"2026-11-16T05:30:01Z","data":{...}}
```

- `signature = hex(hmac_sha256(secret, f"{timestamp}.{raw_body}"))`. Two `v1=` values appear during secret rotation.
- `X-Request-Id` is the **origin** request id of the run, job or tool call the event is about (not a new id per delivery attempt), so a receiver can correlate a webhook with the request its own system originally made to the Hub ([LLD 00 section 9a](../00-overview.md#9a-request-id-lifecycle)). It is absent for events with no single originating request (none in R1).
- Receivers should reject timestamps older than 5 minutes and deduplicate by `X-Hub-Delivery` (deliveries are at-least-once).
- Success: any 2xx within 10 s. Redirects are not followed.

## 4. Data model

DDL in [shared/90](../shared/90-data-model.md).

- `webhook_subscriptions`: `id (whk_)`, `tenant_id`, `url`, `events text[]`, `filters jsonb`, `secret_enc`, `secret_prev_enc`, `secret_prev_expires_at`, `enabled`, `disabled_reason`, `consecutive_failures`, `created_by`, timestamps.
- `webhook_deliveries` (the outbox): `id (whd_)`, `tenant_id`, `subscription_id`, `event`, `payload jsonb`, `status` (`pending`, `delivering`, `succeeded`, `failed`, `dead`), `attempt`, `next_attempt_at`, `last_status_code`, `last_error`, `created_at`, `delivered_at`. Partitioned monthly, 30-day retention.

Redis: `hub:webhooks` (stream, group `webhook-dispatchers`), `hub:webhooks:delayed` (zset scored by `next_attempt_at`).

## 5. Sequence diagrams

### 5.1 Outbox and delivery

```mermaid
sequenceDiagram
  participant S as RunManager
  participant OB as WebhookOutbox
  participant DB as Postgres
  participant R as Redis
  participant D as Dispatcher
  participant T as Receiver
  S->>DB: BEGIN, run to succeeded
  S->>OB: enqueue(tenant, run.completed, data)
  OB->>DB: match subscriptions, insert webhook_deliveries (pending)
  S->>DB: COMMIT
  S->>R: XADD hub:webhooks delivery ids
  R->>D: XREADGROUP
  D->>DB: pending -> delivering (conditional)
  D->>T: signed POST (10 s timeout)
  alt 2xx
    D->>DB: succeeded, reset consecutive_failures
  else error or timeout
    D->>DB: attempt+1, next_attempt_at, failed
    D->>R: ZADD hub:webhooks:delayed
  end
  D->>R: XACK
```

### 5.2 Retry schedule and disabling

- Backoff after attempts 1 to 6: 1 min, 5 min, 15 min, 1 h, 6 h, 24 h (with 10 % jitter). After the 7th failed attempt the delivery is `dead`.
- `410 Gone` from the receiver disables the subscription immediately. Other 4xx are retried like 5xx (receivers often misconfigure temporarily).
- 50 consecutive failed attempts across deliveries disable the subscription (`disabled_reason = "consecutive_failures"`), emit `webhook.disabled` to audit, and stop enqueuing new deliveries. Re-enabling resets the counter; dead deliveries can be redelivered manually.

### 5.3 Failure paths

| Case | Behavior |
|------|----------|
| Commit succeeded but `XADD` failed | Maintenance leader sweeps `webhook_deliveries` with `status = pending AND created_at < now() - 30s` (SECURITY DEFINER function, like stale runs) and re-enqueues |
| Dispatcher crashes mid-delivery | Message redelivered via XAUTOCLAIM; `delivering` rows older than 60 s are retried (receiver dedupes) |
| Receiver slow | 10 s timeout; per-subscription concurrency limit 10 to protect receivers and dispatcher |
| URL resolves to a private address | Delivery fails with `WEBHOOK_URL_BLOCKED` unless allowlisted; also validated at subscription creation |

## 6. LangGraph

Not applicable. The worker's finalize path calls `RunManager.complete`, which enqueues webhooks in the same transaction.

## 7. Configuration and security

| Setting | Default | Notes |
|---------|---------|-------|
| `HUB_WEBHOOK_TIMEOUT_S` | 10 | Per attempt |
| `HUB_WEBHOOK_CONCURRENCY` | 200 | Per dispatcher process |
| `HUB_EGRESS_ALLOW_PRIVATE` | empty | Shared with the tool executor; needed for internal receivers |
| `max_webhooks` (tenant) | 20 | Subscriptions per tenant |
| `max_job_duration_s` (tenant) | 3600 | Job deadline cap |

URL rules: `https` only (plain `http` only for allowlisted internal hosts), no credentials in the URL, port 443 or allowlisted ports, DNS checked at send time to prevent rebinding.

## 8. Errors

| Code | HTTP | Meaning |
|------|------|---------|
| `WEBHOOK_NOT_FOUND` | 404 | Unknown subscription |
| `WEBHOOK_URL_INVALID` | 400 | Scheme, credentials, port |
| `WEBHOOK_URL_BLOCKED` | 400 | Resolves to a blocked range |
| `WEBHOOK_LIMIT_REACHED` | 409 | `max_webhooks` exceeded |

Job creation reuses run errors (`AGENT_NOT_FOUND`, `RATE_LIMITED`, `INPUT_TOO_LARGE`, idempotency errors).

## 9. Observability

- Metrics: `hub_webhook_deliveries_total{event,result}`, `hub_webhook_delivery_seconds`, `hub_webhook_backlog` (pending + delayed), `hub_webhook_subscriptions_disabled_total`.
- Spans: `hub.webhook.deliver` linked to the run trace.
- Alert: backlog above 10,000 for 10 minutes.

## 10. Tests and open questions

**Tests**
- Signature verification sample code (Python and TypeScript) tested against the signer.
- Outbox atomicity: rollback of the run update produces no delivery.
- Retry schedule with a fake clock; disable after 50 failures; `410` disables.
- SSRF protections at creation and at send time.

**Open questions**
1. Do consumers need bulk job submission (`POST /v1/jobs:batch` with up to 1,000 inputs) in R1?
2. Should job results larger than 64 KB be stored as a Hub artifact (document service, [D-031](../../hld/decision-log.md)) and delivered as an authorized Hub download link in the webhook instead of being truncated?
