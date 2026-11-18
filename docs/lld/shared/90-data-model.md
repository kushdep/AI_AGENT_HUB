# LLD 90: Data Model (Postgres, Redis, document-service files)

**Release:** R0 + R1. **Status:** Draft, revision 2 (tool-suite amendments).
**Owner of:** canonical DDL. Component docs describe behavior; this document is the single source for table definitions, RLS, database roles, Redis keys and the layout of files kept in the existing document service.

## 1. Conventions

- Postgres 16 with the `pgvector` extension installed (used from R2). Schema `hub` for application tables, schema `lg` for LangGraph checkpoints.
- Primary keys are `text` IDs `<prefix>_<ULID>` ([LLD 00 section 5](../00-overview.md)). ULIDs sort by time, so `id` indexes double as creation-time indexes.
- All timestamps are `timestamptz` in UTC. Every mutable table has `created_at` and `updated_at` (trigger `hub_touch_updated_at`).
- Every tenant-scoped table has `tenant_id text NOT NULL` as the first column of its primary key or a leading index column, and the RLS policy from section 3.
- Migrations: Alembic, run by the `hub-migrate` one-shot service as `hub_owner`. Migrations are forward-only and must be backward compatible with the previous application version (expand, then contract in a later release).
- `jsonb` columns that store user content (inputs, outputs, args) are subject to the tenant's retention settings.

## 2. Entity relationships

```mermaid
erDiagram
  tenants ||--|| tenant_settings : has
  tenants ||--o{ tenant_agents : enables
  agents ||--o{ agent_versions : versions
  agents ||--o{ tenant_agents : "enabled for"
  tenants ||--o{ llm_keys : owns
  tenants ||--o{ sessions : owns
  sessions ||--o{ runs : contains
  agent_versions ||--o{ runs : executes
  runs ||--o{ run_events : emits
  runs ||--o{ tool_calls : makes
  tool_specs ||--o{ tool_calls : "invoked as"
  tool_calls ||--o| approvals : "may need"
  tool_calls ||--o{ tool_artifacts : stores
  mcp_servers ||--o{ tool_specs : syncs
  tenants ||--o{ tool_credentials : stores
  tenants ||--o{ tool_grants : defines
  tenants ||--o{ audit_log : records
  tenants ||--o{ webhook_subscriptions : registers
  webhook_subscriptions ||--o{ webhook_deliveries : delivers
```

## 3. Roles, schemas and RLS

```sql
CREATE ROLE hub_owner    LOGIN;                 -- migrations; owns schema hub
CREATE ROLE hub_app      LOGIN;                 -- api, worker, tool-executor, webhook-dispatcher
CREATE ROLE hub_platform LOGIN BYPASSRLS;       -- /admin/v1 handlers and SECURITY DEFINER functions
CREATE ROLE hub_lg       LOGIN;                 -- worker checkpointer pool only
CREATE ROLE hub_executor LOGIN IN ROLE hub_app; -- tool-executor: hub_app rights + credential secrets

CREATE SCHEMA hub AUTHORIZATION hub_owner;
CREATE SCHEMA lg  AUTHORIZATION hub_lg;
REVOKE ALL ON SCHEMA lg FROM PUBLIC;
GRANT USAGE ON SCHEMA hub TO hub_app, hub_platform;
ALTER ROLE hub_app SET search_path = hub;
```

**Standard tenant policy** (applied by a migration helper `enable_tenant_rls(table)`):

```sql
ALTER TABLE hub.<t> ENABLE ROW LEVEL SECURITY;
ALTER TABLE hub.<t> FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hub.<t>
  USING (tenant_id = current_setting('app.tenant_id', true))
  WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
```

**Platform-visible policy** for tables holding both platform rows (`tenant_id IS NULL`) and tenant rows (`agents`, `agent_versions`, `tool_specs`):

```sql
CREATE POLICY read_own_and_platform ON hub.<t> FOR SELECT
  USING (tenant_id IS NULL OR tenant_id = current_setting('app.tenant_id', true));
CREATE POLICY write_own ON hub.<t> FOR ALL
  USING (tenant_id = current_setting('app.tenant_id', true))
  WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
```

