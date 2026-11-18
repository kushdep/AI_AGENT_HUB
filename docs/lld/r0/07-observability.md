# LLD 07: Observability

**Release:** R0 (tracing, metrics, logs); evals and regression gates in R4. **Status:** Draft.
**HLD component:** Tracing & Metrics. **Pattern:** #76 Observability and Evaluation (tracing part).

## 1. Purpose and scope

**In scope**
- OpenTelemetry tracing across api, worker, tool-executor and webhook-dispatcher, including trace propagation through Redis.
- Prometheus metrics conventions and the full metric catalog for R0 and R1.
- Structured logging fields and redaction.
- Langfuse integration for LLM traces.
- Dashboards and alert rules for R0.

**Out of scope**
- The Eval Service, golden sets and LLM-as-judge (R2 router evals, R4 regression gates).

## 2. Responsibilities and module

```
observability/
  tracing.py     # OTel setup, propagation helpers for Redis messages
  metrics.py     # metric registry (all metrics defined in one place)
  logging.py     # structlog config, context binding, redaction processor
  langfuse.py    # callback handler factory with redaction and sampling
```

All metrics are declared in `metrics.py` so names and labels stay consistent; other modules import metric objects, never create them.

## 3. Interfaces

### 3.1 Trace structure

```mermaid
flowchart TB
  Http["http POST /v1/sessions/{id}/runs (api)"] --> Create["hub.run.create"]
  Create --> Enq["hub.run.enqueue"]
  Enq -.->|"traceparent in stream message (span link)"| Exec["hub.run.execute (worker)"]
  Exec --> Node1["hub.graph.node prepare"]
  Exec --> Node2["hub.graph.node call_model"]
  Node2 --> Llm["hub.llm.call"]
  Exec --> Node3["hub.graph.node tools (R1)"]
  Node3 --> Tool["hub.tool.call"]
  Tool -.->|"traceparent in hub:tools message"| ToolExec["hub.tool.execute (tool-executor)"]
```

- **Propagation through Redis:** producers inject W3C `traceparent` / `tracestate` into stream message fields; consumers start a new root span with a **link** to the producer context (not a parent), because a run can outlive the request by hours.
- **Common span attributes:** `hub.tenant_id`, `hub.run_id`, `hub.agent_id`, `hub.agent_version`, `hub.request_id`, `hub.attempt`. User identity only as `hub.user_id_hash`.
- **No content in spans:** prompts, completions, tool arguments and results never go into OTel attributes.

```python
def inject_trace(fields: dict[str, str]) -> None: ...
def start_consumer_span(name: str, fields: Mapping[str, str], **attrs) -> AbstractContextManager[Span]: ...
```

### 3.2 Metrics conventions

- Prefix `hub_`, base units (seconds, bytes), `_total` for counters.
- **Label budget:** `tenant_id` is allowed only on the metrics marked T below (bounded by tenant count, a few hundred). Never `run_id`, `user_id` or `session_id` as labels; use exemplars (trace id) instead.
- Histograms use buckets `0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300`.

### 3.3 Metric catalog (R0 and R1)

| Metric | Type | Labels | Source doc |
|--------|------|--------|------------|
| `hub_http_requests_total` | counter | route, method, status | 02 |
| `hub_http_request_duration_seconds` | histogram | route | 02 |
| `hub_sse_connections` | gauge | - | 02 |
| `hub_auth_failures_total` | counter | reason | 01 |
| `hub_runs_created_total` (T) | counter | tenant_id, mode | 03 |
| `hub_runs_finished_total` (T) | counter | tenant_id, status, agent | 03 |
| `hub_run_queue_wait_seconds` | histogram | - | 03 |
| `hub_run_duration_seconds` | histogram | agent | 03 |
| `hub_admission_rejected_total` (T) | counter | tenant_id, reason | 03 |
| `hub_runs_recovered_total` | counter | reason | 03 |
| `hub_stream_pending` | gauge | stream | 03 |
| `hub_events_published_total` | counter | type | 04 |
| `hub_fanout_subscribers` | gauge | - | 04 |
| `hub_worker_active_runs` | gauge | - | 05 |
| `hub_graph_node_duration_seconds` | histogram | graph, node | 05 |
| `hub_llm_calls_total` | counter | alias, status | 06 |
| `hub_llm_ttft_seconds` | histogram | alias | 06 |
| `hub_llm_latency_seconds` | histogram | alias | 06 |
| `hub_llm_tokens_total` (T) | counter | tenant_id, alias, direction | 06 |
| `hub_llm_cost_usd_total` (T) | counter | tenant_id, alias | 06 |
| `hub_tool_calls_total` | counter | tool, status, caller | 12 (R1) |
| `hub_tool_duration_seconds` | histogram | tool | 12 (R1) |
| `hub_circuit_state` | gauge | tool | 12 (R1) |
| `hub_policy_decisions_total` | counter | decision, reason | 11 (R1) |
| `hub_approvals_pending` (T) | gauge | tenant_id | 14 (R1) |
| `hub_approval_decision_seconds` | histogram | decision | 14 (R1) |
| `hub_guardrail_triggers_total` | counter | guard, stage, action | 15 (R1) |
| `hub_webhook_deliveries_total` | counter | status | 17 (R1) |
| `hub_webhook_delivery_latency_seconds` | histogram | - | 17 (R1) |

### 3.4 Logging

JSON lines to stdout via structlog.

