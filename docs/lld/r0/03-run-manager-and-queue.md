# LLD 03: Run Manager and Queue

**Release:** R0 (approval states used from R1). **Status:** Draft.
**HLD component:** Run Manager. **Patterns:** #84 Asynchronous Task Queue, #69 Checkpoint and Resume, #70 Retry with Backoff, #74 Bounded Autonomy (run limits).

## 1. Purpose and scope

**In scope**
- The run lifecycle state machine and the only code allowed to change `runs.status`.
- Admission control: per-tenant rate, queue depth and concurrency.
- The Redis Streams queue `hub:runs`, worker claim protocol, leases, heartbeats.
- Crash recovery, orphan recovery, delayed re-queue, retries, timeouts, cancellation.

**Out of scope**
- Executing graphs ([LLD 05](05-agent-worker-runtime.md)).
- Event format ([LLD 04](04-run-event-bus.md)).
- Approval decisions ([LLD 14](../r1/14-approvals-hitl.md)); this doc only defines the `waiting_approval` transitions.

## 2. Responsibilities and module

`agent_hub.runs`:

```
runs/
  models.py         # Run, RunStatus, RunMode, RunError
  state_machine.py  # allowed transitions, transition()
  manager.py        # RunManager (used by api and worker)
  admission.py      # rate / depth / concurrency checks (Redis Lua)
  queue.py          # RunQueue: XADD, delayed set, stream message codec
  leases.py         # run lease + tenant slot Lua scripts
  maintenance.py    # orphan recovery, delayed mover, stale inflight cleanup
```

## 3. Interfaces

### 3.1 State machine

```mermaid
stateDiagram-v2
  [*] --> queued: create_run
  queued --> running: worker claims
  queued --> cancelled: cancel
  running --> succeeded: graph finished
  running --> failed: non-retryable error, timeout, attempts exhausted
  running --> cancelled: cancel flag observed
  running --> waiting_approval: graph interrupt (R1)
  running --> queued: retryable error or worker lost (attempt + 1)
  waiting_approval --> queued: approval decided (resume)
  waiting_approval --> cancelled: cancel
  succeeded --> [*]
  failed --> [*]
  cancelled --> [*]
```

| From | To | Trigger | Side effects |
|------|----|---------|--------------|
| (none) | queued | `create_run` | insert row, add to inflight set, XADD `start`, event `run.queued` |
| queued | running | worker claim | `started_at` (first time), `attempt`, `worker_id`; event `run.started` |
| queued | cancelled | cancel API | event `run.cancelled`; remove from inflight |
| running | succeeded | graph end | `output`, `usage`, `finished_at`; event `run.completed` |
| running | failed | error / timeout | `error`; event `run.failed` |
| running | cancelled | cancel flag | event `run.cancelled` |
| running | waiting_approval | interrupt | release lease and slot; event `run.waiting_approval` |
| running | queued | retryable error / worker lost | `attempt + 1`, `available_at`; event `run.recovered` |
| waiting_approval | queued | approval decided | XADD `resume`; event `run.resumed` |
| waiting_approval | cancelled | cancel API | approval marked `cancelled`; event `run.cancelled` |

Every transition is a conditional update:

```sql
UPDATE runs SET status = :to, ... , updated_at = now()
WHERE id = :run_id AND status = ANY(:allowed_from)
RETURNING *;
```

Zero rows means another actor won the race; the caller re-reads the row and acts on the current state.

### 3.2 RunManager

```python
class RunManager:
    async def create_run(self, p: Principal, *, agent_id: str, session_id: str | None,
                         input: RunInput, mode: RunMode, metadata: dict[str, str],
                         idempotency_key: str | None) -> Run: ...
    async def cancel_run(self, p: Principal, run_id: str, reason: str | None) -> Run: ...
    async def resume_run(self, tenant_id: str, run_id: str, approval_id: str) -> Run: ...   # R1

    # worker-side
    async def claim(self, msg: RunMessage, worker_id: str) -> ClaimResult: ...
    async def complete(self, ctx: RunCtx, output: RunOutput, usage: Usage) -> None: ...
    async def fail(self, ctx: RunCtx, error: RunError) -> None: ...       # decides retry vs failed
    async def mark_cancelled(self, ctx: RunCtx) -> None: ...
    async def wait_for_approval(self, ctx: RunCtx, approval_id: str) -> None: ...   # R1
```

`ClaimResult` is one of `Claimed(run, attempt)`, `Duplicate` (lease held elsewhere), `NotRunnable(status)` (terminal or cancelled), `Deferred` (tenant at concurrency limit).

### 3.3 Stream message

`XADD hub:runs MAXLEN ~ 1000000 * <fields>`

