"""Runtime context and injected dependencies (LLD 05 section 3.2).

Nothing here is checkpointed. Nodes never import infrastructure modules; they use ``deps``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from agent_hub.common.specs import AgentSpec
from agent_hub.common.time import utcnow
from agent_hub.events.publisher import EventPublisher
from agent_hub.llm.client import ModelCallCtx, ModelClient
from agent_hub.observability.logging import hash_user_id
from agent_hub.observability.tracing import current_trace_id


class CancelToken(Protocol):
    async def raise_if_cancelled(self) -> None: ...
    async def check_throttled(self) -> None: ...


@dataclass(frozen=True)
class GraphDeps:
    models: ModelClient
    events: EventPublisher
    cancel: CancelToken
    clock: Callable[[], datetime] = utcnow
    registry: Any | None = None  # R1: ToolRegistry (LLD 10)
    policy: Any | None = None  # R1: PolicyEngine (LLD 11)
    tools: Any | None = None  # R1: ToolGateway (LLD 12)
    approvals: Any | None = None  # R1: ApprovalService (LLD 14)
    guards: Any | None = None  # R1: GuardPipeline (LLD 15)
    children: Any | None = None


@dataclass(frozen=True)
class RunContext:
    tenant_id: str
    run_id: str
    request_id: str  # origin request id (runs.request_id), not the current request
    session_id: str | None
    user_id: str
    roles: frozenset[str]  # snapshot taken at run creation
    client_app: str | None
    agent_id: str
    agent_version: int
    attempt: int
    spec: AgentSpec
    deps: GraphDeps
    depth: int = 0
    recalled_memory: str = ""
    tenant_name: str = ""
    session_metadata: dict[str, str] = field(default_factory=dict)
    scopes: frozenset[str] = frozenset()
    resolved_tools: tuple[dict[str, Any], ...] = ()
    tokenizer: str = "cl100k_base"
    budget_tokens: int = 64000
    max_fanout: int = 4

    def model_ctx(self) -> ModelCallCtx:
        return ModelCallCtx(
            tenant_id=self.tenant_id,
            agent_id=self.agent_id,
            run_id=self.run_id,
            request_id=self.request_id or None,
            user_id_hash=hash_user_id(self.user_id),
            trace_id=current_trace_id(),
            spec=self.spec,
        )
