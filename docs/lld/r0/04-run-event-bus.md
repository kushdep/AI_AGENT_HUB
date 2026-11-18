# LLD 04: Run Event Bus

**Release:** R0 (tool, approval and guardrail event types used from R1). **Status:** Draft.
**HLD component:** Run Event Bus.

## 1. Purpose and scope

**In scope**
- The event envelope and catalog of event types.
- Sequence numbering, the per-run Redis stream, retention and trimming.
- The publisher used by api and worker, the archiver to Postgres, and the per-process fan-out reader used by SSE.
- Replay semantics.

**Out of scope**
- Webhook delivery of events ([LLD 17](../r1/17-async-jobs-webhooks.md)); webhooks subscribe to a subset of these types.

## 2. Responsibilities and module

```
events/
  envelope.py    # Event model, EventType enum, payload models
  publisher.py   # EventPublisher (Lua: seq + XADD), delta batching
  archiver.py    # batch insert into run_events
  reader.py      # read_range(), archive fallback
  fanout.py      # EventFanout: multiplexed XREAD for many runs in one process
```

## 3. Interfaces

### 3.1 Envelope

```json
{
  "id": "run_01jd...:7",
  "run_id": "run_01jd...",
  "seq": 7,
  "type": "tool.completed",
  "ts": "2026-11-16T05:30:04.512Z",
  "payload": { }
}
```

- `seq` starts at 1 and increases by exactly 1 per published event for a run, across workers and attempts.
- `tenant_id` is kept in the Redis entry and the archive row but is not sent to clients.
- Payloads are validated by Pydantic models; unknown fields are rejected at publish time.

### 3.2 Event types

| Type | Release | Payload | Archived |
|------|---------|---------|----------|
| `run.queued` | R0 | `{ mode, attempt }` | yes |
| `run.started` | R0 | `{ attempt, agent_version }` | yes |
| `run.recovered` | R0 | `{ attempt, reason: "worker_lost" or "retryable_error", error_code? }` | yes |
| `run.waiting_approval` | R1 | `{ approval_id }` | yes |
| `run.resumed` | R1 | `{ approval_id, decision }` | yes |
| `run.completed` | R0 | `{ output: { message, structured? }, usage }` | yes (terminal) |
| `run.failed` | R0 | `{ error: { code, message, retryable } }` | yes (terminal) |
| `run.cancelled` | R0 | `{ reason? }` | yes (terminal) |
| `step.started` / `step.completed` | R0 | `{ node, step }` | yes; only if the agent spec sets `emit_steps: true` |
| `assistant.delta` | R0 | `{ message_id, text }` | no |
| `assistant.message` | R0 | `{ message_id, text, structured? }` | yes |
| `tool.started` | R1 | `{ tool_call_id, tool, args_preview }` | yes |
| `tool.completed` | R1 | `{ tool_call_id, tool, duration_ms, result_preview }` | yes |
| `tool.failed` | R1 | `{ tool_call_id, tool, error }` | yes |
| `approval.required` | R1 | `{ approval_id, tool, args, reason, expires_at }` | yes |
| `approval.resolved` | R1 | `{ approval_id, decision, decided_by }` | yes |
| `guardrail.triggered` | R1 | `{ guard, stage: "input" or "output" or "tool_output", action, summary }` | yes |
| `usage` | R0 | `{ alias, model, input_tokens, output_tokens, cost_usd? }` | yes |
| `warning` | R0 | `{ code, message }` (non-fatal) | yes |

**Terminal types:** `run.completed`, `run.failed`, `run.cancelled`. `run.waiting_approval` is not terminal; SSE streams stay open with heartbeats until a terminal event or client disconnect.

**Previews:** `args_preview` and `result_preview` are truncated to 2 KB and pass through output redaction ([LLD 15](../r1/15-guardrails.md)). Full values live in `tool_calls` ([LLD 12](../r1/12-tool-executor.md)).

### 3.3 Publisher

```python
class EventPublisher(Protocol):
    async def publish(self, tenant_id: str, run_id: str, type: EventType, payload: BaseModel) -> int: ...  # returns seq
    def delta_writer(self, tenant_id: str, run_id: str, message_id: str) -> DeltaWriter: ...

class DeltaWriter(Protocol):
    async def write(self, text: str) -> None: ...   # buffered
    async def flush(self) -> None: ...
```

Publish is one Lua script, so sequence assignment and append are atomic even when api and worker publish to the same run:

```lua
-- KEYS[1]=hub:run:{id}:seq  KEYS[2]=hub:run:{id}:events
-- ARGV: tenant_id, type, ts, payload_json, maxlen, terminal(0/1), ttl_s
local seq = redis.call('INCR', KEYS[1])
redis.call('XADD', KEYS[2], 'MAXLEN', '~', ARGV[5], '0-' .. seq,
           'tenant_id', ARGV[1], 'type', ARGV[2], 'ts', ARGV[3], 'payload', ARGV[4])
if ARGV[6] == '1' then
  redis.call('EXPIRE', KEYS[1], ARGV[7]); redis.call('EXPIRE', KEYS[2], ARGV[7])
end
return seq
```

- Stream entry ids are `0-<seq>`, so `XRANGE key (0-<after_seq> +` reads exactly the events after a sequence number, and `XREAD ... 0-<last>` continues from there.
- **Delta batching:** `DeltaWriter` flushes every 50 ms or 64 characters, whichever comes first, to keep Redis writes bounded during token streaming.

### 3.4 Archiver

