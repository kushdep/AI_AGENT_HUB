from __future__ import annotations

import contextlib
import json
from typing import Any

from agent_hub.common.errors import Conflict, Forbidden, NotFound
from agent_hub.common.ids import new_id
from agent_hub.common.jsonutil import request_hash
from agent_hub.common.run_types import RunMode
from agent_hub.common.time import utcnow
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.observability.logging import get_logger
from agent_hub.triggers.cron import due_ticks

log = get_logger(__name__)
STREAM = "hub:triggers"


def path_get(data: Any, path: str) -> Any:
    current = data
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            raise ValueError("Input mapping path does not exist")
        current = current[part]
    return current


def map_input(mapping: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    result = {
        key: path_get(event, value[1:]) if isinstance(value, str) and value.startswith("$") else value
        for key, value in mapping.items()
    }
    if not isinstance(result.get("message"), str) or not result["message"] or len(result["message"]) > 100000:
        raise ValueError("Trigger input must map a bounded message string")
    return result


class TriggerService:
    def __init__(self, store: Any, manager: Any, redis: Any) -> None:
        self.store, self.manager, self.redis = store, manager, redis

    async def principal(self, tenant: str, id_: str) -> Principal:
        row = await self.store.get("service_principals", tenant, id_)
        if not row["enabled"]:
            raise Forbidden("Service principal has been disabled.")
        roles = frozenset(HubRole(r) for r in row["roles"])
        if roles - {HubRole.USER, HubRole.TOOL_INVOKER}:
            raise Forbidden("Service principals cannot hold human approval or administrative roles.")
        return Principal(
            tenant_id=tenant,
            tenant_external_id="",
            user_id="service:" + id_,
            roles=roles,
            scopes=frozenset(row["scopes"]),
            client_app="trigger",
            request_id=new_id("req"),
            gateway_id="service-principal",
        )

    async def event(
        self, tenant: str, event_id: str, event_type: str, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        if not event_id or len(event_id) > 200 or len(json.dumps(payload)) > 100000:
            raise ValueError("Invalid event")
        receipts = []
        for trigger in await self.store.list(
            "triggers", tenant, {"event_type": event_type, "enabled": True}, limit=500
        ):
            try:
                matches = all(path_get(payload, key) == value for key, value in trigger["conditions"].items())
                await self.principal(tenant, trigger["principal_id"])
            except (ValueError, NotFound, Forbidden):
                continue
            if not matches:
                continue
            input_ = map_input(trigger["input_mapping"], payload)
            receipt = await self.store.insert(
                "trigger_receipts",
                tenant,
                {
                    "id": new_id("trc"),
                    "source_kind": "event",
                    "source_id": trigger["id"],
                    "event_id": event_id,
                    "principal_id": trigger["principal_id"],
                    "agent_id": trigger["agent_id"],
                    "input": input_,
                },
                dedupe=True,
            )
            if receipt:
                receipts.append(receipt)
                await self.redis.xadd(
                    STREAM, {"tenant_id": tenant, "receipt_id": receipt["id"]}, maxlen=1000000
                )
        return receipts

    async def dispatch(self, tenant: str, id_: str) -> str:
        receipt = await self.store.get("trigger_receipts", tenant, id_)
        if receipt.get("run_id"):
            return receipt["run_id"]
        p = await self.principal(tenant, receipt["principal_id"])
        result = await self.manager.create_run(
            p,
            agent_id=receipt["agent_id"],
            session_id=None,
            input=receipt["input"],
            mode=RunMode.EVENT if receipt["source_kind"] == "event" else RunMode.SCHEDULED,
            metadata={},
            idempotency_key="trigger:" + receipt["id"],
            request_hash=request_hash(receipt["input"]),
        )
        await self.store.update("trigger_receipts", tenant, id_, {"run_id": result.run.id})
        return result.run.id

    async def tick(self, now: Any = None) -> int:
        now = now or utcnow()
        count = 0
        for tenant, id_ in await self.store.pending("schedules"):
            schedule = await self.store.get("schedules", tenant, id_)
            try:
                await self.principal(tenant, schedule["principal_id"])
            except (NotFound, Forbidden):
                log.warning("schedule_principal_disabled", schedule_id=id_)
                continue
            ticks = due_ticks(
                schedule["cron"], schedule["timezone"], schedule["last_tick"], now, schedule["misfire"]
            )
            for instant in ticks:
                receipt = await self.store.insert(
                    "trigger_receipts",
                    tenant,
                    {
                        "id": new_id("trc"),
                        "source_kind": "schedule",
                        "source_id": id_,
                        "event_id": instant.isoformat(),
                        "principal_id": schedule["principal_id"],
                        "agent_id": schedule["agent_id"],
                        "input": schedule["input"],
                    },
                    dedupe=True,
                )
                if receipt:
                    count += 1
                    await self.redis.xadd(
                        STREAM, {"tenant_id": tenant, "receipt_id": receipt["id"]}, maxlen=1000000
                    )
            with contextlib.suppress(Conflict):
                await self.store.update(
                    "schedules",
                    tenant,
                    id_,
                    {"last_tick": now.replace(second=0, microsecond=0)},
                    expected={"last_tick": schedule["last_tick"]},
                )
        return count

    async def reconcile(self) -> int:
        count = 0
        for tenant, id_ in await self.store.pending("receipts"):
            await self.dispatch(tenant, id_)
            count += 1
        return count
