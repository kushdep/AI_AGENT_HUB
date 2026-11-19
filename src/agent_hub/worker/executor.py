"""RunExecutor: load the run's agent, build context, invoke the graph, map the result (LLD 05)."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Protocol

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command
from pymongo.errors import ConnectionFailure
from redis.exceptions import RedisError
from sqlalchemy.exc import DBAPIError, OperationalError

from agent_hub.common.errors import HubError, RunCancelled
from agent_hub.common.run_types import empty_usage
from agent_hub.common.specs import AgentSpec, TenantSettings
from agent_hub.events.publisher import EventPublisher
from agent_hub.graphs.context import GraphDeps, RunContext
from agent_hub.graphs.registry import GraphRegistry
from agent_hub.llm.budget import BudgetedModels
from agent_hub.llm.client import ModelClient
from agent_hub.observability.langfuse import LangfuseCallbacks
from agent_hub.observability.logging import bound_context, get_logger, hash_user_id
from agent_hub.observability.tracing import start_consumer_span
from agent_hub.runs.cancel import RedisCancelToken
from agent_hub.runs.manager import RunManager
from agent_hub.runs.models import RunError, RunMessage
from agent_hub.runs.queue import RunQueue
from agent_hub.store.records import RunRecord, SessionRecord, TenantRecord

log = get_logger(__name__)

try:
    from psycopg import OperationalError as PsycopgOperationalError
except ImportError:  # pragma: no cover
    PsycopgOperationalError = OSError  # type: ignore[assignment, misc]

DEPENDENCY_ERRORS: tuple[type[BaseException], ...] = (
    RedisError,
    OperationalError,
    DBAPIError,
    PsycopgOperationalError,
    ConnectionFailure,  # MongoDB: AutoReconnect, NetworkTimeout, ServerSelectionTimeoutError
    ConnectionError,
)


class SpecSource(Protocol):
    async def get_version_spec(
        self, tenant_id: str, agent_id: str, version: int
    ) -> dict[str, Any] | None: ...

    async def get_resolved_tools(
        self, tenant_id: str, agent_id: str, version: int
    ) -> list[dict[str, Any]] | None: ...


class TenantSource(Protocol):
    async def get(self, tenant_id: str) -> TenantRecord | None: ...


class SessionSource(Protocol):
    async def get(self, tenant_id: str, session_id: str) -> SessionRecord | None: ...


class SettingsSource(Protocol):
    async def get(self, tenant_id: str) -> TenantSettings: ...


def thread_id(run: RunRecord) -> str:
    """Built from the row loaded in a tenant session, never from message input (LLD 01 section 5.2)."""
    return f"{run.tenant_id}:{run.session_id or run.id}"


class RunExecutor:
    def __init__(
        self,
        *,
        manager: RunManager,
        queue: RunQueue,
        registry: GraphRegistry,
        models: ModelClient,
        events: EventPublisher,
        specs: SpecSource,
        tenants: TenantSource,
        sessions: SessionSource,
        settings: SettingsSource,
        worker_id: str,
        langfuse: LangfuseCallbacks | None = None,
        tool_registry: Any | None = None,
        policy: Any | None = None,
        tools: Any | None = None,
        approvals: Any | None = None,
        memory: Any | None = None,
    ) -> None:
        self._manager = manager
        self._queue = queue
        self._registry = registry
        self._models = models
        self._events = events
        self._specs = specs
        self._tenants = tenants
        self._sessions = sessions
        self._settings = settings
        self._worker_id = worker_id
        self._langfuse = langfuse
        self._tool_registry = tool_registry
        self._policy = policy
        self._tools = tools
        self._approvals = approvals
        self._memory = memory

    async def execute(self, run: RunRecord, msg: RunMessage) -> None:
        request_id = run.request_id or ""
        with (
            bound_context(
                tenant_id=run.tenant_id, run_id=run.id, request_id=request_id or None, agent_id=run.agent_id
            ),
            start_consumer_span(
                "hub.run.execute",
                msg.fields(),
                tenant_id=run.tenant_id,
                run_id=run.id,
                agent_id=run.agent_id,
                agent_version=run.agent_version,
                request_id=request_id or None,
                attempt=run.attempt,
            ),
        ):
            await self._execute(run, request_id)

    async def _execute(self, run: RunRecord, request_id: str) -> None:
        timeout = None
        try:
            spec_data = await self._specs.get_version_spec(run.tenant_id, run.agent_id, run.agent_version)
            if spec_data is None:
                raise HubError("Agent version is not visible to this tenant.", code="AGENT_NOT_FOUND")
            spec = AgentSpec.parse(spec_data)
            tenant_settings = await self._settings.get(run.tenant_id)
            tenant = await self._tenants.get(run.tenant_id)
            session = await self._sessions.get(run.tenant_id, run.session_id) if run.session_id else None
            resolved_tools: tuple[dict[str, Any], ...] = ()
            if hasattr(self._specs, "get_resolved_tools"):
                raw = await self._specs.get_resolved_tools(run.tenant_id, run.agent_id, run.agent_version)
                if raw:
                    resolved_tools = tuple(raw)
            guards = None
            if self._tool_registry is not None:
                from agent_hub.guardrails.pipeline import GuardPipeline

                guards = GuardPipeline(spec.spec.guardrails, tenant_settings.guardrails_baseline)

            async def allowance() -> tuple[int, float]:
                return await self._manager.model_allowance(run)

            async def record(usage: dict[str, Any]) -> None:
                await self._manager.record_usage(run, usage)

            bounded_models = BudgetedModels(self._models, usage=run.usage, allowance=allowance, record=record)
            recalled = ""
            if self._memory is not None and spec.spec.memory is not None:
                policy = spec.spec.memory
                rows = await self._memory.recall(
                    run.tenant_id,
                    run.user_id,
                    run.agent_id,
                    str(run.input.get("message", "")),
                    scope=policy.scope,
                    max_items=policy.max_items,
                    budget_tokens=policy.context_tokens,
                )
                recalled = json.dumps(rows, ensure_ascii=False)
            ctx = RunContext(
                tenant_id=run.tenant_id,
                run_id=run.id,
                request_id=request_id,
                session_id=run.session_id,
                user_id=run.user_id,
                roles=frozenset(run.principal.get("roles", [])),
                scopes=frozenset(run.principal.get("scopes", [])),
                client_app=run.principal.get("client_app"),
                agent_id=run.agent_id,
                agent_version=run.agent_version,
                attempt=run.attempt,
                spec=spec,
                deps=GraphDeps(
                    models=bounded_models,
                    events=self._events,
                    cancel=RedisCancelToken(self._queue, run.id),
                    registry=self._tool_registry,
                    policy=self._policy,
                    tools=self._tools,
                    approvals=self._approvals,
                    guards=guards,
                    children=self._manager,
                ),
                recalled_memory=recalled,
                depth=run.depth,
                tenant_name=tenant.name if tenant else "",
                session_metadata={k: str(v) for k, v in (session.metadata if session else {}).items()},
                resolved_tools=resolved_tools,
                tokenizer=self._models.tokenizer(spec.spec.model.alias)
                if hasattr(self._models, "tokenizer")
                else "cl100k_base",
                budget_tokens=run.budget_tokens,
                max_fanout=int(run.tree_bounds.get("max_fanout", 4)),
            )
            graph = self._registry.compiled(run.agent_id, run.agent_version, spec)
            template = self._registry.template(spec.spec.graph)
            config: RunnableConfig = {
                "configurable": {"thread_id": thread_id(run)},
                "recursion_limit": spec.spec.limits.max_steps * 2 + 5,
                "run_name": f"{spec.metadata.name}@{run.agent_version}",
                "tags": [f"tenant:{run.tenant_id}", f"run:{run.id}"],
            }
            if self._langfuse is not None:
                attachment = self._langfuse.for_run(
                    trace_content=tenant_settings.trace_content,
                    session_id=run.session_id or run.id,
                    user_id_hash=hash_user_id(run.user_id),
                    tags=[f"tenant:{run.tenant_id}", f"agent:{run.agent_id}@{run.agent_version}"],
                )
                if attachment.callbacks:
                    config["callbacks"] = attachment.callbacks
                    config["metadata"] = attachment.metadata
            durability = spec.spec.runtime.durability
            snapshot = await graph.aget_state(config)
            values: dict[str, Any] = dict(snapshot.values or {})
            same_run = values.get("run_id") == run.id
            async with asyncio.timeout(
                min(tenant_settings.max_run_duration_s, spec.spec.limits.timeout_s)
            ) as timeout:
                if same_run and not snapshot.next:
                    state = values  # crashed after the graph finished: complete without re-invoking
                elif same_run:
                    interrupts = [i for task in snapshot.tasks for i in task.interrupts]
                    resume: Any = None
                    if interrupts:
                        payload = interrupts[0].value
                        if payload.get("kind") == "children":
                            resume = Command(resume={"children_done": True})
                        elif self._approvals is not None:
                            decisions = await self._approvals.resume_payload(
                                run.tenant_id, payload.get("approvals", [])
                            )
                            if any(d["decision"] == "pending" for d in decisions.values()):
                                await self._manager.wait_approval(
                                    run,
                                    self._worker_id,
                                    payload.get("approvals", []),
                                    dict(values.get("usage") or empty_usage()),
                                )
                                return
                            resume = Command(resume=decisions)
                    state = await graph.ainvoke(resume, config, context=ctx, durability=durability)
                else:
                    initial = template.initial_state(run.id, run.input, spec)
                    state = await graph.ainvoke(initial, config, context=ctx, durability=durability)
            if state.get("__interrupt__"):
                payload = state["__interrupt__"][0].value
                usage = dict(state.get("usage") or empty_usage())
                if payload.get("kind") == "children":
                    await self._manager.wait_children(run, self._worker_id, payload["ids"], usage)
                else:
                    await self._manager.wait_approval(
                        run, self._worker_id, payload.get("approvals", []), usage
                    )
                    if self._approvals is not None:
                        decisions = await self._approvals.resume_payload(
                            run.tenant_id, payload.get("approvals", [])
                        )
                        if decisions and all(d["decision"] != "pending" for d in decisions.values()):
                            await self._manager.resume_approval(run)
                return
            if self._memory is not None and spec.spec.memory is not None:
                try:
                    await self._memory.extract(ctx, run.input, dict(template.extract_output(state)))
                except Exception:
                    log.warning("memory_extraction_failed", run_id=run.id, exc_info=True)
            await self._manager.complete(
                run,
                self._worker_id,
                dict(template.extract_output(state)),
                dict(state.get("usage") or empty_usage()),
            )
        except RunCancelled as exc:
            await self._manager.mark_cancelled(run, self._worker_id, exc.reason)
        except TimeoutError as exc:
            if timeout is not None and timeout.expired():
                await self._fail(
                    run, RunError("RUN_TIMEOUT", "Run exceeded its time limit.", retryable=False)
                )
            else:
                await self._fail(run, self._unexpected(exc))
        except HubError as exc:
            await self._fail(run, RunError(exc.code, exc.message, exc.retryable))
        except DEPENDENCY_ERRORS as exc:
            log.warning("run_dependency_error", error=type(exc).__name__)
            await self._fail(run, RunError("DEPENDENCY_UNAVAILABLE", "A dependency was unavailable.", True))
        except Exception as exc:
            await self._fail(run, self._unexpected(exc))

    @staticmethod
    def _unexpected(exc: BaseException) -> RunError:
        log.error("run_internal_error", exc_info=exc)
        return RunError("INTERNAL_ERROR", "The run failed unexpectedly.", retryable=False)

    async def _fail(self, run: RunRecord, error: RunError) -> None:
        status = await self._manager.fail(run, self._worker_id, error)
        log.info("run_failed", code=error.code, retryable=error.retryable, new_status=status)
