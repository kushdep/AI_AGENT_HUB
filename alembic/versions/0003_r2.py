"""R2 durable child-run tree and knowledge storage."""

from alembic import op

revision = "0003_r2"
down_revision = "0002_r1"
branch_labels = None
depends_on = None

UPGRADE_SQL = """
CREATE EXTENSION IF NOT EXISTS vector;
ALTER TABLE hub.runs DROP CONSTRAINT runs_status_check;
ALTER TABLE hub.runs ADD CONSTRAINT runs_status_check CHECK
 (status IN ('queued','running','waiting_approval','waiting_children','succeeded','failed','cancelled'));
DROP INDEX hub.runs_one_active_per_session;
CREATE UNIQUE INDEX runs_one_active_per_session ON hub.runs(session_id)
 WHERE session_id IS NOT NULL AND status IN ('queued','running','waiting_approval','waiting_children');
ALTER TABLE hub.runs
 ADD COLUMN parent_run_id text,
 ADD COLUMN root_run_id text,
 ADD COLUMN depth integer NOT NULL DEFAULT 0 CHECK(depth BETWEEN 0 AND 3),
 ADD COLUMN child_key text,
 ADD COLUMN pending_children jsonb NOT NULL DEFAULT '[]',
 ADD COLUMN tree_usage jsonb,
 ADD COLUMN tree_bounds jsonb NOT NULL DEFAULT '{}',
 ADD COLUMN budget_tokens integer NOT NULL DEFAULT 64000 CHECK(budget_tokens > 0),
 ADD COLUMN budget_cost_usd numeric(16,8) NOT NULL DEFAULT 1 CHECK(budget_cost_usd > 0),
 ADD CONSTRAINT runs_tenant_id_uq UNIQUE(tenant_id,id);
UPDATE hub.runs SET root_run_id=id;
ALTER TABLE hub.runs ALTER COLUMN root_run_id SET NOT NULL;
ALTER TABLE hub.runs ADD CONSTRAINT runs_parent_fk FOREIGN KEY(tenant_id,parent_run_id)
 REFERENCES hub.runs(tenant_id,id);
ALTER TABLE hub.runs ADD CONSTRAINT runs_root_fk FOREIGN KEY(tenant_id,root_run_id)
 REFERENCES hub.runs(tenant_id,id);
ALTER TABLE hub.runs ADD CONSTRAINT runs_tree_check CHECK
 ((parent_run_id IS NULL AND root_run_id=id AND depth=0) OR
  (parent_run_id IS NOT NULL AND root_run_id<>id AND depth>0 AND session_id IS NULL AND child_key IS NOT NULL));
CREATE UNIQUE INDEX runs_child_key_uq ON hub.runs(tenant_id,parent_run_id,child_key)
 WHERE parent_run_id IS NOT NULL;
CREATE INDEX runs_root_idx ON hub.runs(tenant_id,root_run_id);
ALTER TABLE hub.agents ADD COLUMN capabilities text[] NOT NULL DEFAULT '{}';
ALTER TABLE hub.agent_versions ADD COLUMN capabilities text[] NOT NULL DEFAULT '{}';
CREATE FUNCTION hub.hub_check_agent_version() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP <> 'INSERT' THEN RAISE EXCEPTION 'Agent versions are immutable'; END IF;
 IF NOT EXISTS(SELECT 1 FROM hub.agents WHERE id=NEW.agent_id
               AND tenant_id IS NOT DISTINCT FROM NEW.tenant_id)
 THEN RAISE EXCEPTION 'Agent version tenant mismatch'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER agent_versions_immutable BEFORE INSERT OR UPDATE OR DELETE ON hub.agent_versions
 FOR EACH ROW EXECUTE FUNCTION hub.hub_check_agent_version();
CREATE INDEX agents_capabilities_idx ON hub.agents USING gin(capabilities);

CREATE TABLE hub.kb_collections (
 id text PRIMARY KEY, tenant_id text NOT NULL, name text NOT NULL,
 embedding_alias text NOT NULL DEFAULT 'embed', embedding_agent_id text NOT NULL, dimensions integer NOT NULL CHECK(dimensions>0),
 created_at timestamptz NOT NULL DEFAULT now(), UNIQUE(tenant_id,id), UNIQUE(tenant_id,name)
);
CREATE TABLE hub.kb_documents (
 id text PRIMARY KEY, tenant_id text NOT NULL, collection_id text NOT NULL,
 name text NOT NULL, doc_id text NOT NULL, content_type text NOT NULL,
 status text NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','indexing','ready','failed','deleted')),
 generation integer NOT NULL DEFAULT 1, error text,
 created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(tenant_id,id), FOREIGN KEY(tenant_id,collection_id) REFERENCES hub.kb_collections(tenant_id,id)
);
CREATE TABLE hub.kb_chunks (
 id text PRIMARY KEY, tenant_id text NOT NULL, document_id text NOT NULL,
 generation integer NOT NULL, ordinal integer NOT NULL, content text NOT NULL,
 embedding public.vector NOT NULL,
 source jsonb NOT NULL DEFAULT '{}',
 UNIQUE(tenant_id,document_id,generation,ordinal),
 FOREIGN KEY(tenant_id,document_id) REFERENCES hub.kb_documents(tenant_id,id) ON DELETE CASCADE
);
CREATE INDEX kb_chunks_document_idx ON hub.kb_chunks(tenant_id,document_id,generation);
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)
    for table in ("kb_collections", "kb_documents", "kb_chunks"):
        op.execute(f"ALTER TABLE hub.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE hub.{table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON hub.{table} USING "
            "(tenant_id = nullif(current_setting('app.tenant_id',true),'')) "
            "WITH CHECK (tenant_id = nullif(current_setting('app.tenant_id',true),''))"
        )
        op.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON hub.{table} TO hub_app,hub_platform")
    op.execute("""