| Field | Always | Notes |
|-------|--------|-------|
| `ts`, `level`, `msg`, `logger` | yes | |
| `service` | yes | `agent-hub` |
| `process` | yes | `api`, `worker`, `tool-executor`, `webhook-dispatcher` |
| `version` | yes | image tag |
| `trace_id`, `span_id` | when in a span | |
| `request_id` | yes | origin request id in `api`; worker, tool-executor and webhook-dispatcher bind the origin id carried on the run or tool call row / stream message ([LLD 00 section 9a](../00-overview.md#9a-request-id-lifecycle)); absent only for maintenance-loop activity with no originating request |
| `tenant_id`, `run_id`, `agent_id`, `tool_call_id` | when known | bound via contextvars |
| `user_id_hash` | when known | never the raw user id |

**Redaction processor:** drops keys named `authorization`, `api_key`, `password`, `secret`, `token`, `key_ciphertext`; masks values matching key patterns (`sk-...`, bearer tokens); truncates any string field over 2 KB. Message content (prompts, tool args) is logged only at `DEBUG`, which is disabled in production.

### 3.5 Langfuse

- The worker attaches a Langfuse LangChain callback handler to each graph invocation:
  - `trace_id` equals the OTel trace id of `hub.run.execute`, so both systems can be cross-referenced.
  - `session_id` is the Hub session id (or run id), `user_id` is the hashed user id.
  - Tags `tenant:<id>`, `agent:<id>@<version>`.
- **Redaction before export:** messages pass through the same PII redaction used by output guardrails ([LLD 15](../r1/15-guardrails.md)) when the tenant setting `trace_content` is `redacted` (default). Tenants can choose `none` (metadata only) or `full`.
- **Sampling:** `HUB_LANGFUSE_SAMPLE_RATE` (default 1.0 in R0; expected 0.1 at scale), always 1.0 for failed runs (decided at run end by flushing buffered spans only when needed).
- Langfuse is optional: if `HUB_LANGFUSE_HOST` is unset, the handler is not attached.

## 4. Data model

No Hub tables. External stores: Prometheus TSDB, OTel collector backend (Tempo or Jaeger), Langfuse (its own Postgres and ClickHouse), log storage (Loki or equivalent).

## 5. Sequence diagrams

```mermaid
sequenceDiagram
  participant A as api
  participant R as Redis
  participant W as worker
  participant O as OTelCollector
  participant LF as Langfuse
  A->>A: span hub.run.create
  A->>R: XADD hub:runs (traceparent)
  A->>O: export spans
  R->>W: message
  W->>W: span hub.run.execute (link to api span)
  W->>LF: LLM generations (redacted)
  W->>O: export spans
```

**Failure path:** exporters are asynchronous with bounded queues (OTel batch processor: 2,048 spans, drop on overflow). Observability backends being down never blocks or fails a run; drops are counted in `otelcol_exporter_send_failed_spans` and `hub_langfuse_export_errors_total`.

## 6. LangGraph

Graph nodes are instrumented by the `hub_node` wrapper ([LLD 05](05-agent-worker-runtime.md)); LangChain callbacks feed Langfuse.

## 7. Configuration

| Env var | Default | Purpose |
|---------|---------|---------|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://otel-collector:4317` | Traces and metrics export |
| `OTEL_SERVICE_NAME` | `agent-hub` | |
| `HUB_LOG_LEVEL` | `INFO` | |
| `HUB_LANGFUSE_HOST`, `HUB_LANGFUSE_PUBLIC_KEY`, `HUB_LANGFUSE_SECRET_KEY` | - | Optional Langfuse |
| `HUB_LANGFUSE_SAMPLE_RATE` | 1.0 | Sampling |

Tenant setting `trace_content`: `none`, `redacted` (default), `full`.

## 8. Dashboards and alerts (R0)

**Dashboards:** Runs (rate, status mix, queue wait, duration by agent), LLM (TTFT, latency, tokens, cost by tenant), Streams (pending, lag, recovered runs), API (RPS, p95, 4xx/5xx), SSE (connections, overflow).

| Alert | Condition | Severity |
|-------|-----------|----------|
| Queue backlog | `hub_stream_pending{stream="hub:runs"} > 1000` for 5 min | warning |
| Queue wait | p95 `hub_run_queue_wait_seconds` > 10 s for 10 min | warning |
| Run failure rate | failed / finished > 10 % for 10 min | critical |
| LLM errors | `hub_llm_calls_total{status!="ok"}` ratio > 5 % for 5 min | critical |
| Recovered runs spike | `rate(hub_runs_recovered_total[5m]) > 1` | warning |
| Auth failures | `rate(hub_auth_failures_total[5m]) > 5` | warning (possible misconfigured gateway token) |

**Initial SLO targets:** API availability 99.9 %; queue wait p95 under 2 s; time to first SSE event p95 under 500 ms (excluding model latency).

## 9. Errors, retries and idempotency

Not applicable beyond the non-blocking export rule above.

## 10. Tests and open questions

**Tests**
- Trace propagation test: one run produces a connected trace (api span linked from worker span) in an in-memory exporter.
- Redaction tests for logs and Langfuse payloads.
- Metric label cardinality check in CI (fails if a forbidden label is used).

**Open questions**
1. Which trace and log backends exist today (Tempo, Jaeger, Loki, Elastic)?
2. Default `trace_content` for external tenants: `redacted` or `none`?