Platform rows are written only through `hub_platform` (which bypasses RLS). Every `hub_platform` use is audited.

| Table | RLS | Policy | Notes |
|-------|-----|--------|-------|
| `tenants` | no | `hub_app`: SELECT only | Platform registry |
| `tenant_settings` | yes | tenant | |
| `agents`, `agent_versions` | yes | platform-visible | |
| `tenant_agents` | yes | tenant | |
| `llm_keys` | yes | tenant | |
| `sessions`, `runs`, `run_events` | yes | tenant | |
| `tool_specs` | yes | platform-visible | |
| `mcp_servers`, `openapi_imports`, `tool_credentials`, `tool_grants`, `tool_calls`, `tool_artifacts`, `approvals` | yes | tenant | |
| `audit_log`, `audit_heads`, `audit_exports` | yes | tenant (SELECT, INSERT only for `audit_log`) | |
| `webhook_subscriptions`, `webhook_deliveries` | yes | tenant | |

## 4. DDL: R0 tables

```sql
CREATE TABLE tenants (
  id               text PRIMARY KEY,                       -- ten_
  external_ref     text NOT NULL UNIQUE,                   -- value of X-Tenant-Id from the gateway
  name             text NOT NULL,
  status           text NOT NULL DEFAULT 'provisioning'
                   CHECK (status IN ('provisioning','active','suspended','deleted')),
  litellm_team_id  text,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE tenant_settings (
  tenant_id   text PRIMARY KEY REFERENCES tenants(id),
  settings    jsonb NOT NULL,                              -- validated against TenantSettings schema (91)
  version     int  NOT NULL DEFAULT 1,                     -- optimistic concurrency
  updated_by  text,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE agents (
  id               text PRIMARY KEY,                       -- agt_
  tenant_id        text REFERENCES tenants(id),            -- NULL = platform agent
  name             text NOT NULL,                          -- metadata.name, e.g. crm-assistant
  title            text NOT NULL,
  description      text NOT NULL DEFAULT '',
  status           text NOT NULL DEFAULT 'active' CHECK (status IN ('active','disabled')),
  current_version  int,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX agents_name_uq ON agents (coalesce(tenant_id, '_platform'), name);

CREATE TABLE agent_versions (
  agent_id        text NOT NULL REFERENCES agents(id),
  version         int  NOT NULL,
  tenant_id       text,                                    -- copy of agents.tenant_id for RLS
  spec            jsonb NOT NULL,                          -- AgentSpec (91)
  spec_hash       text NOT NULL,                           -- sha256 of canonical spec
  resolved_tools  jsonb NOT NULL DEFAULT '[]',             -- R1: [{name, version, llm_name, schema_hash}]
  created_by      text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (agent_id, version)
);

CREATE TABLE tenant_agents (
  tenant_id       text NOT NULL REFERENCES tenants(id),
  agent_id        text NOT NULL REFERENCES agents(id),
  enabled         boolean NOT NULL DEFAULT true,
  pinned_version  int,                                     -- NULL = agents.current_version
  enabled_by      text NOT NULL,
  enabled_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, agent_id)
);

CREATE TABLE llm_keys (
  id               text PRIMARY KEY,                       -- key_
  tenant_id        text NOT NULL REFERENCES tenants(id),
  agent_id         text NOT NULL REFERENCES agents(id),
  litellm_team_id  text NOT NULL,
  key_alias        text NOT NULL,                          -- "{tenant_id}:{agent_id}"
  key_ciphertext   bytea NOT NULL,                         -- AES-256-GCM (nonce || ct || tag)
  kek_id           text NOT NULL,
  status           text NOT NULL DEFAULT 'active' CHECK (status IN ('active','revoked')),
  created_at       timestamptz NOT NULL DEFAULT now(),
  rotated_at       timestamptz,
  UNIQUE (tenant_id, agent_id)
);

CREATE TABLE sessions (
  id           text PRIMARY KEY,                           -- ses_
  tenant_id    text NOT NULL,
  agent_id     text NOT NULL,
  user_id      text NOT NULL,
  title        text,
  status       text NOT NULL DEFAULT 'active' CHECK (status IN ('active','archived')),
  metadata     jsonb NOT NULL DEFAULT '{}',
  last_run_at  timestamptz,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX sessions_user_idx ON sessions (tenant_id, user_id, id DESC);

CREATE TABLE runs (
  id                   text PRIMARY KEY,                   -- run_
  tenant_id            text NOT NULL,
  session_id           text REFERENCES sessions(id),
  agent_id             text NOT NULL,
  agent_version        int  NOT NULL,
  user_id              text NOT NULL,
  principal            jsonb NOT NULL,                     -- snapshot: roles, scopes, client_app, gateway_id
  request_id           text,                               -- origin HTTP request id that created the run (LLD 00 section 9a); null for event/scheduled runs with no HTTP origin (R3)
  mode                 text NOT NULL CHECK (mode IN ('stream','async','event','scheduled')),
  status               text NOT NULL DEFAULT 'queued'
                       CHECK (status IN ('queued','running','waiting_approval','succeeded','failed','cancelled')),
  priority             text NOT NULL DEFAULT 'normal' CHECK (priority IN ('normal','low')),
  input                jsonb NOT NULL,
  output               jsonb,
  error                jsonb,
  usage                jsonb NOT NULL DEFAULT '{}',
  metadata             jsonb NOT NULL DEFAULT '{}',
  labels               jsonb NOT NULL DEFAULT '{}',        -- R1 jobs
  idempotency_key      text,
  request_hash         text,                               -- body hash for idempotency comparison
  attempt              int  NOT NULL DEFAULT 1,
  max_attempts         int  NOT NULL DEFAULT 3,
  worker_id            text,
  deadline_s           int,
  last_event_seq       bigint NOT NULL DEFAULT 0,
  enqueued_at          timestamptz NOT NULL DEFAULT now(),
  available_at         timestamptz NOT NULL DEFAULT now(),
  started_at           timestamptz,
  finished_at          timestamptz,
  cancel_requested_at  timestamptz,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX runs_idem_uq ON runs (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE UNIQUE INDEX runs_one_active_per_session ON runs (session_id)
  WHERE session_id IS NOT NULL AND status IN ('queued','running','waiting_approval');
CREATE INDEX runs_tenant_status_idx ON runs (tenant_id, status, id DESC);
CREATE INDEX runs_session_idx ON runs (tenant_id, session_id, id);
CREATE INDEX runs_stale_queued_idx ON runs (enqueued_at) WHERE status = 'queued';
CREATE INDEX runs_request_idx ON runs (tenant_id, request_id) WHERE request_id IS NOT NULL;

CREATE TABLE run_events (
  tenant_id  text   NOT NULL,
  run_id     text   NOT NULL,
  seq        bigint NOT NULL,
  type       text   NOT NULL,
  ts         timestamptz NOT NULL,
  payload    jsonb  NOT NULL,
  PRIMARY KEY (tenant_id, run_id, seq, ts)
) PARTITION BY RANGE (ts);
```

