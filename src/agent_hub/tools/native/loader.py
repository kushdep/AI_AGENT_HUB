"""Native tool discovery and sync to ``tool_specs`` as platform tools (LLD 10 section 3.3)."""

from __future__ import annotations

import importlib
import importlib.metadata
from dataclasses import dataclass
from typing import Protocol

from agent_hub.common.tool_specs import ToolSpec
from agent_hub.observability.logging import get_logger
from agent_hub.tools.native.decorator import NativeTool, registered
from agent_hub.tools.spec import validate_spec

ENTRY_POINT_GROUP = "agent_hub.tools"
BUILTIN_PACKAGE = "agent_hub.tools.native.builtin"
# Tools that belong to one workflow live with it; importing the package registers them.
WORKFLOW_TOOLS_PACKAGE = "agent_hub.workflows.library"

log = get_logger(__name__)


class SpecSink(Protocol):
    async def upsert_version(self, spec: ToolSpec) -> tuple[ToolSpec, bool]: ...


@dataclass(frozen=True)
class SyncedTool:
    name: str
    version: int
    changed: bool


def load_native_tools(*, entry_points: bool = True) -> dict[str, NativeTool]:
    """Import built-ins, workflow tools and every ``agent_hub.tools`` entry point, then validate all specs."""
    importlib.import_module(BUILTIN_PACKAGE)
    importlib.import_module(WORKFLOW_TOOLS_PACKAGE)
    if entry_points:
        for entry in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP):
            if entry.value.split(":")[0] == BUILTIN_PACKAGE:
                continue
            entry.load()
    tools = registered()
    for tool in tools.values():
        validate_spec(tool.spec, "native")
    return tools


async def sync_native_tools(store: SpecSink, tools: dict[str, NativeTool] | None = None) -> list[SyncedTool]:
    """Upsert each native tool as a platform spec; the schema hash decides whether a version is added."""
    synced = []
    for name, tool in sorted((tools if tools is not None else load_native_tools()).items()):
        spec, changed = await store.upsert_version(tool.spec.model_copy(update={"tenant_id": None}))
        synced.append(SyncedTool(name=name, version=spec.version, changed=changed))
        if changed:
            log.info("native_tool_synced", tool=name, version=spec.version)
    return synced
