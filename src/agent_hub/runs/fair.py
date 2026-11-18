"""Round-robin tenant delivery behind the durable hub:runs ingress stream."""

from __future__ import annotations

from typing import Any

from agent_hub.runs.models import RunMessage

GLOBAL = "hub:runs"
GROUP = "workers"
REGISTRY = "hub:runs:tenant-streams"
RING = "hub:runs:tenant-ring"
COUNTER = "hub:runs:round"

DISPATCH = """
if redis.call('SET',KEYS[3],'1','NX','EX',604800) then
 redis.pcall('XGROUP','CREATE',KEYS[2],ARGV[1],'0','MKSTREAM')
 local fields={}
 for i=3,#ARGV do fields[#fields+1]=ARGV[i] end
 redis.call('XADD',KEYS[2],'*',unpack(fields))
 redis.call('SADD',KEYS[4],KEYS[2])
 redis.call('ZADD',KEYS[5],'NX',redis.call('INCR',KEYS[6]),KEYS[2])
end
redis.call('XACK',KEYS[1],ARGV[1],ARGV[2])
return 1
"""
PICK = """
local first=redis.call('ZRANGE',KEYS[1],0,0)
if #first==0 then return false end
redis.call('ZADD',KEYS[1],redis.call('INCR',KEYS[2]),first[1])
return first[1]
"""


def queue_entry(value: str) -> tuple[str, str]:
    stream, sep, id_ = value.partition("|")
    return (stream, id_) if sep else (GLOBAL, value)


class FairDelivery:
    def __init__(self, redis: Any) -> None:
        self.redis = redis
        self._reclaim_cursor = 0

    async def route(self, consumer: str, block_ms: int = 0) -> None:
        rows = await self.redis.xreadgroup(
            GROUP, consumer, {GLOBAL: ">"}, count=200, block=block_ms if block_ms > 0 else None
        )
        for _, entries in rows or []:
            for message_id, raw in entries:
                fields = {
                    (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
                    for k, v in raw.items()
                }
                tenant = fields["tenant_id"]
                target = "hub:runs:tenant:" + tenant
                id_ = message_id.decode() if isinstance(message_id, bytes) else message_id
                args = [part for pair in fields.items() for part in pair]
                await self.redis.eval(
                    DISPATCH,
                    6,
                    GLOBAL,
                    target,
                    "hub:runs:routed:" + id_,
                    REGISTRY,
                    RING,
                    COUNTER,
                    GROUP,
                    id_,
                    *args,
                )

    async def available(self, consumer: str, count: int) -> list[RunMessage]:
        streams = int(await self.redis.zcard(RING))
        out: list[RunMessage] = []
        empty = 0
        for _ in range(count * max(streams, 1)):
            selected = await self.redis.eval(PICK, 2, RING, COUNTER)
            if not selected:
                break
            stream = selected.decode() if isinstance(selected, bytes) else selected
            rows = await self.redis.xreadgroup(GROUP, consumer, {stream: ">"}, count=1)
            if not rows:
                empty += 1
                if empty >= streams:
                    break
                continue
            empty = 0
            for message_id, fields in rows[0][1]:
                id_ = message_id.decode() if isinstance(message_id, bytes) else message_id
                out.append(RunMessage.from_fields(fields, msg_id=stream + "|" + id_))
            if len(out) >= count:
                break
        return out

    async def read(self, consumer: str, count: int, block_ms: int) -> list[RunMessage]:
        await self.route(consumer)
        messages = await self.available(consumer, count)
        if messages or block_ms <= 0:
            return messages
        await self.route(consumer, min(block_ms, 1000))
        return await self.available(consumer, count)

    async def streams(self) -> list[str]:
        values = await self.redis.smembers(REGISTRY)
        return [GLOBAL, *[v.decode() if isinstance(v, bytes) else str(v) for v in values]]

    async def autoclaim(self, consumer: str, min_idle_ms: int, count: int) -> list[RunMessage]:
        out: list[RunMessage] = []
        streams = await self.streams()
        offset = self._reclaim_cursor % len(streams)
        streams = streams[offset:] + streams[:offset]
        self._reclaim_cursor += 1
        for stream in streams:
            rows = await self.redis.xautoclaim(
                stream, GROUP, consumer, min_idle_ms, "0-0", count=count - len(out)
            )
            for message_id, fields in rows[1]:
                if fields:
                    id_ = message_id.decode() if isinstance(message_id, bytes) else message_id
                    out.append(
                        RunMessage.from_fields(fields, msg_id=id_ if stream == GLOBAL else stream + "|" + id_)
                    )
            if len(out) >= count:
                break
        return out

    async def depth(self) -> int:
        total = 0
        for stream in await self.streams():
            for group in await self.redis.xinfo_groups(stream):
                name = group.get("name") or group.get(b"name")
                if name in (GROUP, GROUP.encode()):
                    total += int(group.get("pending", group.get(b"pending", 0)) or 0)
                    total += int(group.get("lag", group.get(b"lag", 0)) or 0)
        return total
