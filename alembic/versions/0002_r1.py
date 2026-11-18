"""R1 schema: tool registry, tool calls, artifacts, approvals, audit, webhooks (LLD 90 section 5, LLD 16 section 4).

Revision ID: 0002_r1
Revises: 0001_r0_initial
Create Date: 2026-11-16
"""

from alembic import op

revision = "0002_r1"
down_revision = "0001_r0_initial"
branch_labels = None
depends_on = None

TENANT_TABLES = [
    "mcp_servers",
    "openapi_imports",
    "tool_credentials",
    "tool_grants",
    "tool_calls",
    "tool_artifacts",
    "approvals",
    "audit_heads",
    "audit_exports",
    "webhook_subscriptions",
    "webhook_deliveries",
]
PLATFORM_VISIBLE_TABLES = ["tool_specs"]
TOUCHED_TABLES = ["tool_specs", "mcp_servers", "tool_calls", "tool_artifacts", "webhook_subscriptions"]

TABLES_SQL = r"""
CREATE TABLE hub.tool_specs (
  id                 text PRIMARY KEY CHECK (id ~ '^tsp_[0-9a-z]{26}$'),
  tenant_id          text REFERENCES hub.tenants(id),
  name               text NOT NULL CHECK (name ~ '^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$' AND length(name) <= 64),
  version            int  NOT NULL CHECK (version >= 1),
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
  redact_paths       text[] NOT NULL DEFAULT '{}',
  approver_roles     text[],
  tags               text[] NOT NULL DEFAULT '{}',
  credential_refs    text[] NOT NULL DEFAULT '{}',
  source_config      jsonb NOT NULL DEFAULT '{}',
  retry_owner        text NOT NULL DEFAULT 'executor' CHECK (retry_owner IN ('executor','tool')),
  interruptible      boolean NOT NULL DEFAULT false,
  runtime            text NOT NULL DEFAULT 'in_process' CHECK (runtime IN ('in_process','isolated')),
  max_response_bytes int CHECK (max_response_bytes BETWEEN 1024 AND 52428800),
  effect_classifier  text,
  schema_hash        text NOT NULL,
  status             text NOT NULL DEFAULT 'active' CHECK (status IN ('active','deprecated','disabled')),
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX tool_specs_uq ON hub.tool_specs (coalesce(tenant_id, '_platform'), name, version);
CREATE INDEX tool_specs_active_idx ON hub.tool_specs (tenant_id, name) WHERE status = 'active';

CREATE TABLE hub.mcp_servers (
  id                text PRIMARY KEY CHECK (id ~ '^mcp_[0-9a-z]{26}$'),
  tenant_id         text NOT NULL REFERENCES hub.tenants(id),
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

CREATE TABLE hub.openapi_imports (
  id                   text PRIMARY KEY CHECK (id ~ '^oai_[0-9a-z]{26}$'),
  tenant_id            text NOT NULL REFERENCES hub.tenants(id),
  service              text NOT NULL CHECK (service ~ '^[a-z][a-z0-9_]{1,31}$'),
  base_url             text NOT NULL,
  document             jsonb NOT NULL CHECK (pg_column_size(document) <= 2097152),
  operation_allowlist  text[] NOT NULL,
  credential_ref       text,
  created_by           text NOT NULL,
  created_at           timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, service)
);

CREATE TABLE hub.tool_credentials (
  id                 text PRIMARY KEY CHECK (id ~ '^crd_[0-9a-z]{26}$'),
  tenant_id          text NOT NULL REFERENCES hub.tenants(id),
  name               text NOT NULL CHECK (name ~ '^[a-z][a-z0-9_]{0,62}$'),
  kind               text NOT NULL CHECK (kind IN ('api_key','bearer','basic','oauth2_client_credentials')),
  secret_ciphertext  bytea NOT NULL,
  kek_id             text NOT NULL,
  revision           int  NOT NULL DEFAULT 1,
  created_by         text NOT NULL,
  created_at         timestamptz NOT NULL DEFAULT now(),
  rotated_at         timestamptz,
  UNIQUE (tenant_id, name)
);

CREATE TABLE hub.tool_grants (
  id            text PRIMARY KEY CHECK (id ~ '^grt_[0-9a-z]{26}$'),
  tenant_id     text NOT NULL REFERENCES hub.tenants(id),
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
CREATE INDEX tool_grants_lookup_idx ON hub.tool_grants (tenant_id, subject_type, subject);

CREATE TABLE hub.tool_calls (
  id                text PRIMARY KEY CHECK (id ~ '^tcl_[0-9a-z]{26}$'),
  tenant_id         text NOT NULL,
  run_id            text,
  session_id        text,
  caller_kind       text NOT NULL CHECK (caller_kind IN ('agent','direct')),
  user_id           text NOT NULL,
  client_app        text,
  agent_id          text,
  tool_name         text NOT NULL,
  tool_version      int  NOT NULL,
  args              jsonb NOT NULL,
  args_hash         text NOT NULL,
  exec_context      jsonb NOT NULL DEFAULT '{}',
  exec_context_hash text NOT NULL,
  effect_class      text NOT NULL CHECK (effect_class IN ('read','write','destructive')),
  idempotency_key   text NOT NULL,
  request_id        text,
  reason            text,
  status            text NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued','pending_approval','running','succeeded','failed','cancelled')),
  policy_reason     text,
  matched_grant_id  text,
  approval_id       text,
  attempt           int  NOT NULL DEFAULT 0,
  deadline_at       timestamptz,
  result            jsonb,
  result_ref        text,
  error             jsonb,
  cancel_reason     text CHECK (cancel_reason IN ('user','run','deadline','shutdown')),
  duration_ms       int,
  created_at        timestamptz NOT NULL DEFAULT now(),
  started_at        timestamptz,
  finished_at       timestamptz,
  updated_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, idempotency_key)
);
CREATE INDEX tool_calls_run_idx ON hub.tool_calls (tenant_id, run_id) WHERE run_id IS NOT NULL;
CREATE INDEX tool_calls_tool_idx ON hub.tool_calls (tenant_id, tool_name, id DESC);
CREATE INDEX tool_calls_request_idx ON hub.tool_calls (tenant_id, request_id) WHERE request_id IS NOT NULL;
CREATE INDEX tool_calls_stale_queued_idx ON hub.tool_calls (created_at) WHERE status = 'queued';

CREATE TABLE hub.tool_artifacts (
  id             text PRIMARY KEY CHECK (id ~ '^art_[0-9a-z]{26}$'),
  tenant_id      text NOT NULL,
  tool_call_id   text NOT NULL,
  run_id         text,
  user_id        text NOT NULL,
  name           text NOT NULL CHECK (name ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
  content_type   text NOT NULL,
  size_bytes     bigint NOT NULL CHECK (size_bytes >= 0),
  sha256         text NOT NULL,
  doc_id         text,
  status         text NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending','stored','deleted','failed')),
  expires_at     timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, tool_call_id, name)
);
CREATE INDEX tool_artifacts_due_idx ON hub.tool_artifacts (expires_at) WHERE status = 'stored';
CREATE INDEX tool_artifacts_pending_idx ON hub.tool_artifacts (created_at) WHERE status = 'pending';

CREATE TABLE hub.approvals (
  id              text PRIMARY KEY CHECK (id ~ '^apr_[0-9a-z]{26}$'),
  tenant_id       text NOT NULL,
  kind            text NOT NULL CHECK (kind IN ('agent_tool_call','direct_tool_call')),
  status          text NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending','approved','rejected','expired','cancelled')),
  run_id          text,
  request_id      text,
  tool_call_id    text NOT NULL UNIQUE,
  tool_name       text NOT NULL,
  tool_version    int  NOT NULL,
  args            jsonb NOT NULL,
  args_hash       text NOT NULL,
  reason_code     text NOT NULL,
  requested_by    jsonb NOT NULL,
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
CREATE INDEX approvals_status_idx ON hub.approvals (tenant_id, status, id DESC);
CREATE INDEX approvals_due_idx ON hub.approvals (expires_at) WHERE status = 'pending';
CREATE INDEX approvals_run_idx ON hub.approvals (tenant_id, run_id) WHERE run_id IS NOT NULL;

CREATE TABLE hub.audit_heads (
  tenant_id  text PRIMARY KEY,
  seq        bigint NOT NULL,
  hash       bytea  NOT NULL
);

CREATE TABLE hub.audit_log (
  id           text        NOT NULL,
  tenant_id    text        NOT NULL,
  seq          bigint      NOT NULL,
  occurred_at  timestamptz NOT NULL DEFAULT now(),
  action       text        NOT NULL,
  actor        jsonb       NOT NULL,
  target_type  text        NOT NULL,
  target_id    text        NOT NULL,
  outcome      text        NOT NULL,
  reason_code  text,
  request_id   text,
  run_id       text,
  details      jsonb       NOT NULL DEFAULT '{}',
  prev_hash    bytea       NOT NULL,
  hash         bytea       NOT NULL,
  PRIMARY KEY (tenant_id, seq, occurred_at)
) PARTITION BY RANGE (occurred_at);
CREATE TABLE hub.audit_log_default PARTITION OF hub.audit_log DEFAULT;
CREATE INDEX audit_log_action_idx ON hub.audit_log (tenant_id, action, occurred_at DESC);
CREATE INDEX audit_log_request_idx ON hub.audit_log (tenant_id, request_id) WHERE request_id IS NOT NULL;

CREATE OR REPLACE FUNCTION hub.hub_audit_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'audit_log is append-only';
END $$;
CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON hub.audit_log
  FOR EACH ROW EXECUTE FUNCTION hub.hub_audit_append_only();

CREATE TABLE hub.audit_exports (
  id          text PRIMARY KEY CHECK (id ~ '^exp_[0-9a-z]{26}$'),
  tenant_id   text NOT NULL,
  filters     jsonb NOT NULL,
  status      text NOT NULL CHECK (status IN ('queued','running','succeeded','failed','expired')),
  doc_id      text,
  size_bytes  bigint,
  sha256      text,
  expires_at  timestamptz,
  created_by  text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);

CREATE TABLE hub.webhook_subscriptions (
  id                      text PRIMARY KEY CHECK (id ~ '^whk_[0-9a-z]{26}$'),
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
CREATE INDEX webhook_subs_tenant_idx ON hub.webhook_subscriptions (tenant_id) WHERE enabled;

CREATE TABLE hub.webhook_deliveries (
  id                text NOT NULL,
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
CREATE TABLE hub.webhook_deliveries_default PARTITION OF hub.webhook_deliveries DEFAULT;
CREATE INDEX webhook_deliveries_pending_idx ON hub.webhook_deliveries (created_at) WHERE status = 'pending';
CREATE INDEX webhook_deliveries_sub_idx ON hub.webhook_deliveries (tenant_id, subscription_id, id DESC);
"""

