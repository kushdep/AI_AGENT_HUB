"""Render an explicit maintenance-window migration; application startup never rewrites hot tables."""

from __future__ import annotations


def partition_sql(partitions: int = 16) -> str:
    if partitions not in {8, 16, 32, 64}:
        raise ValueError("Use 8, 16, 32 or 64 tenant hash partitions")
    statements = [
        (
            "BEGIN; SET LOCAL lock_timeout='5s'; SET LOCAL statement_timeout='30min'; "
            "SET LOCAL row_security=off;"
        ),
        "LOCK TABLE hub.runs,hub.tool_calls IN ACCESS EXCLUSIVE MODE;",
        """DO $$ BEGIN
 IF EXISTS(SELECT 1 FROM pg_constraint WHERE contype='f'
   AND confrelid IN ('hub.runs'::regclass,'hub.tool_calls'::regclass)
   AND conrelid NOT IN ('hub.runs'::regclass,'hub.a2a_tasks'::regclass))
 THEN RAISE EXCEPTION 'Unknown inbound foreign key; review partition migration'; END IF;
 IF EXISTS(SELECT 1 FROM hub.runs WHERE status IN ('queued','running','waiting_children','waiting_approval'))
 OR EXISTS(SELECT 1 FROM hub.tool_calls WHERE status IN ('queued','running','pending_approval'))
 THEN RAISE EXCEPTION 'Drain all runs, waits and tool calls before partitioning'; END IF;
END $$;""",
    ]
    for table in ("runs", "tool_calls"):
        target = table + "_partitioned"
        statements += [
            f"CREATE TABLE hub.{target} (LIKE hub.{table} INCLUDING DEFAULTS INCLUDING CONSTRAINTS "
            "INCLUDING STORAGE INCLUDING COMMENTS) PARTITION BY HASH(tenant_id);",
            f"ALTER TABLE hub.{target} ADD PRIMARY KEY(tenant_id,id);",
        ]
        for part in range(partitions):
            name = f"{target}_{part:02d}"
            statements.append(
                f"CREATE TABLE hub.{name} PARTITION OF hub.{target} "
                f"FOR VALUES WITH (MODULUS {partitions},REMAINDER {part});"
            )
            statements += isolation(name)
        statements += isolation(target)
        statements += [
            # Table names are fixed literals from this module, never user input.
            f"INSERT INTO hub.{target} SELECT * FROM hub.{table};",  # noqa: S608
            f"CREATE TRIGGER {target}_touch BEFORE UPDATE ON hub.{target} "
            "FOR EACH ROW EXECUTE FUNCTION hub.hub_touch_updated_at();",
            f"GRANT SELECT,INSERT,UPDATE,DELETE ON hub.{target} TO hub_app,hub_platform;",
        ]
    statements += [
        "ALTER TABLE hub.a2a_tasks DROP CONSTRAINT a2a_tasks_tenant_id_run_id_fkey;",
        "ALTER TABLE hub.runs RENAME TO runs_unpartitioned;",
        "ALTER TABLE hub.tool_calls RENAME TO tool_calls_unpartitioned;",
        "ALTER TABLE hub.runs_partitioned RENAME TO runs;",
        "ALTER TABLE hub.tool_calls_partitioned RENAME TO tool_calls;",
        "ALTER TABLE hub.runs ADD FOREIGN KEY(session_id) REFERENCES hub.sessions(id);",
        (
            "ALTER TABLE hub.runs ADD CONSTRAINT runs_parent_fk "
            "FOREIGN KEY(tenant_id,parent_run_id) REFERENCES hub.runs(tenant_id,id);"
        ),
        (
            "ALTER TABLE hub.runs ADD CONSTRAINT runs_root_fk "
            "FOREIGN KEY(tenant_id,root_run_id) REFERENCES hub.runs(tenant_id,id);"
        ),
        "ALTER TABLE hub.a2a_tasks ADD FOREIGN KEY(tenant_id,run_id) REFERENCES hub.runs(tenant_id,id);",
        (
            "CREATE UNIQUE INDEX runs_hash_idem_uq ON hub.runs(tenant_id,idempotency_key) "
            "WHERE idempotency_key IS NOT NULL;"
        ),
        (
            "CREATE UNIQUE INDEX runs_hash_session_uq ON hub.runs(tenant_id,session_id) "
            "WHERE session_id IS NOT NULL AND status IN "
            "('queued','running','waiting_children','waiting_approval');"
        ),
        (
            "CREATE UNIQUE INDEX runs_hash_child_uq ON hub.runs(tenant_id,parent_run_id,child_key) "
            "WHERE parent_run_id IS NOT NULL;"
        ),
        "CREATE INDEX runs_hash_status_idx ON hub.runs(tenant_id,status,id DESC);",
        "CREATE INDEX runs_hash_session_idx ON hub.runs(tenant_id,session_id,id);",
        "CREATE INDEX runs_hash_root_idx ON hub.runs(tenant_id,root_run_id);",
        "CREATE INDEX runs_hash_stale_idx ON hub.runs(enqueued_at) WHERE status='queued';",
        (
            "CREATE INDEX runs_hash_request_idx ON hub.runs(tenant_id,request_id) "
            "WHERE request_id IS NOT NULL;"
        ),
        "CREATE UNIQUE INDEX tools_hash_idem_uq ON hub.tool_calls(tenant_id,idempotency_key);",
        "CREATE INDEX tools_hash_run_idx ON hub.tool_calls(tenant_id,run_id) WHERE run_id IS NOT NULL;",
        "CREATE INDEX tools_hash_tool_idx ON hub.tool_calls(tenant_id,tool_name,id DESC);",
        (
            "CREATE INDEX tools_hash_request_idx ON hub.tool_calls(tenant_id,request_id) "
            "WHERE request_id IS NOT NULL;"
        ),
        "CREATE INDEX tools_hash_stale_idx ON hub.tool_calls(created_at) WHERE status='queued';",
        (
            "REVOKE ALL ON hub.runs_unpartitioned,hub.tool_calls_unpartitioned "
            "FROM hub_app,hub_executor,hub_platform;"
        ),
        "ANALYZE hub.runs; ANALYZE hub.tool_calls; COMMIT;",
    ]
    return "\n".join(statements) + "\n"


def isolation(table: str) -> list[str]:
    return [
        f"ALTER TABLE hub.{table} ENABLE ROW LEVEL SECURITY;",
        f"ALTER TABLE hub.{table} FORCE ROW LEVEL SECURITY;",
        (
            f"CREATE POLICY tenant_isolation ON hub.{table} "
            "USING(tenant_id=current_setting('app.tenant_id',true)) "
            "WITH CHECK(tenant_id=current_setting('app.tenant_id',true));"
        ),
    ]
