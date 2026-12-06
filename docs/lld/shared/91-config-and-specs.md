# LLD 91: Configuration and Spec Formats

**Release:** R0 + R1. **Status:** Draft, revision 2 (tool-suite amendments).
**Owner of:** Agent Spec, Tool Spec and Tenant Settings schemas; static config file formats; the full `HUB_*` environment variable list.

## 1. Configuration layers

| Layer | Where | Changed by | Reload |
|-------|-------|-----------|--------|
| Process settings | `HUB_*` env vars (pydantic-settings) | Operators (Compose `.env`, secret store) | Restart |
| Static platform config | `config/*.yaml`, `config/agents/*.yaml` (baked into the image or mounted) | Platform team via Git | `SIGHUP` or restart |
| Tenant settings | `tenant_settings.settings` (jsonb) | Platform admins (`/admin/v1`) | 30 s cache + `hub:config:invalidate` |
| Agent specs | `agent_versions.spec` | Platform team (platform agents) and tenant admins (tenant agents, R1) | Immutable per version |
| Tool specs | `tool_specs` | Native sync, MCP sync, OpenAPI import, admins | Registry cache 30 s + `hub:registry:invalidate` |

Specs are authored as YAML and stored as JSON. Every schema below is JSON Schema draft 2020-12; the Pydantic models in `agent_hub.common.specs` are the implementation and the schemas are generated from them (`agent-hub schemas export`), so the two cannot drift. The excerpts here show the contract; the generated files under `schemas/` are authoritative in code.

## 2. Agent Spec (`hub/v1`, kind `Agent`)

```json
{
  "$id": "https://agent-hub/schemas/agent-spec.v1.json",
  "type": "object",
  "required": ["apiVersion", "kind", "metadata", "spec"],
  "additionalProperties": false,
  "properties": {
    "apiVersion": { "const": "hub/v1" },
    "kind": { "const": "Agent" },
    "metadata": {
      "type": "object", "required": ["name", "title"], "additionalProperties": false,
      "properties": {
        "name": { "type": "string", "pattern": "^[a-z][a-z0-9-]{1,62}$" },
        "title": { "type": "string", "maxLength": 120 },
        "description": { "type": "string", "maxLength": 2000 },
        "tags": { "type": "array", "items": { "type": "string" }, "maxItems": 16 }
      }
    },
    "spec": {
      "type": "object", "required": ["graph", "model", "prompt"], "additionalProperties": false,
      "properties": {
        "graph": { "enum": ["chat", "react"] },
        "model": {
          "type": "object", "required": ["alias"], "additionalProperties": false,
          "properties": {
            "alias": { "type": "string" },
            "extra_aliases": { "type": "array", "items": { "type": "string" } },
            "temperature": { "type": "number", "minimum": 0, "maximum": 2 },
            "max_output_tokens": { "type": "integer", "minimum": 1, "maximum": 32000 }
          }
        },
        "prompt": {
          "type": "object", "required": ["system"], "additionalProperties": false,
          "properties": {
            "system": { "type": "string", "maxLength": 20000 },
            "variables": { "type": "array", "items": { "enum": ["tenant_name", "user_id", "now", "client_app"] } }
          }
        },
        "tools": {
          "type": "array", "maxItems": 64,
          "items": { "type": "string", "pattern": "^[a-z][a-z0-9_]*(\\.[a-z0-9_*]+)+(@[0-9]+)?$" }
        },
        "autonomy": { "enum": ["read_only", "supervised", "autonomous_writes"], "default": "supervised" },
        "limits": {
          "type": "object", "additionalProperties": false,
          "properties": {
            "max_steps": { "type": "integer", "minimum": 1, "maximum": 200, "default": 16 },
            "max_tool_calls": { "type": "integer", "minimum": 0, "maximum": 100, "default": 8 },
            "max_tool_calls_per_step": { "type": "integer", "minimum": 1, "maximum": 20, "default": 5 },
            "max_parallel_tools": { "type": "integer", "minimum": 1, "maximum": 10, "default": 4 },
            "max_tool_errors": { "type": "integer", "minimum": 1, "maximum": 20, "default": 3 },
            "context_tokens": { "type": "integer", "minimum": 1000, "default": 24000 },
            "tool_result_tokens": { "type": "integer", "minimum": 100, "default": 2000 },
            "timeout_s": { "type": "integer", "minimum": 5, "maximum": 3600, "default": 300 }
          }
        },
        "guardrails": { "$ref": "#/$defs/guardrails" },
        "output_schema": { "type": ["object", "null"] },
        "stream_mode": { "enum": ["tokens", "buffered"], "default": "tokens" },
        "emit_steps": { "type": "boolean", "default": false },
        "runtime": {
          "type": "object", "additionalProperties": false,
          "properties": { "durability": { "enum": ["sync", "async"], "default": "sync" } }
        }
      }
    }
  },
  "$defs": {
    "guardrails": {
      "type": "object", "additionalProperties": false,
      "properties": {
        "input": { "$ref": "#/$defs/guardList" },
        "tool_output": { "$ref": "#/$defs/guardList" },
        "output": { "$ref": "#/$defs/guardList" },
        "on_error": { "enum": ["block", "allow"], "default": "block" }
      }
    },
    "guardList": {
      "type": "array",
      "items": { "type": "object", "minProperties": 1, "maxProperties": 1,
                 "propertyNames": { "enum": ["size", "injection", "pii", "secrets", "topic", "schema"] } }
    }
  }
}
```

