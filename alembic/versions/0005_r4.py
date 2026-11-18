"""R4 immutable evaluation datasets, replay reports and publish baselines."""

from alembic import op

revision = "0005_r4"
down_revision = "0004_r3"
branch_labels = None
depends_on = None

TABLES = {
    "eval_datasets": "id text NOT NULL,name text NOT NULL,revision int NOT NULL,cases jsonb NOT NULL,created_by text NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(tenant_id,id,revision)",
    "eval_reports": "id text NOT NULL,agent_id text NOT NULL,spec_hash text NOT NULL,tools_hash text NOT NULL,dataset_id text NOT NULL,dataset_revision int NOT NULL,score double precision NOT NULL CHECK(score BETWEEN 0 AND 1),cases jsonb NOT NULL,recording_hash text NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(tenant_id,id)",
    "eval_baselines": "id text NOT NULL,agent_id text NOT NULL,UNIQUE(tenant_id,agent_id),dataset_id text NOT NULL,dataset_revision int NOT NULL,min_score double precision NOT NULL DEFAULT 0.9,max_drop double precision NOT NULL DEFAULT 0,report_id text NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(tenant_id,id)",
}


def upgrade() -> None:
    op.execute("ALTER TABLE hub.webhook_subscriptions ADD COLUMN secret_prev_kek_id text")
    op.execute(
        "UPDATE hub.webhook_subscriptions SET secret_prev_kek_id=kek_id WHERE secret_prev_enc IS NOT NULL"
    )
    for table, ddl in TABLES.items():
        op.execute(f"CREATE TABLE hub.{table}(tenant_id text NOT NULL,{ddl})")
        op.execute(f"ALTER TABLE hub.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE hub.{table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON hub.{table} USING(tenant_id=current_setting('app.tenant_id',true)) WITH CHECK(tenant_id=current_setting('app.tenant_id',true))"
        )
        op.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON hub.{table} TO hub_app,hub_platform")
    op.execute(
        "CREATE INDEX eval_candidate_idx ON hub.eval_reports(tenant_id,agent_id,spec_hash,tools_hash,created_at DESC)"
    )
    op.execute("""
CREATE FUNCTION hub.hub_immutable_eval() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Evaluation datasets and reports are immutable'; END $$;
CREATE TRIGGER eval_datasets_immutable BEFORE UPDATE OR DELETE ON hub.eval_datasets
 FOR EACH ROW EXECUTE FUNCTION hub.hub_immutable_eval();
CREATE TRIGGER eval_reports_immutable BEFORE UPDATE OR DELETE ON hub.eval_reports
 FOR EACH ROW EXECUTE FUNCTION hub.hub_immutable_eval();
""")


def downgrade() -> None:
    raise RuntimeError("Evaluation history is immutable; restore a verified backup to roll back.")
