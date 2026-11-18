"""Redis queue, admission, slots and leases for runs (LLD 03 sections 3.3, 4 and 5)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from agent_hub.common.time import now_ms
from agent_hub.runs import scripts
from agent_hub.runs.fair import FairDelivery, queue_entry
from agent_hub.runs.models import RunMessage

RUNS_STREAM = "hub:runs"
RUNS_GROUP = "workers"
DELAYED_KEY = "hub:runs:delayed"
MAINTENANCE_LOCK = "hub:lock:maintenance"


def lease_key(run_id: str) -> str:
    return f"hub:run:{run_id}:lease"


def cancel_key(run_id: str) -> str:
    return f"hub:run:{run_id}:cancel"


def running_key(tenant_id: str) -> str:
    return f"hub:tenant:{tenant_id}:running"


def inflight_key(tenant_id: str) -> str:
    return f"hub:tenant:{tenant_id}:inflight"


def rate_key(tenant_id: str, epoch_minute: int) -> str:
    return f"hub:tenant:{tenant_id}:rate:{epoch_minute}"


@dataclass(frozen=True)
class AdmissionResult:
    admitted: bool
    reason: str
    retry_after_s: int


class RunQueue:
    def __init__(
        self, redis: Redis, *, stream_maxlen: int = 1_000_000, lease_ttl_s: int = 30, fair: bool = False
    ) -> None:
        self.redis = redis
        self._fair = FairDelivery(redis) if fair else None
        self._maxlen = stream_maxlen
        self._lease_ttl = lease_ttl_s
        self._admission = redis.register_script(scripts.ADMISSION)
        self._acquire_slot = redis.register_script(scripts.ACQUIRE_SLOT)
        self._refresh_lease = redis.register_script(scripts.REFRESH_LEASE)
        self._release_lease = redis.register_script(scripts.RELEASE_LEASE)
        self._move_due = redis.register_script(scripts.MOVE_DUE)

    # --- api side -------------------------------------------------------------------------
    async def running_count(self, tenant_id: str) -> int:
        now = now_ms()
        await self.redis.zremrangebyscore(running_key(tenant_id), 0, now)
        return int(await self.redis.zcard(running_key(tenant_id)))

    async def admit(
        self, tenant_id: str, run_id: str, *, max_per_min: int, max_inflight: int
    ) -> AdmissionResult:
        now = now_ms()
        minute = now // 60_000
        admitted, reason = await self._admission(
            keys=[rate_key(tenant_id, minute), inflight_key(tenant_id)],
            args=[max_per_min, max_inflight, run_id, now],
        )
        reason_str = reason.decode() if isinstance(reason, bytes) else str(reason)
        retry_after = max(1, 60 - (now // 1000) % 60) if reason_str == "rate" else 5
        return AdmissionResult(bool(int(admitted)), reason_str, retry_after)

    async def enqueue(self, message: RunMessage) -> str:
        fields: dict[Any, Any] = message.fields()
        msg_id = await self.redis.xadd(RUNS_STREAM, fields, maxlen=self._maxlen, approximate=True)
        return msg_id.decode() if isinstance(msg_id, bytes) else str(msg_id)

    async def admit_batch(
        self, tenant_id: str, run_ids: list[str], *, max_per_min: int, max_inflight: int
    ) -> None:
        """Reserve a whole fan-out; never strand a partially admitted batch."""
        from agent_hub.common.errors import RateLimited

        now = now_ms()
        script = """