## 5. DDL: R1 tables

```sql
CREATE TABLE tool_specs (
  id                 text PRIMARY KEY,                     -- tsp_
  tenant_id          text,                                 -- NULL = platform tool
  name               text NOT NULL,
  version            int  NOT NULL,
  title              text NOT NULL,
  description        text NOT NULL CHECK (length(description) <= 1024),
  source             text NOT NULL CHECK (source IN ('native','mcp','openapi')),
  input_schema       jsonb NOT NULL,
  output_schema      jsonb,
  side_effect        text NOT NULL CHECK (side_effect IN ('read','write','destructive')),
  requires_approval  text NOT NULL DEFAULT 'policy' CHECK (requires_approval IN ('never','policy','always')),
  scopes             text[] NOT NULL DEFAULT '{}',
  timeout_ms         int  NOT NULL DEFAULT 15000 CHECK (timeout_ms BETWEEN 100 AND 300000),
  sync_timeout_ms    int  NOT NULL DEFAULT 25000,
  idempotent         boolean NOT NULL DEFAULT false,
  max_concurrency    int,
  redact_paths       text[] NOT NULL DEFAULT '{}',         -- JSON pointers redacted in stored/displayed args
  approver_roles     text[],                               -- NULL = ["hub.approver"]
  tags               text[] NOT NULL DEFAULT '{}',
  credential_refs    text[] NOT NULL DEFAULT '{}',
  source_config      jsonb NOT NULL DEFAULT '{}',
  retry_owner        text NOT NULL DEFAULT 'executor' CHECK (retry_owner IN ('executor','tool')),
  interruptible      boolean NOT NULL DEFAULT false,
  runtime            text NOT NULL DEFAULT 'in_process' CHECK (runtime IN ('in_process','isolated')),
  max_response_bytes int CHECK (max_response_bytes BETWEEN 1024 AND 52428800),
  effect_classifier  text,                                 -- native entry point; NULL for MCP / OpenAPI
  schema_hash        text NOT NULL,                        -- includes the execution capability columns
  status             text NOT NULL DEFAULT 'active' CHECK (status IN ('active','deprecated','disabled')),
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX tool_specs_uq ON tool_specs (coalesce(tenant_id, '_platform'), name, version);
CREATE INDEX tool_specs_active_idx ON tool_specs (tenant_id, name) WHERE status = 'active';

CREATE TABLE mcp_servers (
  id                text PRIMARY KEY,                      -- mcp_
  tenant_id         text NOT NULL,
  name              text NOT NULL CHECK (name ~ '^[a-z][a-z0-9_]{1,31}$'),
  transport         text NOT NULL CHECK (transport IN ('streamable_http','sse')),
  url               text NOT NULL,
  credential_ref    text,
  tool_overrides    jsonb NOT NULL DEFAULT '{}',
  sync_interval_s   int  NOT NULL DEFAULT 21600,
  last_synced_at    timestamptz,
  last_sync_status  text,
  last_sync_error   text,
  status            text NOT NULL DEFAULT 'active' CHECK (status IN ('active','disabled')),
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, name)
);

CREATE TABLE openapi_imports (
  id                   text PRIMARY KEY,                   -- oai_
  tenant_id            text NOT NULL,
  service              text NOT NULL,                      -- tool prefix api.<service>.*
  base_url             text NOT NULL,
  document             jsonb NOT NULL CHECK (pg_column_size(document) <= 2097152),   -- imported OpenAPI document
  operation_allowlist  text[] NOT NULL,
  credential_ref       text,
  created_by           text NOT NULL,
  created_at           timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, service)
);

CREATE TABLE tool_credentials (
  id                 text PRIMARY KEY,                     -- crd_
  tenant_id          text NOT NULL,
  name               text NOT NULL,
  kind               text NOT NULL CHECK (kind IN ('api_key','bearer','basic','oauth2_client_credentials')),
  secret_ciphertext  bytea NOT NULL,
  kek_id             text NOT NULL,
  revision           int  NOT NULL DEFAULT 1,              -- incremented on every put; part of executor cache keys
  created_by         text NOT NULL,
  created_at         timestamptz NOT NULL DEFAULT now(),
  rotated_at         timestamptz,
  UNIQUE (tenant_id, name)
);
-- SELECT on secret_ciphertext is granted only to the tool-executor's DB user (hub_executor, member of hub_app)
-- via a column-level REVOKE from hub_app and GRANT to hub_executor. Metadata columns (name, kind, revision,
-- rotated_at) stay readable by hub_app for ToolCredentialStore.describe (LLD 10 section 3.6).

CREATE TABLE tool_grants (
  id            text PRIMARY KEY,                          -- grt_
  tenant_id     text NOT NULL,
  subject_type  text NOT NULL CHECK (subject_type IN ('role','user','agent','client_app')),
  subject       text NOT NULL,
  tool_pattern  text NOT NULL,
  effect        text NOT NULL CHECK (effect IN ('allow','deny')),
  callers       text[] NOT NULL DEFAULT '{agent,direct}',
  constraints   jsonb NOT NULL DEFAULT '[]',
  approval      text NOT NULL DEFAULT 'inherit' CHECK (approval IN ('inherit','always','never')),
  expires_at    timestamptz,
  created_by    text NOT NULL,
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX tool_grants_lookup_idx ON tool_grants (tenant_id, subject_type, subject);

CREATE TABLE tool_calls (
  id                text PRIMARY KEY,                      -- tcl_
  tenant_id         text NOT NULL,
  run_id            text,                                  -- NULL for direct calls
  session_id        text,
  caller_kind       text NOT NULL CHECK (caller_kind IN ('agent','direct')),
  user_id           text NOT NULL,
  client_app        text,
  agent_id          text,
  tool_name         text NOT NULL,
  tool_version      int  NOT NULL,
  args              jsonb NOT NULL,                        -- redacted per tool_specs.redact_paths
  args_hash         text NOT NULL,                         -- sha256 of canonical unredacted args
  exec_context      jsonb NOT NULL DEFAULT '{}',           -- server-authored options (LLD 12 section 3.1)
  exec_context_hash text NOT NULL,                         -- sha256 of canonical exec_context; grant claim xh
  effect_class      text NOT NULL CHECK (effect_class IN ('read','write','destructive')),   -- grant claim fx
  idempotency_key   text NOT NULL,                         -- "{run_id}:{llm_call_id}" or "direct:{user_id}:{key}"
  request_id        text,                                  -- origin request: the invoke call (direct) or runs.request_id (agent)
  reason            text,
  status            text NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued','pending_approval','running','succeeded','failed','cancelled')),
  policy_reason     text,
  matched_grant_id  text,
  approval_id       text,
  attempt           int  NOT NULL DEFAULT 0,
  deadline_at       timestamptz,                           -- absolute; set at creation or at approved enqueue
  result            jsonb,                                 -- inline result (<= 64 KB serialized) or failure payload
  result_ref        text,                                  -- tool_artifacts.id when the full result is an artifact
  error             jsonb,
  cancel_reason     text CHECK (cancel_reason IN ('user','run','deadline','shutdown')),
  duration_ms       int,
  created_at        timestamptz NOT NULL DEFAULT now(),
  started_at        timestamptz,
  finished_at       timestamptz,
  updated_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, idempotency_key)
);
CREATE INDEX tool_calls_run_idx ON tool_calls (tenant_id, run_id) WHERE run_id IS NOT NULL;
CREATE INDEX tool_calls_tool_idx ON tool_calls (tenant_id, tool_name, id DESC);
CREATE INDEX tool_calls_request_idx ON tool_calls (tenant_id, request_id) WHERE request_id IS NOT NULL;

CREATE TABLE tool_artifacts (
  id             text PRIMARY KEY,                         -- art_
  tenant_id      text NOT NULL,
  tool_call_id   text NOT NULL,
  run_id         text,
  user_id        text NOT NULL,                            -- owner of the tool call (read authorization)
  name           text NOT NULL CHECK (name ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
  content_type   text NOT NULL,
  size_bytes     bigint NOT NULL CHECK (size_bytes >= 0),
  sha256         text NOT NULL,
  doc_id         text,                                     -- document-service id; never returned by any API
  status         text NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending','stored','deleted','failed')),
  expires_at     timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, tool_call_id, name)
);
CREATE INDEX tool_artifacts_due_idx ON tool_artifacts (expires_at) WHERE status = 'stored';
CREATE INDEX tool_artifacts_pending_idx ON tool_artifacts (created_at) WHERE status = 'pending';
```

