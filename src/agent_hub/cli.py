"""``agent-hub`` command line: ``api``, ``worker``, ``tool-executor``, ``webhook-dispatcher``, ``migrate``."""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer
import yaml

from agent_hub.common.settings import get_settings
from agent_hub.store.backend import open_database, store_classes

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command()
def api() -> None:
    """Serve the public API and the internal probe port."""
    from agent_hub.api.main import run_api

    asyncio.run(run_api(get_settings()))


@app.command()
def worker() -> None:
    """Consume runs from the queue and execute graphs."""
    from agent_hub.worker.main import run_worker

    asyncio.run(run_worker(get_settings()))


@app.command("knowledge-worker")
def knowledge_worker() -> None:
    """Index tenant documents from hub:ingest."""
    from agent_hub.knowledge.worker import run_knowledge_worker

    asyncio.run(run_knowledge_worker(get_settings()))


@app.command("sandbox-proxy")
def sandbox_proxy() -> None:
    from agent_hub.sandbox.proxy import run_proxy

    asyncio.run(run_proxy())


@app.command("protocol-gateway")
def protocol_gateway() -> None:
    from agent_hub.api.protocol_gateway import run_protocol_gateway

    asyncio.run(run_protocol_gateway(get_settings()))


@app.command("event-ingestor")
def event_ingestor() -> None:
    from agent_hub.triggers.process import run_process

    asyncio.run(run_process(get_settings(), "event-ingestor"))


@app.command("scheduler")
def scheduler() -> None:
    from agent_hub.triggers.process import run_process

    asyncio.run(run_process(get_settings(), "scheduler"))


@app.command("tool-executor")
def tool_executor() -> None:
    """Consume tool calls from ``hub:tools`` and execute them."""
    from agent_hub.tools.executor.main import run_tool_executor

    asyncio.run(run_tool_executor(get_settings()))


@app.command("webhook-dispatcher")
def webhook_dispatcher() -> None:
    """Consume webhook deliveries from ``hub:webhooks`` and POST them to subscribers."""
    from agent_hub.webhooks.dispatcher.main import run_webhook_dispatcher

    asyncio.run(run_webhook_dispatcher(get_settings()))


@app.command("audit-verify")
def audit_verify(
    tenant: str = typer.Option(..., help="Tenant id, or _platform for the platform scope."),
) -> None:
    """Recompute a tenant's audit hash chain; exits 1 on any mismatch."""
    asyncio.run(_audit_verify(tenant))


async def _audit_verify(tenant: str) -> None:
    from agent_hub.audit.verify import verify_tenant

    settings = get_settings()
    db = open_database(settings, "app", pool_size=1)
    try:
        check = await verify_tenant(store_classes(db).AuditStore(db), tenant)
    finally:
        await db.close()
    typer.echo(f"checked {check.checked} rows, head seq {check.last_seq}, hash {check.last_hash.hex()}")
    for item in check.breaks:
        typer.echo(f"break at seq {item.seq}: {item.reason}", err=True)
    if not check.ok:
        raise typer.Exit(1)


@app.command("partition-sql")
def partition_sql(output: Path, partitions: int = 16) -> None:
    """Write a tenant hash partition migration for operator review; executes no SQL."""
    from agent_hub.operations.partition import partition_sql as render

    output.write_text(render(partitions))
    typer.echo(str(output))


@app.command("kek-rotate")
def kek_rotate(apply: bool = False) -> None:
    """Verify encrypted rows, or rewrap them when --apply is supplied. Keep both KEKs loaded."""
    import json

    from agent_hub.common.crypto import KeyRing
    from agent_hub.operations.rotation import rotate

    settings = get_settings()
    kek = settings.kek
    if not kek:
        raise typer.BadParameter("HUB_KEK is required")

    async def work() -> dict:
        db = open_database(settings, "platform", pool_size=1)
        try:
            return await rotate(db, KeyRing.parse(kek), apply=apply)
        finally:
            await db.close()

    typer.echo(json.dumps({"applied": apply, "rows": asyncio.run(work())}))