**Publish-time checks** (beyond the schema): graph type registered; model aliases allowed for the tenant; tool refs resolve and are visible (R1); `tools` empty for `chat`; tenant guardrail baseline satisfied; `max_steps` sanity warning ([LLD 18](../r1/18-react-agent-template.md)). R0 platform agents use `graph: chat` and are loaded from `config/agents/*.yaml` by `hub-migrate` (new spec hash creates a new version).

## 3. Tool Spec (registration payload)

Used by `POST /v1/tool-specs` (tenant HTTP tools defined by hand), produced by native, MCP and OpenAPI sources. Field meanings in [LLD 10](../r1/10-tool-registry.md).

```json
{
  "$id": "https://agent-hub/schemas/tool-spec.v1.json",
  "type": "object",
  "required": ["name", "title", "description", "source", "input_schema", "side_effect"],
  "additionalProperties": false,
  "properties": {
    "name": { "type": "string", "pattern": "^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$", "maxLength": 64 },
    "title": { "type": "string", "maxLength": 120 },
    "description": { "type": "string", "maxLength": 1024 },
    "source": { "enum": ["native", "mcp", "openapi"] },
    "input_schema": { "type": "object" },
    "output_schema": { "type": ["object", "null"] },
    "side_effect": { "enum": ["read", "write", "destructive"] },
    "requires_approval": { "enum": ["never", "policy", "always"], "default": "policy" },
    "scopes": { "type": "array", "items": { "type": "string" } },
    "timeout_ms": { "type": "integer", "minimum": 100, "maximum": 300000, "default": 15000 },
    "sync_timeout_ms": { "type": "integer", "minimum": 1000, "maximum": 28000, "default": 25000 },
    "idempotent": { "type": "boolean", "default": false },
    "max_concurrency": { "type": ["integer", "null"], "minimum": 1 },
    "redact_paths": { "type": "array", "items": { "type": "string", "pattern": "^/" } },
    "approver_roles": { "type": ["array", "null"], "items": { "type": "string" } },
    "tags": { "type": "array", "items": { "type": "string" }, "maxItems": 16 },
    "credential_refs": { "type": "array", "items": { "type": "string", "pattern": "^[a-z][a-z0-9_]{0,62}$" }, "maxItems": 1 },
    "source_config": { "type": "object" }
  }
}
```

`input_schema` additional rules: `type: object`, `additionalProperties: false`, no remote `$ref`, depth at most 8, at most 64 properties.