The unredacted args needed for execution are kept in the run checkpoint (agent calls) or in Redis for the lifetime of the call (direct calls, `hub:toolargs:{id}`, encrypted, TTL = approval TTL + 1 h) and verified against `args_hash`.

```sql
CREATE TABLE approvals (
  id              text PRIMARY KEY,                        -- apr_
  tenant_id       text NOT NULL,
  kind            text NOT NULL CHECK (kind IN ('agent_tool_call','direct_tool_call')),
  status          text NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending','approved','rejected','expired','cancelled')),
  run_id          text,
  request_id      text,                                    -- copied from tool_calls.request_id at creation
  tool_call_id    text NOT NULL UNIQUE,
  tool_name       text NOT NULL,
  tool_version    int  NOT NULL,
  args            jsonb NOT NULL,                          -- redacted
  args_hash       text NOT NULL,
  reason_code     text NOT NULL,
  requested_by    jsonb NOT NULL,                          -- {user_id, client_app, agent_id}
  request_note    text,
  approver_roles  text[] NOT NULL DEFAULT '{hub.approver}',
  decision        text CHECK (decision IN ('approve','reject','edit')),
  decided_by      text,
  decision_note   text,
  edited_args     jsonb,
  expires_at      timestamptz NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  decided_at      timestamptz
);
CREATE INDEX approvals_status_idx ON approvals (tenant_id, status, id DESC);
CREATE INDEX approvals_due_idx ON approvals (expires_at) WHERE status = 'pending';
CREATE INDEX approvals_run_idx ON approvals (tenant_id, run_id) WHERE run_id IS NOT NULL;

CREATE TABLE audit_heads (
  tenant_id  text PRIMARY KEY,
  seq        bigint NOT NULL,
  hash       bytea  NOT NULL
);
-- audit_log DDL: see LLD 16 section 4 (partitioned by occurred_at).

CREATE TABLE audit_exports (
  id          text PRIMARY KEY,                            -- exp_
  tenant_id   text NOT NULL,
  filters     jsonb NOT NULL,
  status      text NOT NULL CHECK (status IN ('queued','running','succeeded','failed','expired')),
  doc_id      text,                                        -- document-service id (category agent_hub_audit_export)
  size_bytes  bigint,
  sha256      text,
  expires_at  timestamptz,
  created_by  text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);

CREATE TABLE webhook_subscriptions (
  id                      text PRIMARY KEY,                -- whk_
  tenant_id               text NOT NULL,
  url                     text NOT NULL,
  description             text,
  events                  text[] NOT NULL,
  filters                 jsonb NOT NULL DEFAULT '{}',
  secret_enc              bytea NOT NULL,
  secret_prev_enc         bytea,
  secret_prev_expires_at  timestamptz,
  kek_id                  text NOT NULL,
  enabled                 boolean NOT NULL DEFAULT true,
  disabled_reason         text,
  consecutive_failures    int NOT NULL DEFAULT 0,
  created_by              text NOT NULL,
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX webhook_subs_tenant_idx ON webhook_subscriptions (tenant_id) WHERE enabled;

CREATE TABLE webhook_deliveries (
  id                text NOT NULL,                         -- whd_
  tenant_id         text NOT NULL,
  subscription_id   text NOT NULL,
  event             text NOT NULL,
  payload           jsonb NOT NULL,
  status            text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending','delivering','succeeded','failed','dead')),
  attempt           int  NOT NULL DEFAULT 0,
  next_attempt_at   timestamptz,
  last_status_code  int,
  last_error        text,
  created_at        timestamptz NOT NULL DEFAULT now(),
  delivered_at      timestamptz,
  PRIMARY KEY (tenant_id, id, created_at)
) PARTITION BY RANGE (created_at);
CREATE INDEX webhook_deliveries_pending_idx ON webhook_deliveries (created_at) WHERE status = 'pending';
```