@app.command("migrate-to-mongo")
def migrate_to_mongo(
    verify_only: bool = typer.Option(False, help="Only compare per-tenant counts; copy nothing."),
    table: list[str] = typer.Option(None, help="Copy only these collections (repeatable)."),
) -> None:
    """Copy every Postgres table into MongoDB (idempotent upserts), then compare per-tenant counts and
    verify each tenant's audit chain. Run with writes stopped; see the cutover runbook."""
    import json

    from agent_hub.audit.verify import verify_tenant
    from agent_hub.operations.mongo_etl import compare_counts, copy_all
    from agent_hub.store.db import Database
    from agent_hub.store.mongo.db import MongoDatabase
    from agent_hub.store.mongo.governance_repositories import AuditStore as MongoAuditStore
    from agent_hub.store.mongo.migrate import migrate as apply_schema

    settings = get_settings()
    pg_url = settings.platform_database_url
    mongo_url = settings.mongo_migrate_url or settings.mongo_platform_url or settings.mongo_url
    if not pg_url or not mongo_url:
        raise typer.BadParameter(
            "HUB_PLATFORM_DATABASE_URL and HUB_MONGO_MIGRATE_URL (or HUB_MONGO_URL) are required"
        )

    async def work() -> int:
        pg = Database(pg_url, platform_url=pg_url, pool_size=2)
        mongo = MongoDatabase(
            mongo_url, database=settings.mongo_database, platform_url=mongo_url, pool_size=4
        )
        try:
            if not verify_only:
                await apply_schema(mongo, event_ttl_days=settings.mongo_event_ttl_days)
                written = await copy_all(pg, mongo, only=set(table) if table else None)
                typer.echo(json.dumps({"copied": written}))
            mismatches = await compare_counts(pg, mongo)
            typer.echo(json.dumps({"count_mismatches": mismatches}, default=str))
            broken = 0
            tenants = await mongo.platform_db["audit_heads"].distinct("tenant_id")
            for tenant in tenants:
                check = await verify_tenant(MongoAuditStore(mongo), tenant)
                if not check.ok:
                    broken += 1
                    typer.echo(
                        f"audit chain broken for {tenant}: {[b.reason for b in check.breaks][:3]}", err=True
                    )
            typer.echo(json.dumps({"audit_tenants_checked": len(tenants), "audit_chains_broken": broken}))
            return 1 if mismatches or broken else 0
        finally:
            await mongo.close()
            await pg.close()

    if asyncio.run(work()):
        raise typer.Exit(1)


@app.command("backup")
def backup(output: Path) -> None:
    """Archive Postgres; HUB_MIGRATE_DATABASE_URL must have backup privileges."""
    from agent_hub.operations.backup import backup as archive

    url = get_settings().migrate_database_url
    if not url:
        raise typer.BadParameter("HUB_MIGRATE_DATABASE_URL is required")
    archive(url, output)
    typer.echo(str(output))


@app.command("restore")
def restore(archive: Path, confirm_empty_database: str = typer.Option(...)) -> None:
    """Restore only into an explicitly named empty database, after verifying its checksum."""
    from agent_hub.operations.backup import restore as restore_archive

    url = get_settings().migrate_database_url
    if not url:
        raise typer.BadParameter("HUB_MIGRATE_DATABASE_URL is required")
    restore_archive(url, archive, confirm_empty_database)
    typer.echo("Restore completed; verify audit chains and service dependencies before accepting traffic.")


@app.command("capacity-fakes")
def capacity_fakes(port: int = 4100) -> None:
    """Serve local fake model/tool upstreams for development capacity tests."""
    import uvicorn

    from agent_hub.api.capacity_fakes import create_fake_upstreams

    if get_settings().env == "prod":
        raise typer.BadParameter("Capacity fixtures cannot run in production")
    uvicorn.run(create_fake_upstreams(), host="127.0.0.1", port=port)


@app.command("eval-replay")
def eval_replay(spec: Path, dataset: Path, output: Path) -> None:
    """Replay a golden set through the real graph without live providers."""
    from agent_hub.evaluation.cli import offline

    report = asyncio.run(offline(spec, dataset, output))
    typer.echo(f"score={report['score']:.4f} cases={len(report['cases'])} report={output}")


@app.command("eval-gate")
def eval_gate(candidate: Path, baseline: Path) -> None:
    """Fail CI on a changed dataset or a quality regression."""
    import json

    from agent_hub.evaluation.cli import gate

    if not gate(json.loads(candidate.read_text()), json.loads(baseline.read_text())):
        typer.echo("Evaluation regression gate failed.", err=True)
        raise typer.Exit(1)
    typer.echo("Evaluation regression gate passed.")