FUNCTIONS_SQL = r"""
CREATE OR REPLACE FUNCTION hub.hub_ensure_partitions(months_ahead int DEFAULT 3) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = hub AS $$
DECLARE
  first_month date := date_trunc('month', now())::date;
  month_start date;
  parent text;
BEGIN
  FOR i IN 0..months_ahead LOOP
    month_start := (first_month + make_interval(months => i))::date;
    FOREACH parent IN ARRAY ARRAY['run_events', 'audit_log', 'webhook_deliveries'] LOOP
      EXECUTE format(
        'CREATE TABLE IF NOT EXISTS hub.%I PARTITION OF hub.%I FOR VALUES FROM (%L) TO (%L)',
        parent || '_' || to_char(month_start, 'YYYYMM'), parent,
        month_start, (month_start + interval '1 month')::date
      );
    END LOOP;
  END LOOP;
END $$;

CREATE OR REPLACE FUNCTION hub.hub_find_due_approvals(max_rows int DEFAULT 500)
RETURNS TABLE (tenant_id text, approval_id text)
LANGUAGE sql SECURITY DEFINER SET search_path = hub AS $$
  SELECT tenant_id, id FROM hub.approvals
  WHERE status = 'pending' AND expires_at <= now()
  ORDER BY expires_at LIMIT max_rows
$$;

CREATE OR REPLACE FUNCTION hub.hub_find_stale_webhook_deliveries(older_than interval, max_rows int DEFAULT 1000)
RETURNS TABLE (tenant_id text, delivery_id text)
LANGUAGE sql SECURITY DEFINER SET search_path = hub AS $$
  SELECT tenant_id, id FROM hub.webhook_deliveries
  WHERE status = 'pending' AND created_at < now() - older_than
  ORDER BY created_at LIMIT max_rows
$$;

CREATE OR REPLACE FUNCTION hub.hub_find_stale_queued_tool_calls(older_than interval, max_rows int DEFAULT 500)
RETURNS TABLE (tenant_id text, tool_call_id text)
LANGUAGE sql SECURITY DEFINER SET search_path = hub AS $$
  SELECT tenant_id, id FROM hub.tool_calls
  WHERE status = 'queued' AND created_at < now() - older_than
  ORDER BY created_at LIMIT max_rows
$$;

CREATE OR REPLACE FUNCTION hub.hub_find_due_artifacts(pending_older_than interval, max_rows int DEFAULT 500)
RETURNS TABLE (tenant_id text, artifact_id text, status text)
LANGUAGE sql SECURITY DEFINER SET search_path = hub AS $$
  SELECT tenant_id, id, status FROM hub.tool_artifacts
  WHERE (status = 'stored' AND expires_at <= now())
     OR (status = 'pending' AND created_at < now() - pending_older_than)
  ORDER BY created_at LIMIT max_rows
$$;
"""