## 6. Cross-tenant functions (maintenance)

The worker's maintenance leader is the only code path that needs cross-tenant reads. Each read is a narrow `SECURITY DEFINER` function owned by `hub_platform` that returns identifiers only; follow-up work happens in normal tenant sessions.

```sql
CREATE FUNCTION hub_find_stale_queued_runs(older_than interval, max_rows int DEFAULT 500)
RETURNS TABLE (tenant_id text, run_id text, attempt int)
LANGUAGE sql SECURITY DEFINER SET search_path = hub AS $$
  SELECT tenant_id, id, attempt FROM runs
  WHERE status = 'queued' AND enqueued_at < now() - older_than AND available_at <= now()
  ORDER BY enqueued_at LIMIT max_rows
$$;

CREATE FUNCTION hub_find_due_approvals(max_rows int DEFAULT 500)
RETURNS TABLE (tenant_id text, approval_id text)
LANGUAGE sql SECURITY DEFINER SET search_path = hub AS $$
  SELECT tenant_id, id FROM approvals
  WHERE status = 'pending' AND expires_at <= now()
  ORDER BY expires_at LIMIT max_rows
$$;

CREATE FUNCTION hub_find_stale_webhook_deliveries(older_than interval, max_rows int DEFAULT 1000)
RETURNS TABLE (tenant_id text, delivery_id text)
LANGUAGE sql SECURITY DEFINER SET search_path = hub AS $$
  SELECT tenant_id, id FROM webhook_deliveries
  WHERE status = 'pending' AND created_at < now() - older_than
  ORDER BY created_at LIMIT max_rows
$$;

CREATE FUNCTION hub_find_due_artifacts(pending_older_than interval, max_rows int DEFAULT 500)
RETURNS TABLE (tenant_id text, artifact_id text, status text)
LANGUAGE sql SECURITY DEFINER SET search_path = hub AS $$
  SELECT tenant_id, id, status FROM tool_artifacts
  WHERE (status = 'stored' AND expires_at <= now())
     OR (status = 'pending' AND created_at < now() - pending_older_than)
  ORDER BY created_at LIMIT max_rows
$$;

REVOKE ALL ON FUNCTION hub_find_stale_queued_runs, hub_find_due_approvals,
                       hub_find_stale_webhook_deliveries, hub_find_due_artifacts FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hub_find_stale_queued_runs, hub_find_due_approvals,
                          hub_find_stale_webhook_deliveries TO hub_app;
GRANT EXECUTE ON FUNCTION hub_find_due_artifacts TO hub_executor;   -- artifact sweeper (LLD 12 section 4.9)
```

