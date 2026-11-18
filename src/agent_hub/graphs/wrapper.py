"""``hub_node``: cancel check, step limit, step events, span, timing (LLD 05 section 3.4)."""

from __future__ import annotations

import functools
import time
from collections.abc import Awaitable, Callable
from typing import Any

from langgraph.runtime import Runtime

from agent_hub.events.envelope import EventType
from agent_hub.graphs.context import RunContext
from agent_hub.graphs.errors import MaxStepsExceeded
from agent_hub.observability.metrics import (
    graph_node_cost_usd_total,
    graph_node_duration_seconds,
    graph_node_tokens_total,
)
from agent_hub.observability.tracing import span

NodeFn = Callable[[dict[str, Any], Runtime[RunContext]], Awaitable[dict[str, Any] | None]]


def hub_node(name: str) -> Callable[[NodeFn], Any]:
    """Returns ``Any`` because ``StateGraph.add_node`` overloads only accept TypedDict-typed nodes."""

    def decorate(fn: NodeFn) -> Any:
        @functools.wraps(fn)
        async def wrapper(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
            ctx = runtime.context
            await ctx.deps.cancel.raise_if_cancelled()
            step = int(state.get("step") or 0)
            limits = ctx.spec.spec.limits
            if step >= limits.max_steps:
                raise MaxStepsExceeded(f"Run exceeded {limits.max_steps} steps.")
            emit = ctx.spec.spec.emit_steps
            if emit:
                await ctx.deps.events.publish(
                    ctx.tenant_id, ctx.run_id, EventType.STEP_STARTED, {"node": name, "step": step + 1}
                )
            started = time.perf_counter()
            with span(
                "hub.graph.node",
                node=name,
                tenant_id=ctx.tenant_id,
                run_id=ctx.run_id,
                request_id=ctx.request_id,
                attempt=ctx.attempt,
            ):
                update = await fn(state, runtime) or {}
            graph_node_duration_seconds.labels(graph=ctx.spec.spec.graph, node=name).observe(
                time.perf_counter() - started
            )
            usage = update.get("usage") or {}
            level = (
                "evaluator"
                if name.startswith("evaluate")
                else "router"
                if ctx.spec.spec.graph == "router"
                else "planner"
                if name in {"select", "replan"} and ctx.spec.spec.graph == "plan_execute"
                else "specialist"
                if ctx.depth
                else "agent"
            )
            for direction in ("input", "output"):
                graph_node_tokens_total.labels(ctx.spec.spec.graph, name, level, direction).inc(
                    usage.get(direction + "_tokens", 0)
                )
            graph_node_cost_usd_total.labels(ctx.spec.spec.graph, name, level).inc(usage.get("cost_usd", 0))
            if emit:
                await ctx.deps.events.publish(
                    ctx.tenant_id, ctx.run_id, EventType.STEP_COMPLETED, {"node": name, "step": step + 1}
                )
            return {**update, "step": step + 1}

        return wrapper

    return decorate
