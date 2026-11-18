"""Executor-local scoped TTL cache (LLD 12 section 4.8)."""

from __future__ import annotations

import copy
import json
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from agent_hub.common.jsonutil import canonical_json, sha256_hex
from agent_hub.store.records import CredentialMeta
from agent_hub.tools.context import CacheResult


@dataclass
class _Entry:
    namespace: str
    value: Any
    written_at: float
    expires_at: float


class CacheStore:
    """Process-wide store shared by all calls; eviction in insertion order."""

    def __init__(
        self, *, max_entries: int, max_entry_bytes: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.max_entries = max_entries
        self.max_entry_bytes = max_entry_bytes
        self.clock = clock
        self._data: OrderedDict[str, _Entry] = OrderedDict()

    def __len__(self) -> int:
        return len(self._data)

    def get(self, key: str, ttl_s: float) -> Any:
        entry = self._data.get(key)
        if entry is None:
            return None
        now = self.clock()
        if entry.expires_at <= now or entry.written_at + ttl_s <= now:
            if entry.expires_at <= now:
                del self._data[key]
            return None
        return copy.deepcopy(entry.value)

    def put(self, key: str, namespace: str, value: Any, ttl_s: float, namespace_max: int | None) -> bool:
        try:
            size = len(json.dumps(value, default=str).encode())
        except (TypeError, ValueError):
            return False
        if size > self.max_entry_bytes:
            return False
        now = self.clock()
        self._data.pop(key, None)
        self._data[key] = _Entry(namespace, copy.deepcopy(value), now, now + ttl_s)
        if namespace_max is not None:
            in_namespace = [k for k, e in self._data.items() if e.namespace == namespace]
            for old in in_namespace[: max(0, len(in_namespace) - namespace_max)]:
                del self._data[old]
        while len(self._data) > self.max_entries:
            self._data.popitem(last=False)
        return True


class CallCache:
    """``ctx.cache`` for one call: the key prefix is fixed by the executor and cannot be overridden."""

    def __init__(
        self,
        store: CacheStore,
        *,
        tool: str,
        version: int,
        tenant_id: str,
        user_id: str,
        settings_version: int,
        credentials: Mapping[str, CredentialMeta],
        bypass: bool,
    ) -> None:
        self._store = store
        self._tool = tool
        self._version = version
        self._tenant = tenant_id
        self._user = user_id
        self._settings_version = settings_version
        self._credentials = credentials
        self._bypass = bypass
        self.statuses: list[str] = []

    def key(
        self,
        namespace: str,
        key_parts: Sequence[Any],
        scope: Literal["user", "tenant"],
        credential_names: Sequence[str],
    ) -> str:
        names = sorted(credential_names) if credential_names else sorted(self._credentials)
        revisions = [[n, self._credentials[n].revision if n in self._credentials else 0] for n in names]
        material = [
            self._tool,
            self._version,
            self._tenant,
            f"user:{self._user}" if scope == "user" else "tenant",
            revisions,
            self._settings_version,
            namespace,
            list(key_parts),
        ]
        return sha256_hex(canonical_json(material))

    async def get_or_set(
        self,
        namespace: str,
        key_parts: Sequence[Any],
        ttl_s: float,
        producer: Callable[[], Awaitable[Any]],
        *,
        max_entries: int | None = None,
        scope: Literal["user", "tenant"] = "user",
        credential_names: Sequence[str] = (),
    ) -> CacheResult:
        if ttl_s <= 0:
            self.statuses.append("off")
            return CacheResult(await producer(), "off")
        key = self.key(namespace, key_parts, scope, credential_names)
        if not self._bypass:
            cached = self._store.get(key, ttl_s)
            if cached is not None:
                self.statuses.append("hit")
                return CacheResult(cached, "hit")
        value = await producer()
        self._store.put(key, namespace, value, ttl_s, max_entries)
        status: Literal["bypass", "miss"] = "bypass" if self._bypass else "miss"
        self.statuses.append(status)
        return CacheResult(value, status)
