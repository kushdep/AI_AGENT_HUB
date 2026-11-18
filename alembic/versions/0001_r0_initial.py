"""R0 initial schema: tables, RLS, roles, grants, maintenance functions, partitions (LLD 90).

Revision ID: 0001_r0_initial
Revises:
Create Date: 2026-11-16
"""

from alembic import op

revision = "0001_r0_initial"
down_revision = None
branch_labels = None
depends_on = None

TENANT_TABLES = ["tenant_settings", "tenant_agents", "llm_keys", "sessions", "runs", "run_events"]
PLATFORM_VISIBLE_TABLES = ["agents", "agent_versions"]

ROLES_SQL = """
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hub_app') THEN CREATE ROLE hub_app NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hub_platform') THEN
    CREATE ROLE hub_platform NOLOGIN BYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hub_lg') THEN CREATE ROLE hub_lg NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hub_executor') THEN
    CREATE ROLE hub_executor NOLOGIN IN ROLE hub_app;
  END IF;
END $$;

DO $$
BEGIN
  CREATE EXTENSION IF NOT EXISTS pgcrypto;
  BEGIN
    CREATE EXTENSION IF NOT EXISTS vector;
  EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'pgvector not available; it is required from R2';
  END;
END $$;

CREATE SCHEMA IF NOT EXISTS lg AUTHORIZATION hub_lg;
REVOKE ALL ON SCHEMA lg FROM PUBLIC;
GRANT USAGE ON SCHEMA hub TO hub_app, hub_platform;
ALTER ROLE hub_app SET search_path = hub;
ALTER ROLE hub_lg SET search_path = lg;
"""

TABLES_SQL = r"""
CREATE OR REPLACE FUNCTION hub.hub_touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END $$;

CREATE TABLE hub.tenants (
  id               text PRIMARY KEY CHECK (id ~ '^ten_[0-9a-z]{26}$'),
  external_ref     text NOT NULL UNIQUE,
  name             text NOT NULL,
  status           text NOT NULL DEFAULT 'provisioning'
                   CHECK (status IN ('provisioning','active','suspended','deleted')),
  litellm_team_id  text,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE hub.tenant_settings (
  tenant_id   text PRIMARY KEY REFERENCES hub.tenants(id),
  settings    jsonb NOT NULL,
  version     int  NOT NULL DEFAULT 1,
  updated_by  text,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE hub.agents (
  id               text PRIMARY KEY CHECK (id ~ '^agt_[0-9a-z]{26}$'),
  tenant_id        text REFERENCES hub.tenants(id),
  name             text NOT NULL,
  title            text NOT NULL,
  description      text NOT NULL DEFAULT '',
  status           text NOT NULL DEFAULT 'active' CHECK (status IN ('active','disabled')),
  current_version  int,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX agents_name_uq ON hub.agents (coalesce(tenant_id, '_platform'), name);

CREATE TABLE hub.agent_versions (
  agent_id        text NOT NULL REFERENCES hub.agents(id),
  version         int  NOT NULL,
  tenant_id       text,
  spec            jsonb NOT NULL,
  spec_hash       text NOT NULL,
  resolved_tools  jsonb NOT NULL DEFAULT '[]',
  created_by      text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (agent_id, version)
);

CREATE TABLE hub.tenant_agents (
  tenant_id       text NOT NULL REFERENCES hub.tenants(id),
  agent_id        text NOT NULL REFERENCES hub.agents(id),
  enabled         boolean NOT NULL DEFAULT true,
  pinned_version  int,
  enabled_by      text NOT NULL,
  enabled_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, agent_id)
);

CREATE TABLE hub.llm_keys (
  id               text PRIMARY KEY CHECK (id ~ '^key_[0-9a-z]{26}$'),
  tenant_id        text NOT NULL REFERENCES hub.tenants(id),
  agent_id         text NOT NULL REFERENCES hub.agents(id),
  litellm_team_id  text NOT NULL,
  key_alias        text NOT NULL,
  key_ciphertext   bytea NOT NULL,
  kek_id           text NOT NULL,
  status           text NOT NULL DEFAULT 'active' CHECK (status IN ('active','revoked')),
  created_at       timestamptz NOT NULL DEFAULT now(),
  rotated_at       timestamptz,
  UNIQUE (tenant_id, agent_id)
);

CREATE TABLE hub.sessions (
  id           text PRIMARY KEY CHECK (id ~ '^ses_[0-9a-z]{26}$'),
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
CREATE INDEX sessions_user_idx ON hub.sessions (tenant_id, user_id, id DESC);

CREATE TABLE hub.runs (
  id                   text PRIMARY KEY CHECK (id ~ '^run_[0-9a-z]{26}$'),
  tenant_id            text NOT NULL,
  session_id           text REFERENCES hub.sessions(id),
  agent_id             text NOT NULL,
  agent_version        int  NOT NULL,
  user_id              text NOT NULL,
  principal            jsonb NOT NULL,
  request_id           text,
  mode                 text NOT NULL CHECK (mode IN ('stream','async','event','scheduled')),
  status               text NOT NULL DEFAULT 'queued'
                       CHECK (status IN ('queued','running','waiting_approval','succeeded','failed','cancelled')),
  priority             text NOT NULL DEFAULT 'normal' CHECK (priority IN ('normal','low')),
  input                jsonb NOT NULL,
  output               jsonb,
  error                jsonb,
  usage                jsonb NOT NULL DEFAULT '{}',
  metadata             jsonb NOT NULL DEFAULT '{}',
  labels               jsonb NOT NULL DEFAULT '{}',
  idempotency_key      text,
  request_hash         text,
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
CREATE UNIQUE INDEX runs_idem_uq ON hub.runs (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE UNIQUE INDEX runs_one_active_per_session ON hub.runs (session_id)
  WHERE session_id IS NOT NULL AND status IN ('queued','running','waiting_approval');
CREATE INDEX runs_tenant_status_idx ON hub.runs (tenant_id, status, id DESC);
CREATE INDEX runs_session_idx ON hub.runs (tenant_id, session_id, id);
CREATE INDEX runs_stale_queued_idx ON hub.runs (enqueued_at) WHERE status = 'queued';
CREATE INDEX runs_request_idx ON hub.runs (tenant_id, request_id) WHERE request_id IS NOT NULL;

CREATE TABLE hub.run_events (
  tenant_id  text   NOT NULL,
  run_id     text   NOT NULL,
  seq        bigint NOT NULL,
  type       text   NOT NULL,
  ts         timestamptz NOT NULL,
  payload    jsonb  NOT NULL,
  PRIMARY KEY (tenant_id, run_id, seq, ts)
) PARTITION BY RANGE (ts);
CREATE TABLE hub.run_events_default PARTITION OF hub.run_events DEFAULT;
"""

