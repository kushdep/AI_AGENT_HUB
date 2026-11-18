# Low-Level Design (LLD)

This folder is the source of truth for the Agent Hub low-level design. It is written release by release; R0/R1 designs and R2 draft contracts are covered here. The high-level design is in [../hld/HLD.md](../hld/HLD.md) and every decision is recorded in [../hld/decision-log.md](../hld/decision-log.md). For a scenario-oriented walkthrough of entry points, agent graphs, tools, failures and recovery, see [../guides/scenario-handbook.md](../guides/scenario-handbook.md).

## Document index

### Cross-cutting

| Doc | Scope | Status |
|-----|-------|--------|
| [00-overview.md](00-overview.md) | Conventions, package layout, processes, IDs, errors, idempotency, tenant context | Draft |

### R0: Foundation

| Doc | Component(s) | Status |
|-----|--------------|--------|
| [r0/01-identity-and-tenancy.md](r0/01-identity-and-tenancy.md) | Identity Context Adapter, Tenant Config & Quotas, LiteLLM key provisioning, RLS | Draft |
| [r0/02-hub-api.md](r0/02-hub-api.md) | Hub API: sessions, runs, events (SSE), cancel, admin endpoints | Draft |
| [r0/03-run-manager-and-queue.md](r0/03-run-manager-and-queue.md) | Run Manager: state machine, admission, Redis queue, recovery, cancellation | Draft |
| [r0/04-run-event-bus.md](r0/04-run-event-bus.md) | Run Event Bus: event envelope, types, per-run streams, replay | Draft |
| [r0/05-agent-worker-runtime.md](r0/05-agent-worker-runtime.md) | Agent Workers, Checkpointer, R0 chat graph | Draft |
| [r0/06-model-client.md](r0/06-model-client.md) | Model Client, LiteLLM integration | Draft |
| [r0/07-observability.md](r0/07-observability.md) | Tracing & Metrics, logging, Langfuse | Draft |

### R1: Tools and a governed single agent

| Doc | Component(s) | Status |
|-----|--------------|--------|
| [r1/10-tool-registry.md](r1/10-tool-registry.md) | Tool & Skill Registry (native, MCP, OpenAPI sources) | Draft, rev 2 |
| [r1/11-policy-engine.md](r1/11-policy-engine.md) | Policy Engine | Draft, rev 2 |
| [r1/12-tool-executor.md](r1/12-tool-executor.md) | Tool Executor (deadlines, cancellation, cache, document-service artifacts) | Draft, rev 2 |
| [r1/13-direct-tool-api.md](r1/13-direct-tool-api.md) | Direct tool execution API | Draft, rev 2 |
| [r1/14-approvals-hitl.md](r1/14-approvals-hitl.md) | Approvals Service (human-in-the-loop) | Draft |
| [r1/15-guardrails.md](r1/15-guardrails.md) | Guardrails | Draft, rev 2 |
| [r1/16-audit-log.md](r1/16-audit-log.md) | Audit Log | Draft, rev 2 |
| [r1/17-async-jobs-webhooks.md](r1/17-async-jobs-webhooks.md) | Async Jobs API, webhook dispatcher | Draft |
| [r1/18-react-agent-template.md](r1/18-react-agent-template.md) | ReAct agent graph template, agent spec v1 | Draft, rev 2 |
| [r1/19-web-search.md](r1/19-web-search.md) | `web.search`: providers, fallback, normalization, admin API | Draft |
| [r1/20-web-retrieval.md](r1/20-web-retrieval.md) | `web.fetch`, Firecrawl and Tavily tools | Draft |

"rev 2" docs carry the tool-suite amendments; the implementation plan is [../implementation/r1-plan.md](../implementation/r1-plan.md).

### R2: Multi-agent and knowledge

Contracts below are drafts with partial implementation. See the [execution ledger](../implementation/r2-r4-status.md) for verification and remaining work.