The artifact sweeper runs in the tool-executor rather than the worker's maintenance leader, because only the executor (and api) hold the document-service key.

## 7. Partitioning and retention

| Table | Partition | Retention | Job |
|-------|-----------|-----------|-----|
| `run_events` | monthly on `ts` | `event_retention_days` per tenant (default 30); partitions dropped after the max across tenants (90 days), per-tenant deletes before that | nightly |
| `audit_log` | monthly on `occurred_at` | `audit_retention_days` (default 365), drop after export | monthly |
| `webhook_deliveries` | monthly on `created_at` | 30 days | nightly |
| `runs`, `tool_calls`, `approvals` | none in R1 (indexed by ULID) | `run_retention_days` (default 180): content columns nulled, rows kept for usage reporting | nightly |
| `tool_artifacts` | none | `HUB_ARTIFACT_RETENTION_DAYS` (default 30): file deleted in the document service, row kept as `deleted` until its tool call's retention | every 10 min (executor sweeper) |
| `lg` checkpoints | none | deleted with their session / run (thread id prefix) | nightly |

`hub_ensure_partitions(months_ahead int DEFAULT 3)` creates future partitions; it runs in `hub-migrate` and daily in the maintenance loop. A default partition catches out-of-range rows and raises an alert if non-empty.