FUNCTIONS_SQL = r"""
CREATE OR REPLACE FUNCTION hub.hub_ensure_partitions(months_ahead int DEFAULT 3) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = hub AS $$
DECLARE
  first_month date := date_trunc('month', now())::date;
  month_start date;
BEGIN
  FOR i IN 0..months_ahead LOOP
    month_start := (first_month + make_interval(months => i))::date;
    EXECUTE format(
      'CREATE TABLE IF NOT EXISTS hub.%I PARTITION OF hub.run_events FOR VALUES FROM (%L) TO (%L)',
      'run_events_' || to_char(month_start, 'YYYYMM'), month_start, (month_start + interval '1 month')::date
    );
  END LOOP;
END $$;

CREATE OR REPLACE FUNCTION hub.hub_find_stale_queued_runs(older_than interval, max_rows int DEFAULT 500)
RETURNS TABLE (tenant_id text, run_id text, attempt int)
LANGUAGE sql SECURITY DEFINER SET search_path = hub AS $$
  SELECT tenant_id, id, attempt FROM hub.runs
  WHERE status = 'queued' AND enqueued_at < now() - older_than AND available_at <= now()
  ORDER BY enqueued_at LIMIT max_rows
$$;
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


GRANTS_SQL = """
GRANT SELECT ON hub.tenants TO hub_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON
  hub.tenant_settings, hub.tenant_agents, hub.llm_keys, hub.sessions, hub.runs, hub.run_events,
  hub.agents, hub.agent_versions
  TO hub_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA hub TO hub_platform;

ALTER FUNCTION hub.hub_find_stale_queued_runs(interval, int) OWNER TO hub_platform;
REVOKE ALL ON FUNCTION hub.hub_find_stale_queued_runs(interval, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hub.hub_find_stale_queued_runs(interval, int) TO hub_app;
REVOKE ALL ON FUNCTION hub.hub_ensure_partitions(int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hub.hub_ensure_partitions(int) TO hub_app;
"""


def upgrade() -> None:
    op.execute(ROLES_SQL)
    op.execute(TABLES_SQL)
    for table in ("tenants", "tenant_settings", "agents", "tenant_agents", "sessions", "runs"):
        op.execute(
            f"CREATE TRIGGER {table}_touch BEFORE UPDATE ON hub.{table} "
            "FOR EACH ROW EXECUTE FUNCTION hub.hub_touch_updated_at()"
        )
    for table in TENANT_TABLES:
        op.execute(_tenant_policy(table))
    for table in PLATFORM_VISIBLE_TABLES:
        op.execute(_platform_visible_policy(table))
    op.execute(FUNCTIONS_SQL)
    op.execute(GRANTS_SQL)
    op.execute("SELECT hub.hub_ensure_partitions(3)")


def downgrade() -> None:
    raise RuntimeError("migrations are forward-only")