@app.command("eval-import-langfuse")
def eval_import_langfuse(name: str, output: Path) -> None:
    """Export bounded Langfuse dataset cases with metadata.hub replay recordings."""
    import json

    from agent_hub.evaluation.cli import import_langfuse

    output.write_text(json.dumps(asyncio.run(import_langfuse(name)), indent=2) + "\n")
    typer.echo(str(output))


@app.command()
def migrate(
    skip_agents: bool = typer.Option(False, help="Do not sync config/agents into platform agents."),
) -> None:
    """Apply Alembic migrations, set up checkpoint tables, create the consumer group, sync platform agents."""
    from alembic import command
    from alembic.config import Config

    settings = get_settings()
    settings.require("migrate")
    if settings.store_backend == "mongo":
        asyncio.run(_mongo_migrate())
    else:
        root = Path.cwd()
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "alembic"))
        command.upgrade(config, "head")
        typer.echo("alembic: upgraded to head")
    asyncio.run(_post_migrate(skip_agents))


async def _mongo_migrate() -> None:
    from agent_hub.store.mongo.migrate import migrate as apply_schema

    settings = get_settings()
    db = open_database(settings, "migrate", pool_size=2)
    users = {
        name: password
        for name, password in (
            ("hub_app", settings.mongo_app_password),
            ("hub_platform", settings.mongo_platform_password),
        )
        if password
    }
    try:
        for change in await apply_schema(db, event_ttl_days=settings.mongo_event_ttl_days, users=users):
            typer.echo(f"mongo: {change}")
    finally:
        await db.close()
    typer.echo("mongo: schema ready")


async def _post_migrate(skip_agents: bool) -> None:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg import AsyncConnection
    from psycopg.rows import dict_row

    from agent_hub.common.redis_client import connect_redis
    from agent_hub.common.specs import AgentSpec
    from agent_hub.runs.queue import RunQueue
    from agent_hub.store import txops
    from agent_hub.store.db import with_driver
    from agent_hub.tools.native.loader import sync_native_tools
    from agent_hub.tools.queue import ToolQueue
    from agent_hub.tools.registry import ToolRegistry
    from agent_hub.webhooks.outbox import WebhookQueue

    settings = get_settings()
    if settings.store_backend == "postgres" and settings.lg_database_url:
        conn = await AsyncConnection.connect(
            with_driver(settings.lg_database_url, None),
            autocommit=True,
            prepare_threshold=0,
            row_factory=dict_row,
            options="-c search_path=lg",
        )
        async with conn:
            await AsyncPostgresSaver(conn).setup()
        typer.echo("checkpointer: tables ready in schema lg")

    if settings.redis_url:
        redis = connect_redis(settings.redis_url)
        try:
            await RunQueue(redis).ensure_group()
            await ToolQueue(redis).ensure_group()
            await WebhookQueue(redis).ensure_group()
        finally:
            await redis.aclose()
        typer.echo("redis: consumer group ready")

    if settings.store_backend == "postgres" and not settings.platform_database_url:
        return
    db = open_database(settings, "platform", pool_size=2)
    try:
        S = store_classes(db)
        for tool in await sync_native_tools(S.ToolSpecStore(db)):
            typer.echo(
                f"tool {tool.name}: v{tool.version} ({'new version' if tool.changed else 'unchanged'})"
            )
        if skip_agents:
            return
        tool_registry = ToolRegistry(S.ToolSpecStore(db))
        for path in sorted(settings.agents_dir.glob("*.yaml")):
            spec = AgentSpec.parse(yaml.safe_load(path.read_text()))
            tools = await tool_registry.resolve_offered("_platform", spec.spec.tools)
            async with db.platform_session() as session:
                agent_id, version, changed = await txops.sync_platform_agent(
                    session,
                    spec.document(),
                    spec.spec_hash(),
                    created_by="migrate",
                    resolved_tools=[{"name": t.name, "version": t.version} for t in tools],
                )
            state = "new version" if changed else "unchanged"
            typer.echo(f"agent {spec.metadata.name}: {agent_id} v{version} ({state})")
    finally:
        await db.close()


if __name__ == "__main__":
    app()