| Doc | Scope | Status |
|-----|-------|--------|
| [r2/30-agent-registry.md](r2/30-agent-registry.md) | agent registry | Draft contract |
| [r2/31-context-engine.md](r2/31-context-engine.md) | context engine | Draft contract |
| [r2/32-child-runs.md](r2/32-child-runs.md) | child runs | Draft contract |
| [r2/33-router.md](r2/33-router.md) | router | Draft contract |
| [r2/34-orchestrator-and-workflows.md](r2/34-orchestrator-and-workflows.md) | orchestrator and workflows | Draft contract |
| [r2/35-plan-and-execute.md](r2/35-plan-and-execute.md) | plan and execute | Draft contract |
| [r2/36-knowledge-service.md](r2/36-knowledge-service.md) | knowledge service | Draft contract |
| [r2/37-retrievers-and-rag.md](r2/37-retrievers-and-rag.md) | retrievers and rag | Draft contract |
| [r2/38-research-and-skills.md](r2/38-research-and-skills.md) | research and skills | Draft contract |

### R3 and R4

The following designs are **not started**; their scope is in the [implementation plan](../implementation/r2-r4-plan.md).

| Release | Planned LLDs |
|---------|--------------|
| R3 | 40 Memory; 41 Prompt Registry; 42 Partner Ingress; 43 Event Ingestor; 44 Scheduler; 45 MCP; 46 A2A; 47 Sandbox; 48 Embed SDK; 49 Plugins and Adapters |
| R4 | 50 Eval Service; 51 Capacity; 52 Kubernetes; 53 Isolation; 54 Operations |

### Shared reference

| Doc | Scope | Status |
|-----|-------|--------|
| [shared/90-data-model.md](shared/90-data-model.md) | All Postgres tables, RLS policies, indexes; Redis keys and streams; document-service files | Draft, rev 2 |
| [shared/91-config-and-specs.md](shared/91-config-and-specs.md) | Agent spec, tool spec, tenant settings (including `web`), MCP server config, env settings (YAML + JSON Schema) | Draft, rev 2 |
| [shared/92-deployment-compose.md](shared/92-deployment-compose.md) | Docker Compose services, processes, networks, ports, scaling; document-service connection | Draft, rev 2 |

## Doc template

Every component doc follows this structure. Sections that do not apply say so explicitly.

1. **Purpose and scope** - release, what is in scope, what is out of scope
2. **Responsibilities and module** - Python package and what it owns
3. **Interfaces** - HTTP API contracts and/or Python Protocols / ABCs
4. **Data model** - tables, columns, indexes, RLS, Redis keys (canonical DDL lives in [shared/90-data-model.md](shared/90-data-model.md))
5. **Sequence diagrams** - normal path and failure paths (Mermaid)
6. **LangGraph state, nodes and edges** - where relevant
7. **Configuration and spec formats** - canonical schemas live in [shared/91-config-and-specs.md](shared/91-config-and-specs.md)
8. **Errors, retries and idempotency**
9. **Observability** - spans, metrics, log fields
10. **Test strategy and open questions**

## Visual overview

A Canvas (`agent-hub-lld-overview.canvas.tsx`, opened beside the chat in Cursor) summarizes this folder: runtime topology, run state machine, ReAct graph, policy steps, endpoint and table summaries, event types, and the key open questions, with buttons that open each Markdown doc. The Markdown files remain the source of truth.

## Open questions (collected from all docs)

Grouped by who can answer them. Each item links to the doc that raised it; answers should be recorded in that doc and, if they change a decision, in the [decision log](../hld/decision-log.md).

### API gateway and AMS team

1. Exact service token format (static secret or signed JWT) and its rotation process. [01](r0/01-identity-and-tenancy.md)
2. Does the gateway strip client-supplied `X-*` identity headers? [01](r0/01-identity-and-tenancy.md)
3. Does the gateway support unbuffered SSE with long idle timeouts? [01](r0/01-identity-and-tenancy.md)
4. Final list of AMS role names to map in `role_mapping.yaml`. [01](r0/01-identity-and-tenancy.md)
5. Which Docker network the gateway uses, so the `edge` network name can be fixed. [92](shared/92-deployment-compose.md)

### Product and client teams (dashboards, CRM)

6. Is the message history rebuilt from runs enough, or do clients need tool-call details in history? [02](r0/02-hub-api.md)
7. Which CRM and internal APIs become the first native or OpenAPI tools? [10](r1/10-tool-registry.md)
8. Do dashboards need batch tool invocation (`POST /v1/tools:batch`) in R1? [13](r1/13-direct-tool-api.md)
9. Do consumers need bulk job submission (`POST /v1/jobs:batch`) in R1? [17](r1/17-async-jobs-webhooks.md)
10. Should job results over 64 KB be stored as a Hub artifact and delivered as an authorized Hub download link in the webhook instead of being truncated? [17](r1/17-async-jobs-webhooks.md)
11. Do approvers need delegation or group assignment beyond roles in R1? [14](r1/14-approvals-hitl.md)