## 8. Redis layout

Single Redis 7 deployment (AOF `everysec`). All keys use the `hub:` prefix; `{...}` is a placeholder (not cluster hash tags in R0/R1; cluster-mode hash tags are an R4 item).

| Key | Type | TTL | Owner doc |
|-----|------|-----|-----------|
| `hub:runs` | stream (group `workers`) | MAXLEN ~1M | [03](../r0/03-run-manager-and-queue.md) |
| `hub:runs:delayed` | zset | - | 03 |
| `hub:run:{run_id}:lease` | string | 30 s, refreshed 10 s | 03 |
| `hub:run:{run_id}:cancel` | string | 24 h | 03 |
| `hub:run:{run_id}:events` | stream | MAXLEN ~20k; 24 h after terminal | [04](../r0/04-run-event-bus.md) |
| `hub:run:{run_id}:seq` | counter | same as events | 04 |
| `hub:tenant:{tenant_id}:running` | zset | - | 03 |
| `hub:tenant:{tenant_id}:inflight` | zset | - | 03 |
| `hub:tenant:{tenant_id}:rate:{epoch_minute}` | counter | 120 s | 03 |
| `hub:tenant:{tenant_id}:toolrate:{tool}:{epoch_minute}` | counter | 120 s | [11](../r1/11-policy-engine.md) |
| `hub:lock:maintenance` | string | 30 s | 03 |
| `hub:idem:{tenant_id}:{scope}:{key}` | string (response ref) | 24 h | [00](../00-overview.md) |
| `hub:registry:invalidate` | pub/sub channel | - | [10](../r1/10-tool-registry.md) |
| `hub:config:invalidate` | pub/sub channel | - | [01](../r0/01-identity-and-tenancy.md) |
| `hub:tools` | stream (group `tool-executors`) | MAXLEN ~1M | [12](../r1/12-tool-executor.md) |
| `hub:tools:delayed` | zset | - | 12 |
| `hub:toolres:{tool_call_id}` | list | 10 min | 12 |
| `hub:toolcall:{tool_call_id}:lease` | string | remaining deadline + 30 s | 12 |
| `hub:toolcall:{tool_call_id}:cancel` | string (reason) | 1 h | 12 |
| `hub:toolcancel` | pub/sub channel | - | 12 |
| `hub:lock:artifact-sweeper` | string | 60 s | 12 |
| `hub:toolargs:{tool_call_id}` | string (encrypted) | approval TTL + 1 h | 12, 13 |
| `hub:cb:{tool}`, `hub:cb:upstream:{host}` | hash | 1 h idle | 12 |
| `hub:sem:tool:{tenant_id}:{tool}` | zset | - | 12 |
| `hub:webhooks` | stream (group `webhook-dispatchers`) | MAXLEN ~1M | [17](../r1/17-async-jobs-webhooks.md) |
| `hub:webhooks:delayed` | zset | - | 17 |

