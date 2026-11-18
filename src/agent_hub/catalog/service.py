from __future__ import annotations

from typing import Any

from agent_hub.common.errors import HubError, NotFound
from agent_hub.common.ids import derived_id
from agent_hub.store.extensions import ExtensionStore


class CatalogService:
    def __init__(self, store: ExtensionStore, manager: Any) -> None:
        self.store, self.manager = store, manager

    async def search(self, tenant: str, query: str, limit: int = 5) -> dict[str, Any]:
        terms = query.casefold().split()
        versions = await self.store.list("skills", tenant, limit=500)
        latest: dict[str, Any] = {}
        for row in versions:
            latest.setdefault(row["id"], row)
        ranked = sorted(
            latest.values(),
            key=lambda r: sum(t in (r["name"] + " " + r["description"]).casefold() for t in terms),
            reverse=True,
        )
        return {
            "skills": [
                {k: r[k] for k in ("id", "name", "version", "description")}
                for r in ranked
                if not terms or any(t in (r["name"] + " " + r["description"]).casefold() for t in terms)
            ][:limit]
        }

    async def read(self, tenant: str, id_: str, version: int | None = None) -> dict[str, Any]:
        rows = await self.store.list(
            "skills", tenant, {"id": id_, **({"version": version} if version else {})}, limit=1
        )
        if not rows:
            raise NotFound("skill", id_)
        return {k: rows[0][k] for k in ("id", "name", "version", "description", "content")}

    async def research(self, ctx: Any, agent_id: str, question: str, budget_tokens: int) -> dict[str, Any]:
        if not ctx.run_id:
            raise HubError("Deep research requires an agent run.", code="INVALID_ARGUMENTS")
        children = await self.manager.spawn_children(
            ctx.tenant_id,
            ctx.run_id,
            f"research:{ctx.tool_call_id}",
            [
                {
                    "id": "research",
                    "agent_id": agent_id,
                    "budget_tokens": budget_tokens,
                    "input": {
                        "message": question + "\nProduce an evidence-based report with source citations."
                    },
                }
            ],
        )
        child = children[0]
        return {
            "run_id": child["id"],
            "parent_run_id": ctx.run_id,
            "status": child["status"],
            "receipt_id": derived_id("run", ctx.tool_call_id),
            "links": {
                "self": f"/v1/runs/{child['id']}",
                "events": f"/v1/runs/{child['id']}/events",
                "cancel": f"/v1/runs/{child['id']}/cancel",
            },
        }
