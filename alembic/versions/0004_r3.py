"""R3 memory, principals, triggers, protocols and R2 retrieval catalogs."""

from alembic import op

revision = "0004_r3"
down_revision = "0003_r2"
branch_labels = None
depends_on = None

TABLES = {
    "sandbox_servers": "id text NOT NULL,name text NOT NULL,command jsonb NOT NULL,PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,name)",
    "skills": "id text NOT NULL,name text NOT NULL,version int NOT NULL,description text NOT NULL,content text NOT NULL,PRIMARY KEY(tenant_id,id,version),UNIQUE(tenant_id,name,version)",
    "sql_sources": "id text NOT NULL,name text NOT NULL,credential_ref text NOT NULL,tables jsonb NOT NULL,row_limit int NOT NULL DEFAULT 100,timeout_ms int NOT NULL DEFAULT 5000,PRIMARY KEY(tenant_id,id)",
    "memory_records": "id text NOT NULL,kind text NOT NULL CHECK(kind IN ('semantic','episodic')),scope text NOT NULL CHECK(scope IN ('user','tenant','agent')),scope_id text NOT NULL,agent_id text NOT NULL,content text NOT NULL,fingerprint text NOT NULL,embedding public.vector,expires_at timestamptz NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,kind,scope,scope_id,fingerprint)",
    "prompt_proposals": "id text NOT NULL,agent_id text NOT NULL,base_version int NOT NULL,spec jsonb NOT NULL,resolved_tools jsonb NOT NULL,reason text NOT NULL,requested_by text NOT NULL,status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected','expired')),decided_by text,decision_note text,published_version int,created_at timestamptz NOT NULL DEFAULT now(),expires_at timestamptz NOT NULL,PRIMARY KEY(tenant_id,id)",
    "prompt_versions": "agent_id text NOT NULL,agent_version int NOT NULL,system text NOT NULL,proposal_id text,created_by text NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(tenant_id,agent_id,agent_version)",
    "service_principals": "id text NOT NULL,name text NOT NULL,roles jsonb NOT NULL,scopes jsonb NOT NULL,enabled boolean NOT NULL DEFAULT true,created_by text NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,name)",
    "partners": "id text NOT NULL,principal_id text NOT NULL,name text NOT NULL,token_hash text NOT NULL,webhook_secret bytea NOT NULL,kek_id text NOT NULL,rpm int NOT NULL DEFAULT 60,enabled boolean NOT NULL DEFAULT true,created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(tenant_id,id),FOREIGN KEY(tenant_id,principal_id) REFERENCES hub.service_principals(tenant_id,id)",
    "triggers": "id text NOT NULL,name text NOT NULL,event_type text NOT NULL,agent_id text NOT NULL,principal_id text NOT NULL,conditions jsonb NOT NULL DEFAULT '{}',input_mapping jsonb NOT NULL,enabled boolean NOT NULL DEFAULT true,created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(tenant_id,id),FOREIGN KEY(tenant_id,principal_id) REFERENCES hub.service_principals(tenant_id,id)",
    "schedules": "id text NOT NULL,name text NOT NULL,cron text NOT NULL,timezone text NOT NULL,agent_id text NOT NULL,principal_id text NOT NULL,input jsonb NOT NULL,misfire text NOT NULL DEFAULT 'latest' CHECK(misfire IN ('latest','skip','catch_up')),last_tick timestamptz NOT NULL DEFAULT now(),enabled boolean NOT NULL DEFAULT true,created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(tenant_id,id),FOREIGN KEY(tenant_id,principal_id) REFERENCES hub.service_principals(tenant_id,id)",
    "trigger_receipts": "id text NOT NULL,source_kind text NOT NULL,source_id text NOT NULL,event_id text NOT NULL,principal_id text NOT NULL,agent_id text NOT NULL,input jsonb NOT NULL,run_id text,created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,source_kind,source_id,event_id),FOREIGN KEY(tenant_id,principal_id) REFERENCES hub.service_principals(tenant_id,id)",
    "a2a_tasks": "id text NOT NULL,partner_id text NOT NULL,run_id text NOT NULL,request_hash text NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,partner_id,id),FOREIGN KEY(tenant_id,run_id) REFERENCES hub.runs(tenant_id,id)",
}


def upgrade() -> None:
    op.execute("ALTER TABLE hub.tool_specs DROP CONSTRAINT tool_specs_source_check")
    op.execute(
        "ALTER TABLE hub.tool_specs ADD CONSTRAINT tool_specs_source_check CHECK(source IN ('native','mcp','openapi','plugin'))"
    )
    op.execute("ALTER TABLE hub.tool_credentials DROP CONSTRAINT tool_credentials_kind_check")
    op.execute(
        "ALTER TABLE hub.tool_credentials ADD CONSTRAINT tool_credentials_kind_check CHECK(kind IN ('api_key','bearer','basic','oauth2_client_credentials','postgresql'))"
    )
    for table, ddl in TABLES.items():
        op.execute(f"CREATE TABLE hub.{table} (tenant_id text NOT NULL,{ddl})")
        op.execute(f"ALTER TABLE hub.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE hub.{table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON hub.{table} USING (tenant_id=current_setting('app.tenant_id',true)) WITH CHECK (tenant_id=current_setting('app.tenant_id',true))"
        )
        op.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON hub.{table} TO hub_app,hub_platform")
    op.execute("CREATE INDEX memory_scope_idx ON hub.memory_records(tenant_id,scope,scope_id,expires_at)")
    op.execute("CREATE INDEX receipts_pending_idx ON hub.trigger_receipts(created_at) WHERE run_id IS NULL")
    op.execute("""
CREATE FUNCTION hub.hub_r3_pending(queue_kind text) RETURNS TABLE(tenant_id text,id text)
LANGUAGE sql SECURITY DEFINER SET search_path=hub,pg_temp AS $$
 SELECT tenant_id,id FROM hub.trigger_receipts WHERE queue_kind='receipts' AND run_id IS NULL
 UNION ALL SELECT tenant_id,id FROM hub.schedules WHERE queue_kind='schedules' AND enabled
 UNION ALL SELECT tenant_id,id FROM hub.memory_records WHERE queue_kind='expired_memory' AND expires_at<=now()
$$;
ALTER FUNCTION hub.hub_r3_pending(text) OWNER TO hub_platform;
REVOKE ALL ON FUNCTION hub.hub_r3_pending(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hub.hub_r3_pending(text) TO hub_app;
CREATE FUNCTION hub.hub_partner_identity(partner text) RETURNS SETOF hub.partners
LANGUAGE sql SECURITY DEFINER SET search_path=hub,pg_temp AS $$
 SELECT * FROM hub.partners WHERE id=partner AND enabled
$$;
ALTER FUNCTION hub.hub_partner_identity(text) OWNER TO hub_platform;
REVOKE ALL ON FUNCTION hub.hub_partner_identity(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hub.hub_partner_identity(text) TO hub_app;
""")


def downgrade() -> None:
    raise RuntimeError(
        "R3 contains durable memory and trigger identities; restore a verified backup to roll back."
    )
