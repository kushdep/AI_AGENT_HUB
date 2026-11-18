"""Redis layout for tool calls (LLD 90 section 8, LLD 12 section 5)."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from agent_hub.common.crypto import Encrypted, KeyRing

TOOLS_STREAM = "hub:tools"
TOOLS_GROUP = "tool-executors"
DELAYED_KEY = "hub:tools:delayed"
CANCEL_CHANNEL = "hub:toolcancel"
SWEEPER_LOCK = "hub:lock:artifact-sweeper"
REPLY_TTL_S = 600
CANCEL_TTL_S = 3600

ACQUIRE_SEM = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1])
if redis.call('ZSCORE', KEYS[1], ARGV[4]) then
  redis.call('ZADD', KEYS[1], ARGV[2], ARGV[4]); return 1
end
if redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[3]) then
  redis.call('ZADD', KEYS[1], ARGV[2], ARGV[4]); return 1
end
return 0
"""

RELEASE_LEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""

REFRESH_LOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

MOVE_DUE = """
local due = redis.call('ZRANGEBYSCORE', KEYS[1], 0, ARGV[1], 'LIMIT', 0, tonumber(ARGV[2]))
for _, member in ipairs(due) do
  local msg = cjson.decode(member)
  local fields = {}
  for k, v in pairs(msg) do
    table.insert(fields, k); table.insert(fields, tostring(v))
  end
  redis.call('XADD', KEYS[2], 'MAXLEN', '~', ARGV[3], '*', unpack(fields))
  redis.call('ZREM', KEYS[1], member)
end
return #due
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def reply_key(tool_call_id: str) -> str:
    return f"hub:toolres:{tool_call_id}"


def lease_key(tool_call_id: str) -> str:
    return f"hub:toolcall:{tool_call_id}:lease"


def cancel_key(tool_call_id: str) -> str:
    return f"hub:toolcall:{tool_call_id}:cancel"


def args_key(tool_call_id: str) -> str:
    return f"hub:toolargs:{tool_call_id}"


def tool_sem_key(tenant_id: str, tool: str) -> str:
    return f"hub:sem:tool:{tenant_id}:{tool}"


def tenant_sem_key(tenant_id: str) -> str:
    return f"hub:sem:tooltenant:{tenant_id}"


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


@dataclass(frozen=True)
class ToolMessage:
    tool_call_id: str
    tenant_id: str
    grant_token: str = ""
    deadline_ms: int = 0
    request_id: str = ""
    traceparent: str = ""
    kind: str = "call"
    payload: str = ""
    msg_id: str = field(default="", compare=False)

    @property
    def reply_key(self) -> str:
        return reply_key(self.tool_call_id)

    def fields(self) -> dict[str, str]:
        out = {k: str(v) for k, v in asdict(self).items() if k != "msg_id"}
        out["reply_key"] = self.reply_key
        return out

    @classmethod
    def from_fields(cls, raw: dict[Any, Any], msg_id: str = "") -> ToolMessage:
        data = {_text(k): _text(v) for k, v in raw.items()}
        return cls(
            tool_call_id=data.get("tool_call_id", ""),
            tenant_id=data.get("tenant_id", ""),
            grant_token=data.get("grant_token", ""),
            deadline_ms=int(data.get("deadline_ms") or 0),
            request_id=data.get("request_id", ""),
            traceparent=data.get("traceparent", ""),
            kind=data.get("kind", "call"),
            payload=data.get("payload", ""),
            msg_id=msg_id,
        )


class ToolQueue:
    def __init__(
        self, redis: Redis, *, stream_maxlen: int = 1_000_000, keyring: KeyRing | None = None
    ) -> None:
        self.redis = redis
        self._maxlen = stream_maxlen
        self._keyring = keyring
        self._acquire = redis.register_script(ACQUIRE_SEM)
        self._release = redis.register_script(RELEASE_LEASE)
        self._refresh = redis.register_script(REFRESH_LOCK)
        self._move_due = redis.register_script(MOVE_DUE)

    # --- caller side ----------------------------------------------------------------------
    async def enqueue(self, message: ToolMessage) -> str:
        msg_id = await self.redis.xadd(
            TOOLS_STREAM,
            message.fields(),  # type: ignore[arg-type]
            maxlen=self._maxlen,
            approximate=True,
        )
        return _text(msg_id)

    async def wait_reply(self, tool_call_id: str, timeout_s: float) -> dict[str, Any] | None:
        """Wait for the reply without consuming it, so concurrent waiters on a replay all wake up."""
        if timeout_s <= 0:
            raw = await self.redis.lindex(reply_key(tool_call_id), 0)
        else:
            popped = await self.redis.blpop([reply_key(tool_call_id)], timeout=max(timeout_s, 0.01))
            raw = popped[1] if popped else None
            if raw is not None:
                await self.publish_reply(tool_call_id, json.loads(_text(raw)))
        return json.loads(_text(raw)) if raw is not None else None

    async def publish_reply(self, tool_call_id: str, body: dict[str, Any]) -> None:
        key = reply_key(tool_call_id)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.delete(key)
            pipe.lpush(key, json.dumps(body))
            pipe.expire(key, REPLY_TTL_S)
            await pipe.execute()

    async def request_cancel(self, tool_call_id: str, reason: str) -> None:
        await self.redis.set(cancel_key(tool_call_id), reason, ex=CANCEL_TTL_S)
        await self.redis.publish(CANCEL_CHANNEL, json.dumps({"tool_call_id": tool_call_id, "reason": reason}))

    async def cancel_reason(self, tool_call_id: str) -> str | None:
        value = await self.redis.get(cancel_key(tool_call_id))
        return _text(value) if value is not None else None

    async def stash_args(self, tool_call_id: str, args: dict[str, Any], ttl_s: int) -> None:
        """Unredacted args for the executor (``hub:toolargs:{id}``, encrypted, LLD 90 section 8)."""
        if self._keyring is None:
            raise RuntimeError("ToolQueue needs a key ring to stash args")
        sealed = self._keyring.encrypt(json.dumps(args).encode(), aad=tool_call_id.encode())
        value = json.dumps({"k": sealed.kek_id, "b": sealed.blob.hex()})
        await self.redis.set(args_key(tool_call_id), value, ex=max(60, ttl_s))

    async def load_args(self, tool_call_id: str) -> dict[str, Any] | None:
        if self._keyring is None:
            raise RuntimeError("ToolQueue needs a key ring to load args")
        raw = await self.redis.get(args_key(tool_call_id))
        if raw is None:
            return None
        body = json.loads(_text(raw))
        plain = self._keyring.decrypt(
            Encrypted(body["k"], bytes.fromhex(body["b"])), aad=tool_call_id.encode()
        )
        loaded: dict[str, Any] = json.loads(plain)
        return loaded

    # --- executor side --------------------------------------------------------------------
    async def ensure_group(self) -> None:
        try:
            await self.redis.xgroup_create(TOOLS_STREAM, TOOLS_GROUP, id="$", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def read(self, consumer: str, count: int, block_ms: int) -> list[ToolMessage]:
        result: Any = await self.redis.xreadgroup(
            TOOLS_GROUP, consumer, {TOOLS_STREAM: ">"}, count=count, block=block_ms if block_ms > 0 else None
        )
        return [
            ToolMessage.from_fields(fields, msg_id=_text(msg_id))
            for _, entries in result or []
            for msg_id, fields in entries
        ]

    async def autoclaim(self, consumer: str, min_idle_ms: int, count: int = 10) -> list[ToolMessage]:
        result = await self.redis.xautoclaim(
            TOOLS_STREAM, TOOLS_GROUP, consumer, min_idle_ms, "0-0", count=count
        )
        entries = result[1] if len(result) > 1 else []
        return [ToolMessage.from_fields(f, msg_id=_text(m)) for m, f in entries if f]

    async def ack(self, msg_id: str) -> None:
        if msg_id:
            await self.redis.xack(TOOLS_STREAM, TOOLS_GROUP, msg_id)

    async def defer(self, message: ToolMessage, due_ms: int) -> None:
        member = json.dumps({k: v for k, v in message.fields().items() if k != "reply_key"}, sort_keys=True)
        await self.redis.zadd(DELAYED_KEY, {member: due_ms})

    async def move_due(self, limit: int = 200) -> int:
        return int(
            await self._move_due(keys=[DELAYED_KEY, TOOLS_STREAM], args=[now_ms(), limit, self._maxlen])
        )

    async def acquire_lease(self, tool_call_id: str, owner: str, ttl_s: int) -> bool:
        return bool(await self.redis.set(lease_key(tool_call_id), owner, nx=True, ex=max(1, ttl_s)))

    async def release_lease(self, tool_call_id: str, owner: str) -> None:
        await self._release(keys=[lease_key(tool_call_id)], args=[owner])

    async def lease_exists(self, tool_call_id: str) -> bool:
        return bool(await self.redis.exists(lease_key(tool_call_id)))

    async def acquire_sem(self, key: str, member: str, limit: int, ttl_ms: int) -> bool:
        now = now_ms()
        return bool(int(await self._acquire(keys=[key], args=[now, now + ttl_ms, limit, member])))

    async def release_sem(self, key: str, member: str) -> None:
        await self.redis.zrem(key, member)

    async def try_lock(self, key: str, owner: str, ttl_s: int) -> bool:
        if await self.redis.set(key, owner, nx=True, ex=ttl_s):
            return True
        return bool(int(await self._refresh(keys=[key], args=[owner, ttl_s])))
