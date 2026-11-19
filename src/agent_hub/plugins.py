"""Installed, operator-controlled entry points; tenant data never selects Python imports."""

from __future__ import annotations

import re
from functools import lru_cache
from importlib.metadata import entry_points
from typing import Any

GROUPS = {
    "knowledge": "agent_hub.knowledge_connectors",
    "memory": "agent_hub.memory_backends",
    "guards": "agent_hub.guards",
    "tools": "agent_hub.tool_sources",
}


@lru_cache(maxsize=4)
def discover(kind: str) -> dict[str, Any]:
    if kind not in GROUPS:
        raise ValueError("Unknown plugin category")
    result = {}
    for entry in entry_points(group=GROUPS[kind]):
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", entry.name) or entry.name in result:
            raise ValueError("Invalid or duplicate plugin name")
        result[entry.name] = entry.load()
    return result


def memory_service(settings: Any, store: Any) -> Any:
    from agent_hub.memory.service import MemoryService

    if settings.memory_backend in ("builtin", "postgres"):  # "postgres": pre-MongoDB name
        return MemoryService(store)
    factory = discover("memory").get(settings.memory_backend)
    if factory is None:
        raise ValueError("Configured memory backend is not installed")
    service = factory(store=store, settings=settings)
    if not all(
        callable(getattr(service, name, None))
        for name in ("remember", "recall", "forget", "extract", "purge")
    ):
        raise ValueError("Memory backend does not implement the memory service contract")
    return service


class PluginToolAdapter:
    def __init__(self) -> None:
        from agent_hub.protocols.outbound import A2AToolSource

        self.plugins = {name: factory() for name, factory in discover("tools").items()}
        if "a2a" in self.plugins:
            raise ValueError("Tool plugins cannot replace the built-in A2A source")
        self.plugins["a2a"] = A2AToolSource()

    async def run(self, spec: Any, args: dict[str, Any], ctx: Any) -> Any:
        from agent_hub.tools.errors import unavailable

        plugin = self.plugins.get(spec.source_config.get("plugin"))
        if plugin is None:
            raise unavailable("Tool source plugin is not installed")
        return await plugin.run(spec, args, ctx)