### Platform, security and compliance

12. Can tenant admins edit a subset of their own settings (`approval_mode`, `tool_rate_limits`, `guardrails_baseline`), or platform admins only? [02](r0/02-hub-api.md), [91](shared/91-config-and-specs.md)
13. Default tool posture for new tenants: deny all until configured, or a starter grant set for read tools? [11](r1/11-policy-engine.md)
14. May tenant admins register their own MCP servers in R1, or platform admins only until the R3 sandbox? [10](r1/10-tool-registry.md)
15. Which internal hosts (CRM, analytics) go on the private egress allowlist? [12](r1/12-tool-executor.md)
16. Required PII entities and locales (for example PAN, Aadhaar). [15](r1/15-guardrails.md)
17. Should the input `injection` guard default to `block` for tenants with write-capable agents? [15](r1/15-guardrails.md)
18. Is an external WORM anchor for the audit chain required in R1? [16](r1/16-audit-log.md)
19. Should audit logs be forwarded to an existing SIEM, and in which format? [16](r1/16-audit-log.md)
20. Default `trace_content` for external tenants: `redacted` or `none`? [07](r0/07-observability.md)
21. Do some customers require a dedicated database (a tenancy tier)? [90](shared/90-data-model.md)

### Document-service team

42. Can the service add list-by-category or an upload idempotency key, so the Hub can reconcile orphaned uploads? [12](r1/12-tool-executor.md)
43. Issue Agent Hub its own `X-API-Key`, and confirm the internal base URL and Docker network name. [92](shared/92-deployment-compose.md)
44. Confirm signed-link TTL behavior and whether `DELETE` is permanent (needed for Hub retention). [12](r1/12-tool-executor.md)

### Infrastructure and operations

22. Which trace and log backends exist today (Tempo, Jaeger, Loki, Elastic)? [07](r0/07-observability.md)
23. Should the Hub share LiteLLM's Prometheus and Grafana instead of running its own? [92](shared/92-deployment-compose.md)
24. Is single-host Compose acceptable for the first production tenants, or is Kubernetes needed before go-live? [92](shared/92-deployment-compose.md)
25. Confirm the production LiteLLM version exposes `x-litellm-response-cost` and the `/team/new`, `/key/generate`, `/key/regenerate` endpoints (the local checkout does). [06](r0/06-model-client.md)
26. Where platform agent specs live long term: the image (`config/agents`) or a Git-synced directory. [91](shared/91-config-and-specs.md)

### Engineering decisions to settle during implementation

27. Per-tenant streams with round-robin consumption before R4, or single stream with deferral? [03](r0/03-run-manager-and-queue.md)
28. Should `waiting_approval` runs count against `max_concurrent_runs` (current design: depth only)? [03](r0/03-run-manager-and-queue.md)
29. Archive `assistant.delta` events for audit of streamed content? [04](r0/04-run-event-bus.md)
30. Is 24 h Redis event retention enough for late reconnects, given the archive lacks deltas? [04](r0/04-run-event-bus.md)
31. Is `durability="sync"` latency acceptable for chat, or should `chat` default to `"async"`? [05](r0/05-agent-worker-runtime.md)
32. Is the partial unique index on active runs per session sufficient against api replica races? [05](r0/05-agent-worker-runtime.md)
33. On budget exhaustion: fail the run, or fall back to a cheaper alias? [06](r0/06-model-client.md)
34. Should grants support time windows (business hours) in R1? [11](r1/11-policy-engine.md)
35. Summarize large tool results with a cheap model, or only truncate (current plan)? [12](r1/12-tool-executor.md)
36. Should `read` tools also require `Idempotency-Key`? [13](r1/13-direct-tool-api.md)
37. Show approver reject notes to the model verbatim, or only "rejected" (current plan)? [14](r1/14-approvals-hitl.md)
38. Is about 1,000 audited writes per second per tenant enough, or batch the hash chain? [16](r1/16-audit-log.md)
39. Should `max_steps` count model calls instead of graph nodes? [18](r1/18-react-agent-template.md)
40. Add per-tool `max_calls_per_run` to the agent spec? [18](r1/18-react-agent-template.md)
41. Partition `runs` from day one, or wait for R4 measurements? [90](shared/90-data-model.md)