CREATE FUNCTION hub.hub_find_waiting_parents(max_rows integer)
RETURNS TABLE(tenant_id text,run_id text) LANGUAGE sql SECURITY DEFINER SET search_path=hub,pg_temp AS $$
 SELECT p.tenant_id,p.id FROM hub.runs p
 WHERE p.status='waiting_children' AND jsonb_array_length(p.pending_children)>0
 AND NOT EXISTS(SELECT 1 FROM hub.runs c WHERE c.tenant_id=p.tenant_id AND c.parent_run_id=p.id
   AND c.id IN (SELECT jsonb_array_elements_text(p.pending_children))
   AND c.status NOT IN ('succeeded','failed','cancelled'))
 ORDER BY p.updated_at LIMIT max_rows
$$;
ALTER FUNCTION hub.hub_find_waiting_parents(integer) OWNER TO hub_platform;
REVOKE ALL ON FUNCTION hub.hub_find_waiting_parents(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hub.hub_find_waiting_parents(integer) TO hub_app;
CREATE FUNCTION hub.hub_find_pending_ingestion()
RETURNS TABLE(tenant_id text,id text,generation integer)
LANGUAGE sql SECURITY DEFINER SET search_path=hub,pg_temp AS $$
 SELECT tenant_id,id,generation FROM hub.kb_documents
 WHERE status='queued' AND updated_at < now()-interval '60 seconds' ORDER BY updated_at LIMIT 100
$$;
ALTER FUNCTION hub.hub_find_pending_ingestion() OWNER TO hub_platform;
REVOKE ALL ON FUNCTION hub.hub_find_pending_ingestion() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hub.hub_find_pending_ingestion() TO hub_app;

""")


def downgrade() -> None:
    op.execute("""
DO $$ BEGIN
 IF EXISTS(SELECT 1 FROM hub.runs WHERE parent_run_id IS NOT NULL OR status='waiting_children')
 THEN RAISE EXCEPTION 'Cannot downgrade while R2 run trees exist'; END IF;
END $$;
DROP FUNCTION hub.hub_find_waiting_parents(integer);
DROP FUNCTION hub.hub_find_pending_ingestion();
DROP TABLE hub.kb_chunks,hub.kb_documents,hub.kb_collections;
DROP TRIGGER agent_versions_immutable ON hub.agent_versions;
DROP FUNCTION hub.hub_check_agent_version();
DROP INDEX hub.agents_capabilities_idx;
ALTER TABLE hub.agents DROP COLUMN capabilities;
ALTER TABLE hub.agent_versions DROP COLUMN capabilities;
ALTER TABLE hub.runs DROP CONSTRAINT runs_tree_check, DROP CONSTRAINT runs_parent_fk,
 DROP CONSTRAINT runs_root_fk, DROP CONSTRAINT runs_tenant_id_uq;
DROP INDEX hub.runs_root_idx;
DROP INDEX hub.runs_child_key_uq;
ALTER TABLE hub.runs DROP COLUMN parent_run_id, DROP COLUMN root_run_id, DROP COLUMN depth,
 DROP COLUMN child_key, DROP COLUMN pending_children, DROP COLUMN tree_bounds,
 DROP COLUMN budget_tokens, DROP COLUMN budget_cost_usd, DROP COLUMN tree_usage;
ALTER TABLE hub.runs DROP CONSTRAINT runs_status_check;
ALTER TABLE hub.runs ADD CONSTRAINT runs_status_check CHECK
 (status IN ('queued','running','waiting_approval','succeeded','failed','cancelled'));
DROP INDEX hub.runs_one_active_per_session;
CREATE UNIQUE INDEX runs_one_active_per_session ON hub.runs(session_id)
 WHERE session_id IS NOT NULL AND status IN ('queued','running','waiting_approval');
""")
