"""Checkpointed router, workflow, orchestrator and bounded plan/execute graphs."""

from __future__ import annotations

import json
from typing import Any, ClassVar, Literal

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.errors import HubError
from agent_hub.common.run_types import USAGE_RESET, RunOutput, add_usage, empty_usage
from agent_hub.common.specs import AgentSpec, EvaluatorSpec, TaskSpec, validate_task_dag
from agent_hub.context.engine import count_tokens, task_brief
from agent_hub.events.envelope import EventType
from agent_hub.graphs.context import RunContext
from agent_hub.graphs.nodes.compact import prepare_context
from agent_hub.graphs.nodes.model_call import render_system_prompt
from agent_hub.graphs.state import RunState
from agent_hub.graphs.wrapper import hub_node
from agent_hub.guardrails.models import GuardContext, GuardStage


class MultiState(RunState, total=False):
    request: str
    tasks: list[dict[str, Any]]
    results: dict[str, Any]
    pending: list[dict[str, Any]]
    wave: int
    replans: int
    route: dict[str, Any]
    evaluation: dict[str, Any]
    evaluator_tokens: int
    evaluations: int
    action: str
    answer: str


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    steps: list[TaskSpec] = Field(min_length=1, max_length=32)


class Judgment(BaseModel):
    accepted: bool
    reason: str = Field(max_length=2000)


class Classification(BaseModel):
    domain: str
    mode: Literal["react", "plan_execute"]
    confidence: float = Field(ge=0, le=1)


async def guarded(ctx: RunContext, text: str, stage: GuardStage) -> str:
    if ctx.deps.guards is None:
        return text
    result = await ctx.deps.guards.run(
        stage,
        text,
        GuardContext(
            tenant_id=ctx.tenant_id,
            stage=stage,
            user_id=ctx.user_id,
            agent_id=ctx.agent_id,
            run_id=ctx.run_id,
        ),
    )
    if result.blocked:
        raise HubError(
            result.user_message or "Content was blocked by a guardrail.",
            code="INPUT_BLOCKED" if stage == GuardStage.input else "OUTPUT_BLOCKED",
        )
    return result.text if result.text is not None else text


async def control(
    ctx: RunContext,
    state: dict[str, Any],
    instruction: str,
    payload: Any,
    schema: type[BaseModel] | None = None,
    *,
    max_tokens: int = 1024,
) -> tuple[Any, dict[str, Any]]:
    await ctx.deps.cancel.raise_if_cancelled()
    messages: list[AnyMessage] = [
        SystemMessage(instruction),
        HumanMessage(json.dumps(payload, ensure_ascii=False)),
    ]
    remaining = ctx.budget_tokens - sum(
        int(state.get("usage", {}).get(k, 0)) for k in ("input_tokens", "output_tokens")
    )
    input_tokens = sum(count_tokens(m) for m in messages)
    cap = min(max_tokens, remaining - input_tokens, ctx.spec.spec.limits.context_tokens - input_tokens)
    if cap < 32:
        raise HubError("Control node exhausted its token budget.", code="RUN_BUDGET_EXCEEDED")
    if schema:
        result, usage = await ctx.deps.models.structured(
            ctx.model_ctx(), "fast", messages, schema, max_tokens=cap, temperature=0
        )
        return result, dict(usage)
    reply = await ctx.deps.models.stream(ctx.model_ctx(), "fast", messages, max_tokens=cap, temperature=0)
    return reply.message.content, dict(reply.usage)