GRANTS_SQL = """
GRANT SELECT, INSERT, UPDATE, DELETE ON
  hub.tool_specs, hub.mcp_servers, hub.openapi_imports, hub.tool_credentials, hub.tool_grants,
  hub.tool_calls, hub.tool_artifacts, hub.approvals, hub.audit_heads, hub.audit_exports,
  hub.webhook_subscriptions, hub.webhook_deliveries
  TO hub_app;
GRANT SELECT, INSERT ON hub.audit_log TO hub_app;
REVOKE UPDATE, DELETE, TRUNCATE ON hub.audit_log FROM hub_app;

REVOKE SELECT ON hub.tool_credentials FROM hub_app;
GRANT SELECT (id, tenant_id, name, kind, kek_id, revision, created_by, created_at, rotated_at)
  ON hub.tool_credentials TO hub_app;
GRANT SELECT ON hub.tool_credentials TO hub_executor;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA hub TO hub_platform;

ALTER FUNCTION hub.hub_find_due_approvals(int) OWNER TO hub_platform;
ALTER FUNCTION hub.hub_find_stale_webhook_deliveries(interval, int) OWNER TO hub_platform;
ALTER FUNCTION hub.hub_find_stale_queued_tool_calls(interval, int) OWNER TO hub_platform;
ALTER FUNCTION hub.hub_find_due_artifacts(interval, int) OWNER TO hub_platform;
REVOKE ALL ON FUNCTION hub.hub_find_due_approvals(int) FROM PUBLIC;
REVOKE ALL ON FUNCTION hub.hub_find_stale_webhook_deliveries(interval, int) FROM PUBLIC;
REVOKE ALL ON FUNCTION hub.hub_find_stale_queued_tool_calls(interval, int) FROM PUBLIC;
REVOKE ALL ON FUNCTION hub.hub_find_due_artifacts(interval, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hub.hub_find_due_approvals(int) TO hub_app;
GRANT EXECUTE ON FUNCTION hub.hub_find_stale_webhook_deliveries(interval, int) TO hub_app;
GRANT EXECUTE ON FUNCTION hub.hub_find_stale_queued_tool_calls(interval, int) TO hub_app;
GRANT EXECUTE ON FUNCTION hub.hub_find_due_artifacts(interval, int) TO hub_executor;
"""


