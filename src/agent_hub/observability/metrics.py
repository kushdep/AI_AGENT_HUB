"""All Hub metrics are declared here (LLD 07 section 3.3). Other modules import these objects."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300)

# api (LLD 02)
http_requests_total = Counter("hub_http_requests_total", "HTTP requests", ["route", "method", "status"])
http_request_duration_seconds = Histogram(
    "hub_http_request_duration_seconds", "HTTP request duration", ["route"], buckets=BUCKETS
)
sse_connections = Gauge("hub_sse_connections", "Open SSE connections")
sse_events_sent_total = Counter("hub_sse_events_sent_total", "SSE events written")

# identity and tenancy (LLD 01)
auth_failures_total = Counter("hub_auth_failures_total", "Authentication failures", ["reason"])
tenant_resolve_cache_hits_total = Counter("hub_tenant_resolve_cache_hits_total", "Tenant cache hits")
llm_key_provision_total = Counter("hub_llm_key_provision_total", "LiteLLM key provisioning", ["result"])

# runs (LLD 03)
runs_created_total = Counter("hub_runs_created_total", "Runs created", ["tenant_id", "mode"])
runs_finished_total = Counter("hub_runs_finished_total", "Runs finished", ["tenant_id", "status", "agent"])
run_queue_wait_seconds = Histogram("hub_run_queue_wait_seconds", "Queue wait", buckets=BUCKETS)
run_duration_seconds = Histogram("hub_run_duration_seconds", "Run duration", ["agent"], buckets=BUCKETS)
admission_rejected_total = Counter(
    "hub_admission_rejected_total", "Admission rejections", ["tenant_id", "reason"]
)
runs_deferred_total = Counter("hub_runs_deferred_total", "Runs deferred at the tenant concurrency limit")
runs_recovered_total = Counter("hub_runs_recovered_total", "Runs recovered", ["reason"])
stream_pending = Gauge("hub_stream_pending", "Pending entries in a consumer group", ["stream"])

# events (LLD 04)
events_published_total = Counter("hub_events_published_total", "Events published", ["type"])
event_publish_seconds = Histogram("hub_event_publish_seconds", "Publish latency", buckets=BUCKETS)
event_archive_failures_total = Counter("hub_event_archive_failures_total", "Archive batches dropped")
fanout_streams = Gauge("hub_fanout_streams", "Run streams read by the fan-out")
fanout_subscribers = Gauge("hub_fanout_subscribers", "Fan-out subscribers")
fanout_overflow_total = Counter("hub_fanout_overflow_total", "Subscribers dropped on overflow")

# worker (LLD 05)
worker_active_runs = Gauge("hub_worker_active_runs", "Runs executing in this process")
worker_slots_free = Gauge("hub_worker_slots_free", "Free execution slots in this process")
graph_node_duration_seconds = Histogram(
    "hub_graph_node_duration_seconds", "Graph node duration", ["graph", "node"], buckets=BUCKETS
)
graph_compile_total = Counter("hub_graph_compile_total", "Graph compilations")
hub_react_tool_calls_per_run = Histogram(
    "hub_react_tool_calls_per_run", "Tool calls per ReAct run", buckets=BUCKETS
)
hub_react_loop_iterations = Histogram("hub_react_loop_iterations", "ReAct loop iterations", buckets=BUCKETS)
hub_react_budget_exhausted_total = Counter(
    "hub_react_budget_exhausted_total", "ReAct runs that exhausted tool budget"
)

# llm (LLD 06)
llm_calls_total = Counter("hub_llm_calls_total", "LLM calls", ["alias", "status"])
llm_ttft_seconds = Histogram("hub_llm_ttft_seconds", "Time to first token", ["alias"], buckets=BUCKETS)
llm_latency_seconds = Histogram("hub_llm_latency_seconds", "Time to last token", ["alias"], buckets=BUCKETS)
llm_tokens_total = Counter("hub_llm_tokens_total", "LLM tokens", ["tenant_id", "alias", "direction"])
llm_cost_usd_total = Counter("hub_llm_cost_usd_total", "LLM cost in USD", ["tenant_id", "alias"])

# observability (LLD 07)
langfuse_export_errors_total = Counter("hub_langfuse_export_errors_total", "Langfuse export errors")

# approvals (LLD 14)
approvals_total = Counter("hub_approvals_total", "Approval decisions", ["decision"])
approval_decision_seconds = Histogram(
    "hub_approval_decision_seconds",
    "Time from request to decision",
    buckets=(60, 300, 900, 3600, 14400, 86400),
)

# guardrails (LLD 15)
guard_findings_total = Counter("hub_guard_findings_total", "Guard findings", ["guard", "stage", "action"])
guard_seconds = Histogram("hub_guard_seconds", "Guard latency", ["guard"])
guard_errors_total = Counter("hub_guard_errors_total", "Guards that raised or timed out")

# audit (LLD 16)
audit_writes_total = Counter("hub_audit_writes_total", "Audit rows written", ["action", "outcome"])
audit_write_seconds = Histogram("hub_audit_write_seconds", "Audit write latency", buckets=BUCKETS)
audit_write_failures_total = Counter("hub_audit_write_failures_total", "Audit rows lost after retries")
audit_chain_verify_failures_total = Counter("hub_audit_chain_verify_failures_total", "Audit chain mismatches")

# webhooks (LLD 17)
webhook_deliveries_total = Counter(
    "hub_webhook_deliveries_total", "Webhook delivery attempts", ["event", "result"]
)
webhook_delivery_seconds = Histogram(
    "hub_webhook_delivery_seconds", "Webhook delivery latency", buckets=BUCKETS
)
webhook_backlog = Gauge("hub_webhook_backlog", "Pending and delayed webhook deliveries")
webhook_subscriptions_disabled_total = Counter(
    "hub_webhook_subscriptions_disabled_total", "Webhook subscriptions disabled", ["reason"]
)

queue_runnable_depth = Gauge("hub_queue_runnable_depth", "Queued and pending runs across tenant streams")

graph_node_tokens_total = Counter(
    "hub_graph_node_tokens_total", "Model tokens by graph role", ["graph", "node", "level", "direction"]
)
graph_node_cost_usd_total = Counter(
    "hub_graph_node_cost_usd_total", "Model cost by graph role", ["graph", "node", "level"]
)