local n = #ARGV - 3
if redis.call('ZCARD', KEYS[2]) + n > tonumber(ARGV[2]) then return 0 end
local rate = tonumber(redis.call('GET', KEYS[1]) or '0')
if rate + n > tonumber(ARGV[1]) then return 0 end
redis.call('INCRBY', KEYS[1], n)
redis.call('EXPIRE', KEYS[1], 120)
for i=4,#ARGV do redis.call('ZADD', KEYS[2], ARGV[3], ARGV[i]) end
return 1
"""
        ok = await self.redis.eval(
            script,
            2,
            rate_key(tenant_id, now // 60000),
            inflight_key(tenant_id),
            max_per_min,
            max_inflight,
            now,
            *run_ids,
        )
        if not ok:
            raise RateLimited("Tenant cannot admit the entire child batch.", retry_after_s=5)

    async def enqueue_delayed(self, message: RunMessage, due_ms: int) -> None:
        await self.redis.zadd(DELAYED_KEY, {message.encode(): due_ms})

    async def remove_inflight(self, tenant_id: str, run_id: str) -> None:
        await self.redis.zrem(inflight_key(tenant_id), run_id)

    async def set_cancel_flag(self, run_id: str, reason: str | None) -> None:
        await self.redis.set(cancel_key(run_id), reason or "cancelled", ex=86_400)

    async def cancel_reason(self, run_id: str) -> str | None:
        value = await self.redis.get(cancel_key(run_id))
        if value is None:
            return None
        return value.decode() if isinstance(value, bytes) else str(value)

    # --- worker side ----------------------------------------------------------------------
    async def ensure_group(self) -> None:
        try:
            await self.redis.xgroup_create(RUNS_STREAM, RUNS_GROUP, id="$", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def read(self, consumer: str, count: int, block_ms: int) -> list[RunMessage]:
        if self._fair is not None:
            return await self._fair.read(consumer, count, block_ms)
        # BLOCK 0 waits forever in Redis; a non-positive block_ms means "do not block".
        result: Any = await self.redis.xreadgroup(
            RUNS_GROUP, consumer, {RUNS_STREAM: ">"}, count=count, block=block_ms if block_ms > 0 else None
        )
        messages: list[RunMessage] = []
        for _, entries in result or []:
            for msg_id, fields in entries:
                mid = msg_id.decode() if isinstance(msg_id, bytes) else msg_id
                messages.append(RunMessage.from_fields(fields, msg_id=mid))
        return messages

    async def ack(self, msg_id: str) -> None:
        if msg_id:
            stream, id_ = queue_entry(msg_id)
            if stream == RUNS_STREAM:
                await self.redis.xack(stream, RUNS_GROUP, id_)
            else:
                await self.redis.eval(
                    "if redis.call('XACK',KEYS[1],ARGV[1],ARGV[2])==1 then "
                    "return redis.call('XDEL',KEYS[1],ARGV[2]) end return 0",
                    1,
                    stream,
                    RUNS_GROUP,
                    id_,
                )

    async def autoclaim(self, consumer: str, min_idle_ms: int, count: int = 10) -> list[RunMessage]:
        if self._fair is not None:
            return await self._fair.autoclaim(consumer, min_idle_ms, count)
        result = await self.redis.xautoclaim(
            RUNS_STREAM, RUNS_GROUP, consumer, min_idle_ms, "0-0", count=count
        )
        entries = result[1] if len(result) > 1 else []
        messages = []
        for msg_id, fields in entries:
            if not fields:
                continue
            mid = msg_id.decode() if isinstance(msg_id, bytes) else msg_id
            messages.append(RunMessage.from_fields(fields, msg_id=mid))
        return messages

    async def touch_message(self, consumer: str, msg_id: str) -> None:
        """Resets the pending entry's idle time so recovery does not steal a healthy long run."""
        if msg_id:
            stream, id_ = queue_entry(msg_id)
            await self.redis.xclaim(stream, RUNS_GROUP, consumer, 0, [id_], justid=True)

    async def acquire_slot(self, tenant_id: str, run_id: str, max_concurrent: int) -> bool:
        now = now_ms()
        ok = await self._acquire_slot(
            keys=[running_key(tenant_id)], args=[now, now + self._lease_ttl * 1000, max_concurrent, run_id]
        )
        return bool(int(ok))

    async def refresh_slot(self, tenant_id: str, run_id: str) -> None:
        await self.redis.zadd(running_key(tenant_id), {run_id: now_ms() + self._lease_ttl * 1000}, xx=True)

    async def release_slot(self, tenant_id: str, run_id: str) -> None:
        await self.redis.zrem(running_key(tenant_id), run_id)

    async def acquire_lease(self, run_id: str, worker_id: str) -> bool:
        return bool(await self.redis.set(lease_key(run_id), worker_id, nx=True, ex=self._lease_ttl))

    async def refresh_lease(self, run_id: str, worker_id: str) -> bool:
        return bool(
            int(await self._refresh_lease(keys=[lease_key(run_id)], args=[worker_id, self._lease_ttl]))
        )

    async def release_lease(self, run_id: str, worker_id: str) -> None:
        await self._release_lease(keys=[lease_key(run_id)], args=[worker_id])

    async def lease_exists(self, run_id: str) -> bool:
        return bool(await self.redis.exists(lease_key(run_id)))

    async def move_due(self, limit: int = 200) -> int:
        return int(
            await self._move_due(keys=[DELAYED_KEY, RUNS_STREAM], args=[now_ms(), limit, self._maxlen])
        )

    async def pending_count(self) -> int:
        if self._fair is not None:
            return await self._fair.depth()
        try:
            info = await self.redis.xpending(RUNS_STREAM, RUNS_GROUP)
        except ResponseError:
            return 0
        return int(info.get("pending", 0) if isinstance(info, dict) else 0)

    async def inflight_members_older_than(self, tenant_id: str, cutoff_ms: int) -> list[str]:
        members = await self.redis.zrangebyscore(inflight_key(tenant_id), 0, cutoff_ms)
        return [m.decode() if isinstance(m, bytes) else str(m) for m in members]

    async def inflight_tenants(self) -> list[str]:
        tenants = []
        async for key in self.redis.scan_iter(match="hub:tenant:*:inflight", count=500):
            k = key.decode() if isinstance(key, bytes) else key
            tenants.append(k.split(":")[2])
        return tenants

    async def try_lead(self, worker_id: str, ttl_s: int = 30) -> bool:
        if await self.redis.set(MAINTENANCE_LOCK, worker_id, nx=True, ex=ttl_s):
            return True
        return bool(int(await self._refresh_lease(keys=[MAINTENANCE_LOCK], args=[worker_id, ttl_s])))