Redis is not a system of record: every key can be rebuilt or safely lost. Loss of `hub:runs` / `hub:tools` / `hub:webhooks` is repaired by the maintenance sweeps from Postgres; loss of event streams degrades live streaming to the Postgres archive.

## 9. Files in the existing document service

Agent Hub runs no object store ([decision D-031](../../hld/decision-log.md)). Durable files are uploaded to the existing FITSIB document service, always with `visibility=private`. Tenant isolation and access rules live in the Postgres rows above, because the service itself has no tenant field.

| Category | Filename | Hub row | Retention (enforced by Hub) | Writer |
|----------|----------|---------|-----------------------------|--------|
| `agent_hub_tool_artifact` | `{tool_call_id}__{name}` | `tool_artifacts` | `HUB_ARTIFACT_RETENTION_DAYS` (30) | tool-executor |
| `agent_hub_audit_export` | `{export_id}.jsonl.gz` | `audit_exports` | 7 days | api (export job) |

- Everything is gated by `HUB_ARTIFACTS_ENABLED`; when it is false nothing is uploaded and the features that need files return `ARTIFACTS_DISABLED` or `TOOL_RESULT_TOO_LARGE`.
- `doc_id` values are external identifiers, never authority: every read checks the Hub row first, then fetches server-side. Service URLs and `s3_key` values are never stored or returned.
- OpenAPI import documents are stored in `openapi_imports.document` (at most 2 MB) instead of a bucket.
- The external WORM audit anchor is deferred (the service has no object lock, [LLD 16](../r1/16-audit-log.md)).

## 10. Tests and open questions

**Tests**
- Migration test: upgrade from empty and from the previous release; downgrade not supported (checked).
- RLS test suite: for every tenant table, a session with tenant A cannot select, update or insert rows of tenant B; a session with no tenant set sees nothing.
- `hub_app` cannot access schema `lg` or call DDL; `hub_platform` actions are audited.

**Open questions**
1. Should `runs` be partitioned from day one (by `created_at`) given the "large scale" target, or wait for R4 measurements?
2. Is a separate database per environment enough, or do some customers require a dedicated database (would become a tenancy "tier" option)?


## R2 amendment

Migration `0003_r2` adds run lineage, depth, deterministic child keys, pending child IDs, tree bounds, budget envelopes and separate subtree usage. Composite tenant/parent and tenant/root foreign keys prevent mixed-tenant trees. The active-session index includes waiting_children. Agent/version capability arrays support discovery; a trigger rejects version mutation and tenant mismatch. kb_collections, kb_documents and kb_chunks use FORCE RLS. Source IDs stay internal; chunks use public.vector. Generations prevent deleted/reindexed jobs from resurrecting stale chunks. The migration is not yet verified against a live database.