@hub_node("select")
async def select(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    body = ctx.spec.spec
    assert ctx.deps.children is not None
    request = await guarded(ctx, state["request"], GuardStage.input)
    if request != state["request"]:
        messages = list(state.get("messages") or [])
        if messages:
            messages[-1] = HumanMessage(request, id=ctx.run_id)
        state = {**state, "request": request, "messages": messages}
    prepared = await prepare_context(ctx, state, render_system_prompt(ctx, ctx.deps.clock()))
    usage = add_usage(empty_usage(), prepared["usage"])
    route: dict[str, Any] = {}
    if body.workflow:
        tasks = body.workflow.steps
    elif body.router:
        config = body.router
        matched = next(
            (
                r
                for r in config.routes
                if (r.client_app is not None and r.client_app == ctx.client_app)
                or any(term.casefold() in request.casefold() for term in r.contains)
            ),
            None,
        )
        if matched is None:
            try:
                choice, delta = await control(
                    ctx,
                    state,
                    "Classify the request using only these routes.",
                    {"request": request, "routes": [r.model_dump() for r in config.routes]},
                    Classification,
                )
                usage = add_usage(usage, delta)
                if choice.confidence >= config.min_confidence:
                    matched = next(
                        (r for r in config.routes if r.domain == choice.domain and r.mode == choice.mode),
                        None,
                    )
                route = choice.model_dump()
            except HubError as exc:
                if exc.code != "STRUCTURED_OUTPUT_INVALID":
                    raise
        target = matched.agent_id if matched else config.fallback_agent_id
        route |= {"agent_id": target, "fallback": matched is None}
        tasks = [TaskSpec(id="route", agent_id=target, instruction=request)]
    elif body.orchestrator:
        candidates = await ctx.deps.children.discover(ctx.tenant_id, body.orchestrator.capabilities)
        candidates = [a for a in candidates if a["id"] != ctx.agent_id]
        tasks = [
            TaskSpec(id=f"specialist_{i}", agent_id=a["id"], instruction=request)
            for i, a in enumerate(candidates[: body.orchestrator.max_specialists])
        ]
        if not tasks:
            raise HubError("No enabled specialists match the requested capabilities.", code="AGENT_NOT_FOUND")
    else:
        assert body.planner
        plan, delta = await control(
            ctx,
            state,
            "Create a small executable DAG. Use only allowed agent IDs. Dependencies reference step IDs. "
            "Do not perform the tasks yourself. Address previous failures if provided.",
            {
                "request": request,
                "allowed_agents": body.planner.agent_ids,
                "max_steps": body.planner.max_steps,
                "previous_results": state.get("results", {}),
                "feedback": state.get("evaluation", {}),
            },
            Plan,
        )
        usage = add_usage(usage, delta)
        tasks = plan.steps
        try:
            validate_task_dag(tasks)
        except ValueError as exc:
            raise HubError(str(exc), code="PLAN_INVALID") from exc
        if len(tasks) > body.planner.max_steps or any(
            t.agent_id not in body.planner.agent_ids for t in tasks
        ):
            raise HubError("Plan exceeds step bounds or uses an undeclared agent.", code="PLAN_INVALID")
    prior_tasks = {t["id"]: t for t in state.get("tasks", [])}
    retained = {}
    if body.planner:
        for task in tasks:
            result = state.get("results", {}).get(task.id)
            if result and result["status"] == "succeeded" and prior_tasks.get(task.id) == task.model_dump():
                retained[task.id] = result
    return {
        **prepared,
        "request": request,
        "messages": [HumanMessage(request, id=ctx.run_id)],
        "tasks": [t.model_dump() for t in tasks],
        "usage": usage,
        "route": route,
        "results": retained,
        "pending": [],
        "action": "dispatch",
        "evaluations": 0,
    }


@hub_node("evaluate_plan")
async def evaluate_plan(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    if not runtime.context.spec.spec.planner:
        return {}
    return await evaluate(runtime.context, state, {"request": state["request"], "plan": state["tasks"]})


async def evaluate(ctx: RunContext, state: dict[str, Any], payload: Any) -> dict[str, Any]:
    config = ctx.spec.spec.evaluators or EvaluatorSpec()
    iterations = int(state.get("evaluations", 0))
    remaining = config.max_tokens - int(state.get("evaluator_tokens", 0))
    prompt = "Evaluate correctness, completeness and whether the result addresses the request."
    input_tokens = count_tokens(prompt) + count_tokens(json.dumps(payload, ensure_ascii=False))
    if iterations >= config.max_iterations or remaining <= input_tokens + 32:
        raise HubError("Evaluator iteration or token cap reached.", code="EVALUATOR_LIMIT")
    judgment, usage = await control(
        ctx, state, prompt, payload, Judgment, max_tokens=min(512, remaining - input_tokens - 16)
    )
    tokens = int(usage["input_tokens"]) + int(usage["output_tokens"])
    if tokens > remaining:
        raise HubError("Evaluator token cap exceeded.", code="EVALUATOR_LIMIT")
    return {
        "evaluation": judgment.model_dump(),
        "usage": usage,
        "evaluations": iterations + 1,
        "evaluator_tokens": int(state.get("evaluator_tokens", 0)) + tokens,
        "action": "dispatch" if judgment.accepted else "replan",
    }


@hub_node("dispatch")
async def dispatch(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    assert ctx.deps.children is not None
    results = dict(state.get("results", {}))
    remaining = [TaskSpec.model_validate(t) for t in state["tasks"] if t["id"] not in results]
    ready = [t for t in remaining if set(t.depends_on) <= results.keys()]
    run_tasks = []
    for task in ready:
        deps = {id_: results[id_] for id_ in task.depends_on}
        succeeded = all(r["status"] == "succeeded" for r in deps.values())
        failed = any(r["status"] in ("failed", "cancelled") for r in deps.values())
        if (task.when == "all_succeeded" and not succeeded) or (task.when == "any_failed" and not failed):
            results[task.id] = {"status": "skipped", "output": None, "error": None}
        else:
            run_tasks.append(
                {
                    "id": task.id,
                    "agent_id": task.agent_id,
                    "input": {
                        "message": task_brief(
                            task.instruction,
                            state["request"],
                            deps,
                            conversation=[
                                {"role": m.type, "content": m.content}
                                for m in list(state.get("messages") or [])[:-1]
                            ],
                            summary=(state.get("summary") or {}).get("text", ""),
                        )
                    },
                }
            )
    if not run_tasks:
        return {
            "results": results,
            "pending": [],
            "action": "dispatch" if len(results) < len(state["tasks"]) else "aggregate",
        }
    # Bound each wave; later ready steps are dispatched in the next wave.
    run_tasks = run_tasks[: ctx.max_fanout]
    batch_key = f"plan{state.get('replans', 0)}:wave{state.get('wave', 0)}"
    children = await ctx.deps.children.spawn_children(ctx.tenant_id, ctx.run_id, batch_key, run_tasks)
    pending = [{"task_id": t["id"], "run_id": c["id"]} for t, c in zip(run_tasks, children, strict=True)]
    return {"results": results, "pending": pending, "action": "wait"}


@hub_node("wait")
async def wait(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ids = [p["run_id"] for p in state["pending"]]
    interrupt({"kind": "children", "ids": ids})
    # Resume is a wake-up signal only; results are always loaded from the tenant's stored runs.
    ctx = runtime.context
    assert ctx.deps.children is not None
    children = await ctx.deps.children.child_results(ctx.tenant_id, ctx.run_id, ids)
    if any(c["status"] not in ("succeeded", "failed", "cancelled") for c in children):
        raise HubError("Child batch is not terminal.", code="CHILDREN_NOT_READY")
    results = dict(state["results"])
    for pending, child in zip(state["pending"], children, strict=True):
        results[pending["task_id"]] = child
    failed = any(c["status"] != "succeeded" for c in children)
    action = "replan" if failed and ctx.spec.spec.planner else "dispatch"
    if len(results) == len(state["tasks"]) and action != "replan":
        action = "aggregate"
    return {"results": results, "pending": [], "wave": int(state.get("wave", 0)) + 1, "action": action}


@hub_node("evaluate_step")
async def evaluate_step(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    if not ctx.spec.spec.planner or not (ctx.spec.spec.evaluators or EvaluatorSpec()).after_step:
        return {}
    if state["action"] == "replan":
        return {}
    update = await evaluate(
        ctx, {**state, "evaluations": 0}, {"request": state["request"], "results": state["results"]}
    )
    if update["action"] == "dispatch":
        update["action"] = state["action"]
    return update


@hub_node("replan")
async def replan(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    config = runtime.context.spec.spec.planner
    if config is None or int(state.get("replans", 0)) >= config.max_replans:
        raise HubError("Plan could not succeed within the replan limit.", code="REPLAN_LIMIT")
    return {"replans": int(state.get("replans", 0)) + 1, "wave": 0, "evaluations": 0}


@hub_node("aggregate")
async def aggregate(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    if ctx.spec.spec.router:
        result = state["results"]["route"]
        if result["status"] != "succeeded":
            raise HubError("Routed agent failed.", code="CHILD_FAILED")
        return {"answer": (result.get("output") or {}).get("message", ""), "action": "finalize"}
    answer, usage = await control(
        ctx,
        state,
        render_system_prompt(ctx, ctx.deps.clock())
        + "\nCombine these results. Report partial failures and preserve citations.",
        {"request": state["request"], "results": state["results"]},
    )
    return {"answer": str(answer), "usage": usage, "evaluations": 0, "action": "finalize"}


@hub_node("evaluate_final")
async def evaluate_final(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    if not runtime.context.spec.spec.planner:
        return {}
    update = await evaluate(runtime.context, state, {"request": state["request"], "answer": state["answer"]})
    if update["action"] == "dispatch":
        update["action"] = "finalize"
    return update


@hub_node("finalize")
async def finalize(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    final = {
        "message": state.get("answer", ""),
        "structured": {"results": state.get("results", {}), "route": state.get("route", {})},
    }
    checked = await guarded(ctx, json.dumps(final, ensure_ascii=False), GuardStage.output)
    try:
        final = json.loads(checked)
    except ValueError as exc:
        raise HubError("Output guard returned invalid JSON.", code="OUTPUT_BLOCKED") from exc
    if not isinstance(final, dict) or not isinstance(final.get("message"), str):
        raise HubError("Output guard returned an invalid answer.", code="OUTPUT_BLOCKED")
    await ctx.deps.events.publish(
        ctx.tenant_id,
        ctx.run_id,
        EventType.ASSISTANT_MESSAGE,
        {
            "message_id": f"{ctx.run_id}:final",
            "text": final["message"],
            "structured": final.get("structured"),
        },
    )
    return {"final": final, "messages": [AIMessage(final["message"], id=f"{ctx.run_id}:final")]}


def action(state: dict[str, Any]) -> str:
    return state.get("action", "dispatch")


class MultiTemplate:
    graph_type: ClassVar[str]
    state_schema: ClassVar[type] = MultiState

    def build(self, spec: AgentSpec) -> StateGraph[Any, Any, Any, Any]:
        graph: StateGraph[Any, Any, Any, Any] = StateGraph(MultiState, context_schema=RunContext)
        for name, node in {
            "select": select,
            "evaluate_plan": evaluate_plan,
            "dispatch": dispatch,
            "wait": wait,
            "evaluate_step": evaluate_step,
            "replan": replan,
            "aggregate": aggregate,
            "evaluate_final": evaluate_final,
            "finalize": finalize,
        }.items():
            graph.add_node(name, node)
        graph.add_edge(START, "select")
        graph.add_edge("select", "evaluate_plan")
        graph.add_conditional_edges("evaluate_plan", action, ["dispatch", "replan"])
        graph.add_conditional_edges("dispatch", action, ["wait", "dispatch", "aggregate"])
        graph.add_edge("wait", "evaluate_step")
        graph.add_conditional_edges("evaluate_step", action, ["dispatch", "aggregate", "replan"])
        graph.add_edge("replan", "select")
        graph.add_edge("aggregate", "evaluate_final")
        graph.add_conditional_edges("evaluate_final", action, ["finalize", "replan"])
        graph.add_edge("finalize", END)
        return graph

    def initial_state(self, run_id: str, run_input: dict[str, Any], spec: AgentSpec) -> dict[str, Any]:
        return {
            "run_id": run_id,
            "messages": [HumanMessage(run_input["message"], id=run_id)],
            "request": run_input["message"],
            "step": 0,
            "usage": USAGE_RESET,
            "final": None,
            "tasks": [],
            "results": {},
            "pending": [],
            "wave": 0,
            "replans": 0,
            "evaluator_tokens": 0,
            "evaluations": 0,
            "action": "dispatch",
            "answer": "",
        }

    def extract_output(self, state: dict[str, Any]) -> RunOutput:
        final = state.get("final") or {}
        return {"message": final.get("message", ""), "structured": final.get("structured")}


class WorkflowTemplate(MultiTemplate):
    graph_type = "workflow"


class OrchestratorTemplate(MultiTemplate):
    graph_type = "orchestrator"


class PlanExecuteTemplate(MultiTemplate):
    graph_type = "plan_execute"


class RouterTemplate(MultiTemplate):
    graph_type = "router"