def _tenant_policy(table: str) -> str:
    return f"""
ALTER TABLE hub.{table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE hub.{table} FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hub.{table}
  USING (tenant_id = current_setting('app.tenant_id', true))
  WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
"""


def _platform_visible_policy(table: str) -> str:
    return f"""
ALTER TABLE hub.{table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE hub.{table} FORCE ROW LEVEL SECURITY;
CREATE POLICY read_own_and_platform ON hub.{table} FOR SELECT
  USING (tenant_id IS NULL OR tenant_id = current_setting('app.tenant_id', true));
CREATE POLICY write_own ON hub.{table} FOR ALL
  USING (tenant_id = current_setting('app.tenant_id', true))
  WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
"""


AUDIT_POLICY_SQL = """
ALTER TABLE hub.audit_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE hub.audit_log FORCE ROW LEVEL SECURITY;
CREATE POLICY audit_read ON hub.audit_log FOR SELECT
  USING (tenant_id = current_setting('app.tenant_id', true));
CREATE POLICY audit_insert ON hub.audit_log FOR INSERT
  WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
"""


def upgrade() -> None:
    op.execute(TABLES_SQL)
    for table in TOUCHED_TABLES:
        op.execute(
            f"CREATE TRIGGER {table}_touch BEFORE UPDATE ON hub.{table} "
            "FOR EACH ROW EXECUTE FUNCTION hub.hub_touch_updated_at()"
        )
    for table in TENANT_TABLES:
        op.execute(_tenant_policy(table))
    for table in PLATFORM_VISIBLE_TABLES:
        op.execute(_platform_visible_policy(table))
    op.execute(AUDIT_POLICY_SQL)
    op.execute(FUNCTIONS_SQL)
    op.execute(GRANTS_SQL)
    op.execute("SELECT hub.hub_ensure_partitions(3)")


def downgrade() -> None:
    raise RuntimeError("migrations are forward-only")
