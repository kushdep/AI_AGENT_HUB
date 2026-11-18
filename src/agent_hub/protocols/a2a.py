"""A2A 1.0 JSON-RPC task-to-run mapping."""

from __future__ import annotations

from typing import Any

from agent_hub.common.errors import Conflict, NotFound
from agent_hub.common.ids import derived_id
from agent_hub.common.jsonutil import request_hash
from agent_hub.common.run_types import RunMode
from agent_hub.common.time import to_rfc3339

STATES = {
    "queued": "TASK_STATE_SUBMITTED",
    "running": "TASK_STATE_WORKING",
    "waiting_children": "TASK_STATE_WORKING",
    "waiting_approval": "TASK_STATE_INPUT_REQUIRED",
    "succeeded": "TASK_STATE_COMPLETED",
    "failed": "TASK_STATE_FAILED",
    "cancelled": "TASK_STATE_CANCELED",
}


def task_view(id_: str, run: Any) -> dict[str, Any]:
    task = {
        "id": id_,
        "contextId": run.id,
        "status": {
            "state": STATES[run.status],
            "timestamp": to_rfc3339(run.finished_at or run.started_at or run.created_at),
        },
    }
    if run.output:
        task["artifacts"] = [
            {
                "artifactId": run.id + ":output",
                "name": "Agent response",
                "parts": [{"text": run.output.get("message", "")}],
            }
        ]
    return task


def agent_card(enabled: Any, base_url: str) -> dict[str, Any]:
    spec = enabled.spec.get("spec", {})
    return {
        "name": enabled.agent.title,
        "description": enabled.agent.description,
        "version": str(enabled.version),
        "supportedInterfaces": [
            {
                "url": base_url.rstrip("/") + "/a2a/" + enabled.agent.id,
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "capabilities": {"streaming": True, "pushNotifications": False, "extendedAgentCard": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "securitySchemes": {"partnerBearer": {"httpAuthSecurityScheme": {"scheme": "bearer"}}},
        "securityRequirements": [{"schemes": {"partnerBearer": {"list": []}}}],
        "skills": [
            {"id": c, "name": c, "description": c, "tags": [c]}
            for c in spec.get("capabilities") or [enabled.agent.name]
        ],
    }


class A2AService:
    def __init__(self, store: Any, manager: Any) -> None:
        self.store, self.manager = store, manager

    async def send(self, p: Any, partner: str, agent: str, params: dict[str, Any]) -> dict[str, Any]:
        message = params.get("message")
        if not isinstance(message, dict) or message.get("role") != "ROLE_USER":
            raise ValueError("A2A requires a ROLE_USER message")
        id_ = message.get("messageId")
        parts = message.get("parts")
        if (
            not isinstance(id_, str)
            or not id_
            or len(id_) > 200
            or not isinstance(parts, list)
            or not 1 <= len(parts) <= 32
        ):
            raise ValueError("Invalid message ID or parts")
        if any(not isinstance(part, dict) or not isinstance(part.get("text"), str) for part in parts):
            raise ValueError("Only text parts are supported")
        content = "\n".join(part["text"] for part in parts)
        if not content or len(content) > 100000 or message.get("taskId"):
            raise ValueError("Send a bounded new text task; task continuation is not supported")
        task_id = derived_id("a2t", p.tenant_id, partner, agent, id_)
        body_hash = request_hash({"agent": agent, "message": message})
        existing = await self.store.list(
            "a2a_tasks", p.tenant_id, {"id": task_id, "partner_id": partner}, limit=1
        )
        if existing:
            if existing[0]["request_hash"] != body_hash:
                raise Conflict("Message ID was reused with different content.")
            return await self.get(p, partner, task_id)
        created = await self.manager.create_run(
            p,
            agent_id=agent,
            session_id=None,
            input={"message": content},
            mode=RunMode.ASYNC,
            metadata={},
            idempotency_key="a2a:" + task_id,
            request_hash=body_hash,
        )
        await self.store.insert(
            "a2a_tasks",
            p.tenant_id,
            {"id": task_id, "partner_id": partner, "run_id": created.run.id, "request_hash": body_hash},
            dedupe=True,
        )
        return task_view(task_id, created.run)

    async def owned(self, p: Any, partner: str, id_: str) -> Any:
        row = await self.store.get("a2a_tasks", p.tenant_id, id_)
        if row["partner_id"] != partner:
            raise NotFound("task", id_)
        return await self.manager.get_owned(p, row["run_id"])

    async def get(self, p: Any, partner: str, id_: str) -> dict[str, Any]:
        return task_view(id_, await self.owned(p, partner, id_))

    async def cancel(self, p: Any, partner: str, id_: str) -> dict[str, Any]:
        run = await self.owned(p, partner, id_)
        await self.manager.cancel_run(p, run.id, "A2A cancellation")
        return await self.get(p, partner, id_)
