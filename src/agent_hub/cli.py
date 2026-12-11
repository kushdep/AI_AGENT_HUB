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


@app.command("backup")
def backup(output: Path) -> None:
    """Archive the hub database with mongodump; HUB_MONGO_MIGRATE_URL must have backup privileges."""
    from agent_hub.operations.backup import backup as archive

    settings = get_settings()
    url = settings.mongo_migrate_url or settings.mongo_url
    if not url:
        raise typer.BadParameter("HUB_MONGO_MIGRATE_URL is required")
    archive(url, output, database=settings.mongo_database)
    typer.echo(str(output))


@app.command("restore")
def restore(archive: Path, confirm_empty_database: str = typer.Option(...)) -> None:
    """Restore only into an explicitly named new database, after verifying its checksum."""
    from agent_hub.operations.backup import restore as restore_archive

    settings = get_settings()
    url = settings.mongo_migrate_url or settings.mongo_url
    if not url:
        raise typer.BadParameter("HUB_MONGO_MIGRATE_URL is required")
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


@app.command("eval-extraction")
def eval_extraction(dataset: Path, responses: Path, output: Path) -> None:
    """Score saved workflow responses (``<responses>/<case id>.json``) against a labelled dataset."""
    import json

    from agent_hub.workflows.library.vehicle_service_history.evaluation import report

    data = json.loads(dataset.read_text())
    saved = {}
    for p in sorted(responses.glob("*.json")):
        try:
            saved[p.stem] = json.loads(p.read_text())
        except json.JSONDecodeError:  # an HTTP error body ("Internal Server Error"): scored as missing
            typer.echo(f"skipped {p.name}: not JSON", err=True)
    # scripts/vsh_batch.sh names a response after its file (one trailing space dropped), not the case id.
    for case in data.get("cases", []):
        if case["id"] not in saved and case.get("documents"):
            stem = Path(case["documents"][0]).stem
            stem = stem[:-1] if stem.endswith(" ") else stem
            if stem in saved:
                saved[case["id"]] = saved[stem]
    result = report(data, saved)
    output.write_text(json.dumps(result, indent=2) + "\n")
    timing = result["duration_ms"]
    typer.echo(
        f"accuracy={result['accuracy']} visit_recall={result['visit_recall']} "
        f"visit_precision={result['visit_precision']} median_ms={timing['median']} max_ms={timing['max']} "
        f"cases={len(result['cases'])} missing={result['cases_missing']} report={output}"
    )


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
    """Apply the MongoDB schema (collections, validators, indexes, roles), create the Redis consumer
    groups and sync native tools and platform agents."""
    settings = get_settings()
    settings.require("migrate")
    asyncio.run(_mongo_migrate())
    asyncio.run(_post_migrate(skip_agents))


@app.command("migrate-ids")
def migrate_ids_cmd(
    collections: list[str] | None = typer.Option(None, help="Only these collections (default: all)."),
    keep_old: bool = typer.Option(True, help="Keep <name>__old until sign-off."),
    drop_old: bool = typer.Option(False, "--drop-old", help="Drop <name>__old collections and exit."),
    batch: int = typer.Option(1000, help="Insert batch size."),
) -> None:
    """Copy each collection so every document gets an ObjectId _id. Writers must be stopped."""
    settings = get_settings()
    settings.require("migrate")
    asyncio.run(_mongo_migrate_ids(collections, keep_old, drop_old, batch))


async def _mongo_migrate_ids(
    collections: list[str] | None, keep_old: bool, drop_old: bool, batch: int
) -> None:
    from agent_hub.operations.migrate_ids import drop_old_collections, migrate_ids

    settings = get_settings()
    db = open_database(settings, "migrate", pool_size=2)
    try:
        if drop_old:
            for change in await drop_old_collections(db, collections=collections):
                typer.echo(f"mongo: {change}")
            return
        for change in await migrate_ids(
            db,
            collections=collections,
            keep_old=keep_old,
            batch=batch,
            event_ttl_days=settings.mongo_event_ttl_days,
        ):
            typer.echo(f"mongo: {change}")
    finally:
        await db.close()
    typer.echo("mongo: objectid migration done")


async def _mongo_migrate() -> None:
    from agent_hub.store.migrate import migrate as apply_schema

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
        applied = await apply_schema(
            db,
            event_ttl_days=settings.mongo_event_ttl_days,
            users=users,
            service_history=settings.service_history_database,
        )
        for change in applied:
            typer.echo(f"mongo: {change}")
    finally:
        await db.close()
    typer.echo("mongo: schema ready")


async def _post_migrate(skip_agents: bool) -> None:
    from agent_hub.common.redis_client import connect_redis
    from agent_hub.common.specs import AgentSpec
    from agent_hub.runs.queue import RunQueue
    from agent_hub.store import txops
    from agent_hub.tools.native.loader import sync_native_tools
    from agent_hub.tools.queue import ToolQueue
    from agent_hub.tools.registry import ToolRegistry
    from agent_hub.webhooks.outbox import WebhookQueue

    settings = get_settings()
    if settings.redis_url:
        redis = connect_redis(settings.redis_url)
        try:
            await RunQueue(redis).ensure_group()
            await ToolQueue(redis).ensure_group()
            await WebhookQueue(redis).ensure_group()
        finally:
            await redis.aclose()
        typer.echo("redis: consumer group ready")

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
