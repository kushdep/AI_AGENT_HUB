"""Graph templates and the compiled-graph cache (LLD 05 section 3.1).

Templates register through the ``agent_hub.graphs`` entry-point group, so new graph types are
plugins. Agent versions are immutable, so compiled graphs are cached by ``(agent_id, version)``.
"""

from __future__ import annotations

from collections import OrderedDict
from importlib.metadata import entry_points
from typing import Any, ClassVar, Protocol

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import StateGraph
from langgraph.graph.state import CompiledStateGraph

from agent_hub.common.run_types import RunOutput
from agent_hub.common.specs import AgentSpec
from agent_hub.observability.metrics import graph_compile_total

ENTRY_POINT_GROUP = "agent_hub.graphs"


class GraphTemplate(Protocol):
    graph_type: ClassVar[str]

    def build(self, spec: AgentSpec) -> StateGraph[Any, Any, Any, Any]: ...
    def initial_state(self, run_id: str, run_input: dict[str, Any], spec: AgentSpec) -> dict[str, Any]: ...
    def extract_output(self, state: dict[str, Any]) -> RunOutput: ...


class UnknownGraphType(Exception):
    pass


class GraphRegistry:
    def __init__(self, checkpointer: BaseCheckpointSaver[Any] | None, *, cache_size: int = 512) -> None:
        self._checkpointer = checkpointer
        self._templates: dict[str, GraphTemplate] = {}
        self._cache: OrderedDict[tuple[str, int], CompiledStateGraph[Any, Any, Any, Any]] = OrderedDict()
        self._cache_size = cache_size

    def register(self, template: GraphTemplate) -> None:
        self._templates[template.graph_type] = template

    def load_plugins(self) -> None:
        for ep in entry_points(group=ENTRY_POINT_GROUP):
            template_cls = ep.load()
            self.register(template_cls())

    def template(self, graph_type: str) -> GraphTemplate:
        try:
            return self._templates[graph_type]
        except KeyError:
            raise UnknownGraphType(graph_type) from None

    @property
    def graph_types(self) -> list[str]:
        return sorted(self._templates)

    def compiled(
        self, agent_id: str, version: int, spec: AgentSpec
    ) -> CompiledStateGraph[Any, Any, Any, Any]:
        key = (agent_id, version)
        graph = self._cache.get(key)
        if graph is not None:
            self._cache.move_to_end(key)
            return graph
        graph = self.template(spec.spec.graph).build(spec).compile(checkpointer=self._checkpointer)
        graph_compile_total.inc()
        self._cache[key] = graph
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return graph