The execution capability fields (`retry_owner`, `interruptible`, `runtime`, `max_response_bytes`, `effect_classifier`) and prefix patterns in `credential_refs` exist only on native tools registered through `@hub_tool`; they are not part of this registration payload, and sending them returns `TOOL_SPEC_INVALID` ([LLD 10](../r1/10-tool-registry.md#31-toolspec)).

## 4. Tenant Settings

```json
{
  "$id": "https://agent-hub/schemas/tenant-settings.v1.json",
  "type": "object",
  "additionalProperties": false,
  "properties": {
    "max_concurrent_runs":      { "type": "integer", "minimum": 1, "default": 20 },
    "max_queued_runs":          { "type": "integer", "minimum": 0, "default": 200 },
    "max_runs_per_minute":      { "type": "integer", "minimum": 1, "default": 120 },
    "max_run_duration_s":       { "type": "integer", "minimum": 10, "default": 900 },
    "max_job_duration_s":       { "type": "integer", "minimum": 10, "default": 3600 },
    "default_model_alias":      { "type": "string", "default": "default" },
    "allowed_model_aliases":    { "type": "array", "items": { "type": "string" }, "default": ["default", "fast"] },
    "llm_budget":               { "type": "object", "properties": { "max_budget_usd": { "type": "number" }, "budget_duration": { "type": "string", "default": "30d" } } },
    "approval_mode":            { "enum": ["approver_role", "approver_role_or_self"], "default": "approver_role" },
    "approval_mode_direct":     { "enum": ["destructive", "write_and_destructive", "none"], "default": "destructive" },
    "approval_ttl_s":           { "type": "integer", "minimum": 60, "default": 86400 },
    "tool_rate_limits":         { "type": "object", "additionalProperties": { "type": "integer" }, "default": { "*": 600 } },
    "max_concurrent_tool_calls":{ "type": "integer", "minimum": 1, "default": 50 },
    "quota_fail_mode":          { "enum": ["closed_for_writes", "closed", "open"], "default": "closed_for_writes" },
    "guardrails_baseline":      { "$ref": "agent-spec.v1.json#/$defs/guardrails" },
    "max_webhooks":             { "type": "integer", "minimum": 0, "default": 20 },
    "trace_content":            { "enum": ["none", "redacted", "full"], "default": "redacted" },
    "event_retention_days":     { "type": "integer", "minimum": 1, "maximum": 90, "default": 30 },
    "run_retention_days":       { "type": "integer", "minimum": 1, "default": 180 },
    "audit_retention_days":     { "type": "integer", "minimum": 30, "default": 365 },
    "web":                      { "$ref": "#/$defs/web" }
  },
  "$defs": {
    "credentialRef": { "type": "string", "pattern": "^web_[a-z0-9_]{1,58}$" },
    "web": {
      "type": "object", "additionalProperties": false,
      "properties": {
        "search": {
          "type": "object", "additionalProperties": false,
          "properties": {
            "enabled":             { "type": "boolean", "default": false },
            "provider":            { "type": ["string", "null"], "enum": [null, "brave", "minimax", "kimi", "firecrawl", "exa", "tavily", "parallel", "deepseek", "duckduckgo", "searxng"], "default": null },
            "max_results":         { "type": "integer", "minimum": 1, "maximum": 10, "default": 5 },
            "provider_timeout_ms": { "type": "integer", "minimum": 1000, "maximum": 60000, "default": 30000 },
            "cache_ttl_minutes":   { "type": "integer", "minimum": 0, "maximum": 1440, "default": 15 },
            "providers": {
              "type": "object", "additionalProperties": false,
              "patternProperties": {
                "^(brave|minimax|kimi|firecrawl|exa|tavily|parallel|deepseek|duckduckgo|searxng)$": {
                  "type": "object", "additionalProperties": false,
                  "properties": {
                    "credential_ref": { "$ref": "#/$defs/credentialRef" },
                    "base_url":       { "type": "string", "format": "uri" },
                    "mode":           { "enum": ["web", "llm_context"] },
                    "region":         { "enum": ["global", "cn"] }
                  }
                }
              },
              "default": {}
            }
          }
        },
        "fetch": {
          "type": "object", "additionalProperties": false,
          "properties": {
            "enabled":            { "type": "boolean", "default": false },
            "max_chars":          { "type": "integer", "minimum": 100, "default": 20000 },
            "max_chars_cap":      { "type": "integer", "minimum": 100, "maximum": 40000, "default": 40000 },
            "max_response_bytes": { "type": "integer", "minimum": 32000, "maximum": 10000000, "default": 750000 },
            "max_redirects":      { "type": "integer", "minimum": 0, "maximum": 10, "default": 3 },
            "timeout_ms":         { "type": "integer", "minimum": 1000, "maximum": 60000, "default": 30000 },
            "cache_ttl_minutes":  { "type": "integer", "minimum": 0, "maximum": 1440, "default": 15 },
            "readability":        { "type": "boolean", "default": true },
            "fallback":           { "enum": ["none", "firecrawl"], "default": "none" },
            "user_agent":         { "type": ["string", "null"], "maxLength": 256, "default": null }
          }
        },
        "firecrawl": { "$ref": "#/$defs/webProvider" },
        "tavily":    { "$ref": "#/$defs/webProvider" }
      }
    },
    "webProvider": {
      "type": "object", "additionalProperties": false,
      "properties": {
        "credential_ref":    { "$ref": "#/$defs/credentialRef" },
        "base_url":          { "type": "string", "format": "uri" },
        "cache_ttl_minutes": { "type": "integer", "minimum": 0, "maximum": 1440, "default": 15 }
      }
    }
  }
}
```

`approval_mode_direct: none` still requires approval for tools with `requires_approval: always`.

The `web` block configures the web tools ([LLD 19](../r1/19-web-search.md#7-configuration-and-admin-api), [LLD 20](../r1/20-web-retrieval.md#7-configuration)). A tenant without it has every web tool unavailable. Configuring a provider never grants permission; grants on the tools are still required ([LLD 11](../r1/11-policy-engine.md#42-web-tool-scopes)). The settings revision (`tenant_settings.version`, incremented on every update) is part of the executor cache key.

## 5. MCP server registration

`POST /v1/mcp-servers`:

```json
{
  "name": "analytics",
  "transport": "streamable_http",
  "url": "https://mcp.analytics.internal/mcp",
  "credential_ref": "analytics_mcp",
  "sync_interval_s": 21600,
  "tool_overrides": {
    "run_query":     { "side_effect": "read", "scopes": ["analytics:read"], "timeout_ms": 30000, "idempotent": true },
    "drop_dataset":  { "enabled": false },
    "export_report": { "side_effect": "write", "requires_approval": "always" }
  }
}
```

Tools default to `side_effect: write` and `idempotent: false` until overridden.

## 6. Static config files

### 6.1 `config/model_aliases.yaml`

Maps Hub aliases to LiteLLM model groups ([LLD 06](../r0/06-model-client.md)):

```yaml
aliases:
  default:   { model: "gpt-4o",                 max_tokens: 4096 }
  fast:      { model: "gpt-4o-mini",            max_tokens: 2048 }
  smart:     { model: "claude-sonnet",          max_tokens: 8192 }
  router:    { model: "gpt-4o-mini",            max_tokens: 512,  temperature: 0 }
  evaluator: { model: "gpt-4o-mini",            max_tokens: 1024, temperature: 0 }
  embedding: { model: "text-embedding-3-small", kind: embedding }
```

Other alias files are picked with `HUB_MODEL_ALIASES_PATH`. In direct mode (`HUB_LLM_BACKEND=direct`) an alias may
also carry `extra_body` (merged into every request, e.g. `reasoning_effort`) and `base_url` (its calls go to that
endpoint instead of `HUB_LLM_BASE_URL`). `config/model_aliases.gptoss-mac-vision.yaml` keeps `default` and `fast` on
gpt-oss (vLLM) and sends `vision` to LM Studio on the developer Mac ([LLD 06](../r0/06-model-client.md)):

```yaml
aliases:
  default: { model: "hub-gptoss", max_tokens: 16384, temperature: 0, extra_body: { reasoning_effort: "low" } }
  vision:  { model: "qwen/qwen3-vl-4b", base_url: "http://host.docker.internal:1234/v1", max_tokens: 8192 }
```

### 6.2 `config/role_mapping.yaml`

Maps AMS roles (from `X-Roles`) to Hub roles and Hub roles to scopes ([LLD 01](../r0/01-identity-and-tenancy.md)):

```yaml
ams_roles:
  "crm.user":          [hub.user]
  "crm.sales_ops":     [hub.user, hub.tool_invoker]
  "crm.manager":       [hub.user, hub.tool_invoker, hub.approver]
  "tenant.admin":      [hub.user, hub.tool_invoker, hub.approver, hub.admin]
  "platform.operator": [hub.platform_admin]
role_scopes:
  hub.user:           [runs:write, runs:read, tools:read, web:search, web:fetch]
  hub.tool_invoker:   [tools:invoke]
  hub.approver:       [approvals:decide]
  hub.admin:          [tenant:admin, audit:read, webhooks:write, grants:write]
  hub.platform_admin: [platform:admin]
```

Tool scopes such as `crm:read` / `crm:write` are added per deployment under `role_scopes` (for example `hub.tool_invoker: [tools:invoke, crm:read, crm:write]`). The web scopes are on `hub.user` so agents can search on behalf of ordinary users; a deployment that wants to restrict fetching removes `web:fetch` there. Scopes alone never make a tool callable: tenant grants are still required.

### 6.3 `config/litellm_guardrails.yaml`

Default LiteLLM guardrails attached when a tenant team is created ([LLD 15](../r1/15-guardrails.md)):

```yaml
team_defaults:
  guardrails: ["presidio-pii-mask", "prompt-injection-detect"]   # names defined in LiteLLM config
```

### 6.4 `config/agents/*.yaml`

Platform agent specs in the Agent Spec format (section 2), for example `config/agents/general-assistant.yaml` with `graph: chat`.

## 7. Environment variables

All variables use the `HUB_` prefix. "Procs" lists which processes read each one (A api, W worker, X tool-executor, D webhook-dispatcher, M migrate).

### 7.1 Core and connectivity

| Variable | Default | Procs | Purpose |
|----------|---------|-------|---------|
| `HUB_ENV` | `dev` | all | `dev`, `staging`, `prod` (prod enforces TLS and secret presence) |
| `HUB_LOG_LEVEL` | `INFO` | all | |
| `HUB_DATABASE_URL` | - | A W D | `hub_app` connection |
| `HUB_EXECUTOR_DATABASE_URL` | - | X | `hub_executor` connection |
| `HUB_PLATFORM_DATABASE_URL` | - | A W | `hub_platform` pool (admin routes, maintenance functions) |
| `HUB_MIGRATE_DATABASE_URL` | - | M | `hub_owner` connection |
| `HUB_DB_POOL_SIZE` | 20 | A W X D | Per process |
| `HUB_LG_DATABASE_URL` | - | W M | Checkpointer (`hub_lg`) |
| `HUB_LG_POOL_SIZE` | 20 | W | Checkpointer pool |
| `HUB_REDIS_URL` | - | A W X D | Redis connection |
| `HUB_API_PORT` | 8080 | A | Gateway-facing listener |
| `HUB_INTERNAL_PORT` | 9000 | all | `/healthz`, `/readyz`, `/metrics` |
| `HUB_UVICORN_WORKERS` | 1 | A | Scale with replicas instead |
| `HUB_MAX_BODY_BYTES` | 1048576 | A | Request body limit |

### 7.2 Identity, secrets and signing

| Variable | Default | Procs | Purpose |
|----------|---------|-------|---------|
| `HUB_IDENTITY_VERIFIER` | `shared_secret` | A | `shared_secret` or `jwks` |
| `HUB_GATEWAY_TOKEN_HASHES` | - | A | SHA-256 hashes of accepted gateway tokens |
| `HUB_GATEWAY_ID` | `api-gateway` | A | Recorded on the Principal |
| `HUB_GATEWAY_JWKS_URL`, `HUB_GATEWAY_ISSUER`, `HUB_GATEWAY_AUDIENCE`, `HUB_GATEWAY_ALLOWED_SUBJECTS` | - | A | JWKS mode |
| `HUB_ROLE_MAPPING_PATH` | `config/role_mapping.yaml` | A | Role mapping |
| `HUB_KEK` | - | A W X D | Key-encryption keys `kid:base64,...` (first is active) |
| `HUB_GRANT_SIGNING_KEY` | - | A W X | Grant tokens, `kid:key,...` |
| `HUB_CURSOR_SIGNING_KEY` | - | A | Pagination cursor HMAC |

### 7.3 LiteLLM and models

| Variable | Default | Procs | Purpose |
|----------|---------|-------|---------|
| `HUB_LITELLM_BASE_URL` | `http://litellm:4000` | A W | LiteLLM proxy |
| `HUB_LITELLM_ADMIN_KEY` | - | A | Master key, admin calls only |
| `HUB_MODEL_ALIASES_PATH` | `config/model_aliases.yaml` | A W | Alias map |
| `HUB_LLM_KEY_CACHE_TTL_S` | 300 | W | Decrypted key cache |
| `HUB_LLM_READ_TIMEOUT_S` | 120 | W | Non-streaming read timeout (300 in direct mode unless set) |
| `HUB_LLM_STREAM_IDLE_TIMEOUT_S` | 60 | W | Max gap between chunks (120 in direct mode unless set) |
| `HUB_LLM_BACKEND` | `litellm` | A W X | `direct` calls one OpenAI-compatible endpoint with a fixed key, skipping LiteLLM provisioning (D-056) |
| `HUB_LLM_BASE_URL` | - | A W X | Direct endpoint, e.g. `http://host.docker.internal:11434/v1`; required in direct mode |
| `HUB_LLM_API_KEY` (`_FILE`) | - | A W X | Direct endpoint key, when the runtime checks one |

### 7.4 Runs, events and streaming

| Variable | Default | Procs | Purpose |
|----------|---------|-------|---------|
| `HUB_WORKER_CONCURRENCY` | 20 | W | Concurrent runs per worker |
| `HUB_WORKER_SHUTDOWN_GRACE_S` | 30 | W | Graceful shutdown |
| `HUB_RUN_LEASE_TTL_S` | 30 | W | Lease TTL |
| `HUB_RUN_HEARTBEAT_S` | 10 | W | Heartbeat interval |
| `HUB_RUN_RECLAIM_IDLE_MS` | 60000 | W | XAUTOCLAIM idle time |
| `HUB_RUN_MAX_ATTEMPTS` | 3 | A | Default `max_attempts` |
| `HUB_RUNS_STREAM_MAXLEN` | 1000000 | A | Queue trim |
| `HUB_GRAPH_CACHE_SIZE` | 512 | W | Compiled graph LRU |
| `HUB_EVENTS_STREAM_MAXLEN` | 20000 | W | Per-run stream trim |
| `HUB_EVENTS_TTL_S` | 86400 | W | Stream retention after terminal |
| `HUB_EVENTS_DELTA_FLUSH_MS` | 50 | W | Delta batching |
| `HUB_FANOUT_READERS` | 4 | A | Fan-out reader tasks |
| `HUB_FANOUT_SUBSCRIBER_BUFFER` | 1000 | A | Per-subscriber queue |
| `HUB_SSE_HEARTBEAT_S` | 15 | A | SSE ping |
| `HUB_SSE_MAX_CONNECTIONS` | 5000 | A | Per replica |

### 7.5 Tools and webhooks (R1)

| Variable | Default | Procs | Purpose |
|----------|---------|-------|---------|
| `HUB_EXECUTOR_CONCURRENCY` | 100 | X | Async slots |
| `HUB_TOOL_RESULT_INLINE_MAX_BYTES` | 65536 | X | Largest inline result (serialized UTF-8 JSON) |
| `HUB_TOOL_CACHE_MAX_ENTRIES` | 2000 | X | Scoped cache entries per process |
| `HUB_TOOL_CACHE_MAX_ENTRY_BYTES` | 262144 | X | Largest cached value |
| `HUB_EGRESS_ALLOW_PRIVATE` | empty | X D | Private hosts / CIDRs allowed |
| `HUB_EGRESS_PROXY` | empty | X D | Outbound proxy |
| `HUB_EGRESS_MAX_REDIRECTS` | 3 | X | Redirect hops, each re-checked |
| `HUB_DOCLING_BASE_URL` | - | X | docling-serve for `doc.parse`, e.g. `http://host.docker.internal:5001`; reached through its own pinned client (D-057) |
| `HUB_DOCLING_CONVERT_PATH` | `/v1/convert/source` | X | Conversion endpoint of the installed docling-serve |
| `HUB_DOCLING_API_KEY` (`_FILE`) | - | X | Sent as `X-Api-Key` when docling-serve requires one |
| `HUB_ARTIFACTS_ENABLED` | false | A X | Enables document-service artifacts and audit exports |
| `HUB_DOC_SERVICE_URL` | - | A X | Internal base URL of the existing document service (required when enabled) |
| `HUB_DOC_SERVICE_API_KEY` (`_FILE`) | - | A X | Agent Hub's own document-service key (required when enabled) |
| `HUB_DOC_SERVICE_TIMEOUT_S` | 30 | A X | Per request |
| `HUB_ARTIFACT_MAX_BYTES` | 8388608 | A X | Largest artifact (service limit 50 MB) |
| `HUB_ARTIFACT_RETENTION_DAYS` | 30 | X | Artifact expiry |
| `HUB_WEBHOOK_TIMEOUT_S` | 10 | D | Per attempt |
| `HUB_WEBHOOK_CONCURRENCY` | 200 | D | Per process |

### 7.6 Observability

| Variable | Default | Procs | Purpose |
|----------|---------|-------|---------|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://otel-collector:4317` | all | Standard OTel variable |
| `OTEL_SERVICE_NAME` | set per process | all | `agent-hub-api`, `agent-hub-worker`, ... |
| `HUB_LANGFUSE_HOST`, `HUB_LANGFUSE_PUBLIC_KEY`, `HUB_LANGFUSE_SECRET_KEY` | - | W | Optional Langfuse |
| `HUB_LANGFUSE_SAMPLE_RATE` | 1.0 | W | Sampling |

Startup validation fails fast (process exits non-zero) when a required variable for that process is missing, or when `HUB_ENV=prod` and a secret looks like a development default.

## 8. Errors

Spec validation errors return `400 VALIDATION_ERROR` (tenant settings), `400 AGENT_SPEC_INVALID` (agent versions) or `400 TOOL_SPEC_INVALID` (tool specs), with `details.errors` as a list of `{ "path": "/spec/limits/max_steps", "message": "..." }`.

## 9. Versioning

- `apiVersion: hub/v1` is stable for R0 to R2. New optional fields may be added; removing or changing a field requires `hub/v2` with a converter.
- Tenant settings evolve by adding fields with defaults; the stored jsonb is merged with defaults at read time.

## 10. Open questions

1. Should tenant admins (not only platform admins) edit a subset of tenant settings, such as `approval_mode`, `tool_rate_limits` and `guardrails_baseline`?
2. Where do platform agent specs live long term: the image (`config/agents`), or a Git-synced directory managed by the platform team?


## R2 amendment

hub/v1 gains optional capabilities, bounds, router, workflow, orchestrator, planner, evaluators, knowledge and context sections. Absent additions are omitted from canonical hashing. Tenant bounds cap agent bounds. Workflow step dependencies must form a DAG; conditions are always/all_succeeded/any_failed. Context compaction requires fast and persists a versioned summary. Alias tokenizer metadata chooses a local tiktoken vocabulary (cl100k_base default); configure the correct vocabulary for other models. Embedding requires explicit tenant allowance for embed and a correctly provisioned agent key.