| Field | Example | Notes |
|-------|---------|-------|
| `run_id` | `run_01jd...` | |
| `tenant_id` | `ten_01jd...` | verified against the row on claim |
| `kind` | `start` / `resume` | `resume` carries `approval_id` |
| `attempt` | `1` | |
| `approval_id` | `apr_01jd...` | `resume` only |
| `enqueued_at` | `1763271001123` | epoch ms, for queue-wait metrics |
| `request_id` | `req_01jd...` | copied from `runs.request_id` (origin request); not updated on resume. Bound by the worker before any logging ([LLD 00 section 9a](../00-overview.md#9a-request-id-lifecycle)) |
| `traceparent` | W3C trace context | links worker span to the API trace |

Consumer group: `workers`, created with `XGROUP CREATE hub:runs workers $ MKSTREAM` by the migrate process.

## 4. Data model

Owned table: `runs` (DDL in [shared/90](../shared/90-data-model.md)). Columns used here: `status`, `attempt`, `max_attempts` (default 3), `worker_id`, `available_at`, `enqueued_at`, `started_at`, `finished_at`, `cancel_requested_at`, `idempotency_key`, `request_id`, `error`.

### Redis keys

| Key | Type | TTL | Purpose |
|-----|------|-----|---------|
| `hub:runs` | stream | MAXLEN ~1M | run queue (group `workers`) |
| `hub:runs:delayed` | zset | - | member = encoded message, score = due epoch ms |
| `hub:run:{run_id}:lease` | string (worker id) | 30 s, refreshed every 10 s | exclusive execution |
| `hub:run:{run_id}:cancel` | string (reason) | 24 h | cancel flag |
| `hub:tenant:{tenant_id}:running` | zset | - | member = run_id, score = lease expiry ms (concurrency slots) |
| `hub:tenant:{tenant_id}:inflight` | zset | - | member = run_id, score = created ms (queued + running + waiting) |
| `hub:tenant:{tenant_id}:rate:{epoch_minute}` | counter | 120 s | runs created per minute |
| `hub:lock:maintenance` | string | 30 s | single maintenance leader |

## 5. Algorithms

### 5.1 Admission (api, inside `create_run`)

Executed as one Lua script so the checks are atomic:

```lua
-- KEYS[1]=rate key, KEYS[2]=inflight zset ; ARGV: max_per_min, max_inflight, run_id, now_ms
local n = redis.call('INCR', KEYS[1])
if n == 1 then redis.call('EXPIRE', KEYS[1], 120) end
if n > tonumber(ARGV[1]) then return {0, 'rate'} end
if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[2]) then
  redis.call('DECR', KEYS[1]); return {0, 'depth'}
end
redis.call('ZADD', KEYS[2], ARGV[4], ARGV[3])
return {1, 'ok'}
```

`max_inflight = max_concurrent_runs + max_queued_runs`. On success the run row is inserted and committed, then the message is added with XADD. If the insert fails, the inflight entry is removed.

### 5.2 Claim (worker)

```mermaid
sequenceDiagram
  participant W as Worker
  participant R as Redis
  participant DB as Postgres
  W->>R: XREADGROUP workers COUNT n BLOCK 5000 hub:runs
  R-->>W: message(run_id, tenant_id, kind, attempt)
  W->>R: acquire tenant slot (Lua)
  alt tenant at limit
    W->>R: ZADD hub:runs:delayed (now + backoff), XACK
  else slot acquired
    W->>R: SET lease NX EX 30
    alt lease held by another worker
      W->>R: release slot, XACK (duplicate)
    else lease acquired
      W->>DB: UPDATE runs SET status=running WHERE status IN (queued)
      alt 0 rows (cancelled or terminal)
        W->>R: release lease and slot, XACK
      else claimed
        W->>W: execute run, heartbeat every 10 s
      end
    end
  end
```

- **Tenant slot acquire (Lua):** `ZREMRANGEBYSCORE key 0 now`, then `ZADD` only if `ZCARD < max_concurrent_runs`. Expired scores clean up slots held by dead workers.
- **Deferral backoff:** 500 ms, doubling up to 10 s, with 20 % jitter. Deferral does not increase `attempt`.
- **Heartbeat (every 10 s):** refresh the lease only if its value equals this worker (Lua compare-and-expire), refresh the slot score, and `XCLAIM hub:runs workers <self> 0 <msg_id> JUSTID` to reset the message idle time so recovery does not steal a healthy long run.
- **Finish:** update the run, publish the terminal event, then `DEL lease`, `ZREM` slot and inflight, `XACK`.

### 5.3 Crash recovery

Each worker runs every 15 s: `XAUTOCLAIM hub:runs workers <self> 60000 0-0 COUNT 10`.

For each reclaimed message:
1. If the lease key still exists, another worker is alive; leave the message (it will heartbeat).
2. Otherwise load the run (tenant session):
   - `running` and `attempt < max_attempts`: transition `running -> queued` with `attempt + 1`, emit `run.recovered`, then claim it normally. The graph resumes from its last checkpoint (same `thread_id`, invoked with `None` input).
   - `running` and attempts exhausted: `failed` with `WORKER_LOST`.
   - `queued`: claim normally.
   - terminal, cancelled or waiting: `XACK`.

### 5.4 Maintenance loop (one leader)

The worker that acquires `hub:lock:maintenance` (SET NX EX 30, renewed) runs:

| Task | Interval | Action |
|------|----------|--------|
| Delayed mover | 1 s | Lua: `ZRANGEBYSCORE hub:runs:delayed 0 now LIMIT 0 200`, XADD each, ZREM (atomic; safe on all workers, but leader-only reduces load) |
| Orphan queued runs | 30 s | `SELECT * FROM hub_find_stale_queued_runs(interval '60 seconds')`; re-XADD each |
| Stale inflight cleanup | 5 min | For inflight members older than `max_run_duration_s + 10 min`, check the run row; remove terminal ones |
| Approval expiry (R1) | 60 s | See [LLD 14](../r1/14-approvals-hitl.md) |

`hub_find_stale_queued_runs` is a `SECURITY DEFINER` function owned by `hub_platform` that returns only `(tenant_id, run_id, attempt)`; it is the only cross-tenant read in the worker.

### 5.5 Retries and timeouts

| Error class | Examples | Action |
|-------------|----------|--------|
| Retryable infrastructure | Postgres or Redis connection loss, LiteLLM 5xx after client retries, checkpointer write failure | `running -> queued`, `attempt + 1`, `available_at = now + 2^attempt s` (via delayed set); `failed` when attempts are exhausted |
| Non-retryable | `VALIDATION_ERROR`, `TENANT_BUDGET_EXCEEDED`, `MODEL_CONTENT_FILTERED`, `GUARDRAIL_BLOCKED`, `MAX_STEPS_EXCEEDED`, graph bug (unhandled exception) | `failed` |
| Timeout | wall clock over `max_run_duration_s` (tenant) or agent `limits.timeout_s`, whichever is lower | `failed` with `RUN_TIMEOUT` |
| Worker lost | process killed | recovery path above |

### 5.6 Cancellation

- **API:** `queued` or `waiting_approval` runs transition directly to `cancelled`. `running` runs get `SET hub:run:{id}:cancel <reason> EX 86400` and `cancel_requested_at`.
- **Worker:** checks the flag before every graph node (node wrapper, [LLD 05](05-agent-worker-runtime.md)) and every 0.5 s while streaming model tokens. On detection it stops the graph, transitions to `cancelled`, and emits `run.cancelled`. Checkpoints are kept so the session can continue with a new run.

## 6. LangGraph

Not applicable; see [LLD 05](05-agent-worker-runtime.md) for how the worker resumes a graph.

## 7. Configuration

| Env var | Default | Purpose |
|---------|---------|---------|
| `HUB_WORKER_CONCURRENCY` | 20 | Runs executed concurrently per worker process |
| `HUB_RUN_LEASE_TTL_S` | 30 | Lease TTL |
| `HUB_RUN_HEARTBEAT_S` | 10 | Heartbeat interval |
| `HUB_RUN_RECLAIM_IDLE_MS` | 60000 | XAUTOCLAIM min idle time |
| `HUB_RUN_MAX_ATTEMPTS` | 3 | Default `max_attempts` |
| `HUB_RUNS_STREAM_MAXLEN` | 1000000 | Approximate trim length |

Tenant limits come from `tenant_settings` ([LLD 01](01-identity-and-tenancy.md)).

## 8. Errors, retries and idempotency

- `create_run` with an `Idempotency-Key` that matches an existing run returns it without re-admitting.
- Every consumer step is idempotent: duplicate stream messages are absorbed by the lease and the conditional update.
- Commit-then-publish ordering: a crash between commit and XADD is repaired by the orphan task within about 60 s.

## 9. Observability

- **Metrics:** `hub_runs_created_total{mode}`, `hub_runs_finished_total{status,agent}`, `hub_run_queue_wait_seconds` (histogram), `hub_run_duration_seconds{agent}`, `hub_runs_active` (gauge per process), `hub_admission_rejected_total{reason}`, `hub_runs_deferred_total`, `hub_runs_recovered_total`, `hub_stream_pending{stream}` (from `XPENDING`), `hub_stream_lag{stream}`.
- **Spans:** `hub.run.claim`, `hub.run.execute` (child of the API trace via `traceparent`), `hub.run.transition` events on the span.
- **Logs:** every transition logs `run_id`, `tenant_id`, `from`, `to`, `attempt`, `worker_id`.

## 10. Tests and open questions

**Tests**
- State machine property tests: no transition leaves a terminal state; concurrent cancel and complete resolve to one terminal state.
- Kill a worker mid-run: the run resumes on another worker with `attempt = 2` and no duplicated events beyond the recovery marker.
- Tenant at concurrency limit: other tenants' runs are not delayed (fairness test with two tenants).
- Orphan repair: crash between commit and XADD.

**Open questions**
1. Fairness: a single stream with deferral is simple but a heavy tenant can still fill the stream. Do we need per-tenant streams with round-robin consumption before R4?
2. Should `waiting_approval` runs count against `max_concurrent_runs`? Current design: they count toward inflight (depth), not running slots.


## R2 amendment

`waiting_children` is an active/inflight state that holds no execution slot. Its transitions are running → waiting_children → queued, or waiting_children → cancelled. A resume can carry `reason=children_done`; it needs no approval row. Root row locking serializes spawn/cancel/fan-in. Duplicate deliveries acquire the lease before the slot, so a duplicate cannot release the live worker's slot. See [LLD 32](../r2/32-child-runs.md).