Archived types (see table) are queued in memory by the publisher and inserted into `run_events` in batches (every 500 ms or 100 events, and synchronously before a terminal event is published). The api writes its own events (`run.queued`, cancellations of queued runs) directly in the same transaction as the run change.

If the archive insert fails, the batch is retried 3 times; after that the events remain only in Redis (their 24 h retention), a `warning` is logged, and `hub_event_archive_failures_total` increments. Run state is unaffected.

### 3.5 Fan-out reader (api)

One SSE connection per Redis connection does not scale to thousands of streams. Each api process runs an `EventFanout`:

```python
class EventFanout:
    async def subscribe(self, tenant_id: str, run_id: str, after_seq: int) -> AsyncIterator[Event]: ...
```

- Maintains `run_id -> (last_seq, subscribers)` for runs with at least one local subscriber.
- `N` reader tasks (default 4) each own a shard of runs and loop on `XREAD BLOCK 1000 COUNT 100 STREAMS k1 ... kn id1 ... idn` (up to 500 streams per call), dispatching entries to subscriber queues.
- A new subscriber first reads its backlog with `XRANGE` (or the archive, see below), then joins live delivery; duplicates at the join point are dropped by `seq`.
- Slow subscribers: each subscriber queue holds up to 1,000 events; on overflow the subscriber is disconnected with a final SSE comment `: overflow`, and the client reconnects with `Last-Event-ID`.

## 4. Data model

| Store | Key / table | Notes |
|-------|-------------|-------|
| Redis | `hub:run:{run_id}:events` (stream) | MAXLEN ~20,000; EXPIRE 24 h after a terminal event |
| Redis | `hub:run:{run_id}:seq` (counter) | same TTL |
| Postgres | `run_events` | `(tenant_id, run_id, seq)` primary key, `type`, `ts`, `payload jsonb`; partitioned monthly by `ts`; RLS; retention `event_retention_days` (tenant setting) |

DDL in [shared/90](../shared/90-data-model.md).

## 5. Sequence diagrams

### 5.1 Publish and stream

```mermaid
sequenceDiagram
  participant W as Worker
  participant P as EventPublisher
  participant R as Redis
  participant AR as Archiver
  participant F as EventFanout
  participant A as SSEHandler
  W->>P: publish(tool.completed)
  P->>R: EVAL publish.lua (INCR + XADD 0-seq)
  R-->>P: seq 9
  P->>AR: enqueue for archive
  F->>R: XREAD BLOCK (many streams)
  R-->>F: entry 0-9
  F-->>A: Event seq 9
  A-->>A: write SSE frame
  AR->>AR: batch INSERT run_events
```

### 5.2 Replay with archive fallback

```mermaid
sequenceDiagram
  participant A as Handler
  participant RD as Reader
  participant R as Redis
  participant PG as Postgres
  A->>RD: read_range(run, after_seq=41)
  RD->>R: XRANGE events (0-41 +
  alt stream exists and first entry seq is 42
    R-->>RD: entries
  else stream missing or trimmed past 42
    RD->>PG: SELECT run_events WHERE run_id AND seq > 41 ORDER BY seq
    PG-->>RD: archived rows (no deltas)
  end
  RD-->>A: events
```

When falling back to the archive, missing `assistant.delta` events are expected; the archived `assistant.message` carries the full text.

## 6. LangGraph

Graph nodes publish through `GraphDeps.events` ([LLD 05](05-agent-worker-runtime.md)); LangGraph's own streaming is used only inside the worker and mapped to these types.

## 7. Configuration

| Env var | Default | Purpose |
|---------|---------|---------|
| `HUB_EVENTS_STREAM_MAXLEN` | 20000 | Per-run stream trim |
| `HUB_EVENTS_TTL_S` | 86400 | Retention after terminal |
| `HUB_EVENTS_DELTA_FLUSH_MS` | 50 | Delta batching |
| `HUB_FANOUT_READERS` | 4 | Reader tasks per api process |
| `HUB_FANOUT_SUBSCRIBER_BUFFER` | 1000 | Per-subscriber queue size |

## 8. Errors, retries and idempotency

- If `publish` fails (Redis unavailable), the worker retries with backoff for up to 10 s; after that the run fails with `DEPENDENCY_UNAVAILABLE` (retryable class, see [LLD 03](03-run-manager-and-queue.md)).
- Recovery after a worker crash may republish an event that was already published (for example `assistant.message` of a node that re-ran). Clients must treat events as at-least-once and de-duplicate by `message_id` / `tool_call_id`; `seq` itself never repeats.

## 9. Observability

- **Metrics:** `hub_events_published_total{type}`, `hub_event_publish_seconds`, `hub_event_archive_failures_total`, `hub_fanout_streams` (gauge), `hub_fanout_subscribers` (gauge), `hub_fanout_overflow_total`.
- **Spans:** publishing is recorded as span events (not child spans) on the current node span to avoid trace bloat.

## 10. Tests and open questions

**Tests**
- Concurrent publishers (api + worker) never produce duplicate or out-of-order `seq`.
- Fan-out with 5,000 subscribers across 2,000 runs; latency p99 under 100 ms from publish to SSE write.
- Archive fallback after Redis TTL expiry.

**Open questions**
1. Should `assistant.delta` be archived for audit of streamed content, at a storage cost?
2. Is 24 h Redis retention enough for clients that reconnect late, given the archive fallback lacks deltas?


## R2 amendment

Add `run.waiting_children`, `child.started` and `child.completed`. Waiting events are nonterminal; SSE stays open. Child lifecycle events are published on the parent stream and advance its durable cursor. Children retain their own token streams. Resume messages are signals; graphs read child results from the tenant repository.
