"""ReAct graph nodes (LLD 18 section 3)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.runtime import Runtime
from langgraph.types import interrupt

from agent_hub.common.errors import HubError, RunCancelled, ToolArgsInvalid
from agent_hub.common.ids import derived_id
from agent_hub.common.run_types import add_usage
from agent_hub.common.tool_specs import ExecContext, ToolSpec
from agent_hub.context.engine import count_tokens
from agent_hub.events.envelope import EventType
from agent_hub.graphs.context import RunContext
from agent_hub.graphs.nodes.compact import prepare_context
from agent_hub.graphs.nodes.model_call import message_id, render_system_prompt
from agent_hub.graphs.react.prompts import (
    BUDGET_EXHAUSTED_NOTE,
    TRUNCATION_NOTE,
    error_tool_message,
    failure_with_payload,
    safety_preamble,
    success_tool_message,
)
from agent_hub.graphs.react.state import PlannedCall
from agent_hub.graphs.state import last_ai_text
from agent_hub.graphs.wrapper import hub_node
from agent_hub.guardrails.models import GuardContext, GuardStage
from agent_hub.knowledge.citations import validate_citations
from agent_hub.observability.metrics import hub_react_budget_exhausted_total, hub_react_loop_iterations
from agent_hub.policy.models import Caller, PolicySubject
from agent_hub.tools.gateway import ToolCallResult, call_values
from agent_hub.tools.llm_format import from_llm_name, to_llm_name, to_llm_tools
from agent_hub.tools.registry import offered_names
from agent_hub.tools.spec import validate_args


def _require_tools(ctx: RunContext) -> None:
    if ctx.deps.registry is None or ctx.deps.policy is None or ctx.deps.tools is None:
        raise HubError(
            "ReAct agents require the tool registry, policy engine, and tool gateway.",
            code="DEPENDENCY_UNAVAILABLE",
        )


def _policy_subject(ctx: RunContext) -> PolicySubject:
    return PolicySubject(
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        roles=ctx.roles,
        scopes=ctx.scopes,
        client_app=ctx.client_app,
    )


def _caller(ctx: RunContext, offered: frozenset[str]) -> Caller:
    return Caller(
        kind="agent",
        run_id=ctx.run_id,
        session_id=ctx.session_id,
        agent_id=ctx.agent_id,
        agent_version=ctx.agent_version,
        autonomy=ctx.spec.spec.autonomy,
        offered=offered,
    )


def _tool_index(specs: list[ToolSpec]) -> dict[str, ToolSpec]:
    return {to_llm_name(s.name): s for s in specs}


def _last_ai(messages: list[AnyMessage]) -> AIMessage | None:
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            return message
    return None


def _trim_start(messages: list[AnyMessage], start: int) -> int:
    """Never leave a ToolMessage without its preceding AI tool-call message."""
    while start > 0 and getattr(messages[start], "type", None) == "tool":
        start -= 1
    return start


async def _load_tool_specs(ctx: RunContext) -> list[ToolSpec]:
    registry = ctx.deps.registry
    assert registry is not None
    specs: list[ToolSpec] = []
    if ctx.resolved_tools:
        for entry in ctx.resolved_tools:
            specs.append(await registry.get(ctx.tenant_id, entry["name"], entry.get("version")))
    else:
        from agent_hub.common.tool_specs import ToolRef

        for raw in ctx.spec.spec.tools:
            ref = ToolRef.parse(raw)
            specs.append(await registry.get(ctx.tenant_id, ref.name, ref.version))
    return specs


def _normalize_tool_calls(ai: AIMessage) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for item in ai.tool_calls or []:
        if isinstance(item, dict):
            calls.append(dict(item))
        else:
            calls.append(
                {
                    "id": item.get("id") if isinstance(item, dict) else getattr(item, "id", ""),
                    "name": item.get("name") if isinstance(item, dict) else getattr(item, "name", ""),
                    "args": item.get("args") if isinstance(item, dict) else getattr(item, "args", {}),
                }
            )
    return calls


def _counts_as_tool_error(decision: str, reason_code: str | None = None) -> bool:
    return bool(decision == "deny" and reason_code in ("TOOL_ARGS_INVALID", "INVALID_ARGUMENTS"))


@hub_node("input_guard")
async def input_guard(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    guards = ctx.deps.guards
    messages = list(state.get("messages") or [])
    latest = messages[-1] if messages else None
    text = ""
    if isinstance(latest, HumanMessage):
        content = latest.content
        text = content if isinstance(content, str) else json.dumps(content)
    if guards is None or not text:
        return {}
    gctx = GuardContext(
        tenant_id=ctx.tenant_id,
        stage=GuardStage.input,
        run_id=ctx.run_id,
        agent_id=ctx.agent_id,
        user_id=ctx.user_id,
    )
    result = await guards.run(GuardStage.input, text, gctx)
    if result.blocked:
        return {
            "blocked": True,
            "final": {"message": result.user_message or "", "structured": None},
            "guard_findings": [f.public() for f in result.findings],
        }
    if result.text and result.text != text and isinstance(latest, HumanMessage):
        messages[-1] = HumanMessage(result.text, id=latest.id)
        return {"messages": [messages[-1]], "guard_findings": [f.public() for f in result.findings]}
    return {"guard_findings": [f.public() for f in result.findings]}


@hub_node("agent")
async def agent(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    _require_tools(ctx)
    limits = ctx.spec.spec.limits
    tool_calls_total = int(state.get("tool_calls_total") or 0)
    bind_tools = (
        tool_calls_total < limits.max_tool_calls
        and not state.get("cancelled_tools")
        and not state.get("force_final")
    )
    if not bind_tools:
        hub_react_budget_exhausted_total.inc()
    specs = await _load_tool_specs(ctx) if bind_tools else []
    tool_defs = to_llm_tools(specs) if bind_tools else None
    index = _tool_index(specs)
    system = render_system_prompt(ctx, ctx.deps.clock()) + "\n\n" + safety_preamble()
    compacted = await prepare_context(
        ctx, state, system, extra_tokens=count_tokens(json.dumps(tool_defs)) if tool_defs else 0
    )
    start = compacted["context_start"]
    prompt: list[AnyMessage] = [SystemMessage(system)]
    if compacted["summary"].get("text"):
        prompt.append(SystemMessage("Earlier conversation summary: " + compacted["summary"]["text"]))
    prompt.extend(list(state.get("messages") or [])[start:])
    if not bind_tools:
        prompt.append(SystemMessage(BUDGET_EXHAUSTED_NOTE))
    step = int(state.get("step") or 0) + 1
    deps = ctx.deps
    msg_id = message_id(ctx, step)
    citation_guard = bool(ctx.spec.spec.knowledge and ctx.spec.spec.knowledge.require_citations)
    stream_tokens = ctx.spec.spec.stream_mode == "tokens" and not citation_guard
    writer = deps.events.delta_writer(ctx.tenant_id, ctx.run_id, msg_id)

    async def on_token(text: str) -> None:
        await deps.cancel.check_throttled()
        if stream_tokens:
            await writer.write(text)

    result = await deps.models.stream(
        ctx.model_ctx(),
        ctx.spec.spec.model.alias,
        prompt,
        tools=tool_defs,
        on_token=on_token,
    )
    await writer.flush()
    message = result.message
    message.id = msg_id

    if bind_tools and isinstance(message, AIMessage):
        calls = _normalize_tool_calls(message)
        max_step = limits.max_tool_calls_per_step
        if len(calls) > max_step:
            message = AIMessage(
                content=(message.content if isinstance(message.content, str) else json.dumps(message.content))
                + f"\n\n{TRUNCATION_NOTE}",
                tool_calls=calls[:max_step],
                id=msg_id,
                usage_metadata=message.usage_metadata,
            )
        unknown = [c for c in (message.tool_calls or []) if c.get("name") not in index]
        if unknown:
            # Keep the message; policy_gate maps unknown names to INVALID_ARGUMENTS.
            pass

    text = message.content if isinstance(message.content, str) else ""
    if not citation_guard:
        await deps.events.publish(
            ctx.tenant_id, ctx.run_id, EventType.ASSISTANT_MESSAGE, {"message_id": msg_id, "text": text}
        )
    await deps.events.publish(
        ctx.tenant_id,
        ctx.run_id,
        EventType.USAGE,
        {
            "alias": ctx.spec.spec.model.alias,
            "model": result.model,
            "input_tokens": result.usage["input_tokens"],
            "output_tokens": result.usage["output_tokens"],
            "cost_usd": result.usage["cost_usd"],
        },
    )
    hub_react_loop_iterations.observe(1 + tool_calls_total)
    return {**compacted, "messages": [message], "usage": add_usage(compacted["usage"], result.usage)}


@hub_node("policy_gate")
async def policy_gate(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    _require_tools(ctx)
    ai = _last_ai(list(state.get("messages") or []))
    if ai is None:
        return {"planned": []}
    specs = await _load_tool_specs(ctx)
    by_llm = _tool_index(specs)
    offered = offered_names([{"name": s.name} for s in specs])
    subject = _policy_subject(ctx)
    caller = _caller(ctx, offered)
    planned: list[PlannedCall] = []
    pending: list[dict] = []
    tool_error_count = int(state.get("tool_error_count") or 0)
    for call in _normalize_tool_calls(ai)[: ctx.spec.spec.limits.max_tool_calls_per_step]:
        llm_call_id = str(call.get("id") or "")
        llm_name = str(call.get("name") or "")
        tool_call_id = derived_id("tcl", ctx.run_id, llm_call_id)
        raw_args = call.get("args") or {}
        args = raw_args if isinstance(raw_args, dict) else {}
        hub_name = from_llm_name(llm_name)
        spec = by_llm.get(llm_name)
        if spec is None:
            planned.append(
                PlannedCall(
                    llm_call_id=llm_call_id,
                    tool_name=hub_name,
                    args=args,
                    tool_call_id=tool_call_id,
                    decision="deny",
                    reason_code="INVALID_ARGUMENTS",
                    grant_token=None,
                    approval_id=None,
                )
            )
            tool_error_count += 1
            continue
        try:
            args = validate_args(spec, args)
        except ToolArgsInvalid:
            planned.append(
                PlannedCall(
                    llm_call_id=llm_call_id,
                    tool_name=spec.name,
                    args=args,
                    tool_call_id=tool_call_id,
                    decision="deny",
                    reason_code="TOOL_ARGS_INVALID",
                    grant_token=None,
                    approval_id=None,
                )
            )
            tool_error_count += 1
            continue
        decision = await ctx.deps.policy.check(  # type: ignore[union-attr]
            subject,
            caller,
            spec,
            args,
            tool_call_id=tool_call_id,
            request_id=ctx.request_id or None,
        )
        effect = decision.effect
        planned_call = PlannedCall(
            llm_call_id=llm_call_id,
            tool_name=spec.name,
            args=args,
            tool_call_id=tool_call_id,
            decision=effect,
            reason_code=decision.reason_code,
            grant_token=decision.grant_token,
            approval_id=None,
        )
        if effect == "require_approval" and ctx.deps.approvals is not None:
            values = call_values(
                subject,
                caller,
                spec,
                args,
                idempotency_key=f"{ctx.run_id}:{llm_call_id}",
                effect=ctx.deps.policy.classify(spec, args),  # type: ignore[union-attr]
                exec_context=ExecContext(),
                request_id=ctx.request_id,
                tool_call_id=tool_call_id,
                status="pending_approval",
                policy_reason=decision.reason_code,
                matched_grant_id=decision.matched_grant_id,
            )
            record = await ctx.deps.approvals.request_tool_approval(
                subject,
                caller,
                spec,
                args,
                call_values=values,
                decision=decision,
                note=None,
            )
            planned_call["approval_id"] = record.approval_id
            pending.append({"approval_id": record.approval_id, "tool_call_id": tool_call_id})
        planned.append(planned_call)
    return {"planned": planned, "pending_approvals": pending, "tool_error_count": tool_error_count}


@hub_node("approval_interrupt")
async def approval_interrupt(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    planned = list(state.get("planned") or [])
    pending = [p for p in planned if p.get("decision") == "require_approval"]
    if not pending:
        return {}
    resume = interrupt(
        {
            "approvals": [p["approval_id"] for p in pending if p.get("approval_id")],
            "run_id": ctx.run_id,
        }
    )
    decisions: dict[str, dict] = dict(state.get("approval_decisions") or {})
    if isinstance(resume, dict):
        decisions.update(resume.get("decisions") or resume)
    offered = offered_names([{"name": p["tool_name"]} for p in planned])
    subject = _policy_subject(ctx)
    caller = _caller(ctx, offered)
    registry = ctx.deps.registry
    assert registry is not None and ctx.deps.policy is not None
    updated: list[PlannedCall] = []
    tool_error_count = int(state.get("tool_error_count") or 0)
    for call in planned:
        if call.get("decision") != "require_approval":
            updated.append(call)
            continue
        approval_id = call.get("approval_id")
        verdict = decisions.get(approval_id or "", {})
        choice = verdict.get("decision") or verdict.get("status")
        if choice in ("rejected", "expired", "cancelled"):
            updated.append(
                PlannedCall(
                    **{**call, "decision": "deny", "reason_code": "NOT_APPROVED", "grant_token": None}
                )
            )
            tool_error_count += 1
            continue
        if choice not in ("approved", "approve"):
            updated.append(call)
            continue
        final_args = verdict.get("args") or call["args"]
        spec = await registry.get(ctx.tenant_id, call["tool_name"])
        try:
            final_args = validate_args(spec, final_args)
        except ToolArgsInvalid:
            updated.append(
                PlannedCall(
                    **{**call, "decision": "deny", "reason_code": "TOOL_ARGS_INVALID", "grant_token": None}
                )
            )
            tool_error_count += 1
            continue
        decision = await ctx.deps.policy.check(
            subject,
            caller,
            spec,
            final_args,
            tool_call_id=call["tool_call_id"],
            request_id=ctx.request_id or None,
            approved=True,
        )
        if decision.effect != "allow":
            updated.append(
                PlannedCall(
                    **{**call, "decision": "deny", "reason_code": decision.reason_code, "grant_token": None}
                )
            )
            tool_error_count += 1
        else:
            updated.append(
                PlannedCall(
                    **{**call, "decision": "allow", "args": final_args, "grant_token": decision.grant_token}
                )
            )
    return {"planned": updated, "approval_decisions": decisions, "tool_error_count": tool_error_count}


@hub_node("execute_tools")
async def execute_tools(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    _require_tools(ctx)
    planned = list(state.get("planned") or [])
    if state.get("cancelled_tools"):
        return {"planned": [], "pending_approvals": []}
    limits = ctx.spec.spec.limits
    token_budget = limits.tool_result_tokens
    guards = ctx.deps.guards
    gateway = ctx.deps.tools
    assert gateway is not None
    registry = ctx.deps.registry
    assert registry is not None
    subject = _policy_subject(ctx)
    offered = offered_names([{"name": p["tool_name"]} for p in planned])
    caller = _caller(ctx, offered)
    semaphore = asyncio.Semaphore(limits.max_parallel_tools)
    tool_error_count = int(state.get("tool_error_count") or 0)
    tool_calls_total = int(state.get("tool_calls_total") or 0)
    results: dict[str, str] = {}
    citations = set(state.get("citations") or [])
    cancelled = False

    async def run_call(call: PlannedCall) -> None:
        nonlocal tool_error_count, tool_calls_total, cancelled
        llm_call_id = call["llm_call_id"]
        if cancelled:
            return
        if call.get("decision") == "deny":
            payload: dict[str, Any]
            if call.get("reason_code") == "NOT_APPROVED":
                payload = {"error": {"code": "NOT_APPROVED", "reason": "rejected"}}
            elif call.get("reason_code") in ("TOOL_ARGS_INVALID", "INVALID_ARGUMENTS"):
                payload = {
                    "error": {
                        "code": "INVALID_ARGUMENTS",
                        "details": [{"pointer": "", "message": call.get("reason_code", "invalid")}],
                    }
                }
            else:
                payload = {"error": {"code": "NOT_PERMITTED", "reason": "NO_GRANT"}}
            results[llm_call_id] = error_tool_message(payload)
            if _counts_as_tool_error("deny", call.get("reason_code")):
                tool_error_count += 1
            tool_calls_total += 1
            return
        if call.get("decision") != "allow":
            return
        spec = await registry.get(ctx.tenant_id, call["tool_name"])
        async with semaphore:
            try:
                await ctx.deps.cancel.raise_if_cancelled()
            except RunCancelled:
                cancelled = True
                await gateway.cancel(
                    ctx.tenant_id,
                    call["tool_call_id"],
                    "run",
                    interruptible=bool(spec.interruptible),
                )
                return
            effect = ctx.deps.policy.classify(spec, call["args"])  # type: ignore[union-attr]
            await ctx.deps.events.publish(
                ctx.tenant_id,
                ctx.run_id,
                EventType.TOOL_STARTED,
                {
                    "tool_call_id": call["tool_call_id"],
                    "tool": call["tool_name"],
                    "args_preview": {},
                },
            )
            outcome = await gateway.invoke(
                subject,
                caller,
                spec,
                call["args"],
                idempotency_key=f"{ctx.run_id}:{llm_call_id}",
                grant_token=call.get("grant_token") or "",
                wait_ms=spec.timeout_ms + 2000,
                effect=effect,
                request_id=ctx.request_id,
                tool_call_id=call["tool_call_id"],
            )
        tool_calls_total += 1
        content = await format_tool_result(outcome, call["tool_name"], token_budget, guards, ctx)
        if content is None:
            cancelled = True
            return
        results[llm_call_id] = content
        if outcome.status == "succeeded":
            if isinstance(outcome.result, dict) and (
                call["tool_name"] in {"kb.search", "kb.sql_query"} or spec.source.value == "openapi"
            ):
                if isinstance(outcome.result.get("citation"), str):
                    citations.add(outcome.result["citation"])
                for row in outcome.result.get("results", []):
                    if isinstance(row, dict) and isinstance(row.get("citation"), str):
                        citations.add(row["citation"])
            await ctx.deps.events.publish(
                ctx.tenant_id,
                ctx.run_id,
                EventType.TOOL_COMPLETED,
                {
                    "tool_call_id": call["tool_call_id"],
                    "tool": call["tool_name"],
                    "duration_ms": outcome.duration_ms,
                    "result_preview": None,
                },
            )
        else:
            err = (
                outcome.error.model_dump()
                if outcome.error is not None
                else {"code": "TOOL_FAILED", "message": outcome.status}
            )
            await ctx.deps.events.publish(
                ctx.tenant_id,
                ctx.run_id,
                EventType.TOOL_FAILED,
                {"tool_call_id": call["tool_call_id"], "tool": call["tool_name"], "error": err},
            )
            tool_error_count += 1

    await asyncio.gather(*(run_call(c) for c in planned))
    if cancelled:
        return {"cancelled_tools": True, "planned": [], "pending_approvals": []}
    tool_messages = [
        ToolMessage(results[c["llm_call_id"]], tool_call_id=c["llm_call_id"])
        for c in planned
        if c["llm_call_id"] in results
    ]
    update: dict[str, Any] = {
        "messages": tool_messages,
        "planned": [],
        "pending_approvals": [],
        "tool_error_count": tool_error_count,
        "tool_calls_total": tool_calls_total,
        "citations": sorted(citations),
    }
    if tool_error_count >= limits.max_tool_errors:
        update["force_final"] = True
        await ctx.deps.events.publish(
            ctx.tenant_id,
            ctx.run_id,
            EventType.WARNING,
            {
                "code": "MAX_TOOL_ERRORS",
                "message": "Too many tool errors; finishing with the best answer available.",
            },
        )
    return update


async def format_tool_result(
    outcome: ToolCallResult,
    tool_name: str,
    token_budget: int,
    guards: Any,
    ctx: RunContext,
) -> str | None:
    if outcome.status == "cancelled":
        return None
    if outcome.result_ref:
        size = 0
        if isinstance(outcome.result, dict):
            size = int(outcome.result.get("size_bytes") or 0)
        payload = {
            "result_ref": outcome.result_ref,
            "size_bytes": size,
            "note": "Full result stored; not shown",
        }
        return error_tool_message(payload)
    if outcome.error:
        err = outcome.error
        if err.code == "TOOL_RESULT_TOO_LARGE":
            return error_tool_message(
                {
                    "error": {
                        "code": "TOOL_RESULT_TOO_LARGE",
                        "message": err.message or "Result exceeded 64 KB; narrow the request",
                    }
                }
            )
        if outcome.result is not None:
            error_body = {
                "code": err.code,
                "message": err.message,
                "retryable": err.retryable,
            }
            body = failure_with_payload(tool_name, outcome.result, error_body, token_budget=token_budget)
        else:
            body = error_tool_message(
                {
                    "error": {
                        "code": err.code,
                        "message": err.message,
                        "retryable": err.retryable,
                    }
                }
            )
    else:
        body = success_tool_message(tool_name, outcome.result, token_budget=token_budget)
    if guards is not None:
        gctx = GuardContext(
            tenant_id=ctx.tenant_id,
            stage=GuardStage.tool_output,
            run_id=ctx.run_id,
            agent_id=ctx.agent_id,
            tool_name=tool_name,
        )
        result = await guards.run(GuardStage.tool_output, body, gctx)
        if result.blocked:
            return error_tool_message({"error": {"code": "TOOL_OUTPUT_BLOCKED", "message": "blocked"}})
        return result.text or body
    return body


@hub_node("output_guard")
async def output_guard(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    ctx = runtime.context
    guards = ctx.deps.guards
    text = last_ai_text(state)
    if ctx.spec.spec.knowledge and ctx.spec.spec.knowledge.require_citations:
        validate_citations(text, state.get("citations") or [])
    if guards is None or not text:
        return {}
    gctx = GuardContext(
        tenant_id=ctx.tenant_id,
        stage=GuardStage.output,
        run_id=ctx.run_id,
        agent_id=ctx.agent_id,
        user_id=ctx.user_id,
    )
    result = await guards.run(GuardStage.output, text, gctx)
    if result.blocked:
        return {
            "blocked": True,
            "final": {"message": result.user_message or "", "structured": None},
            "guard_findings": [f.public() for f in result.findings],
        }
    if result.text and result.text != text:
        messages = list(state.get("messages") or [])
        for i in range(len(messages) - 1, -1, -1):
            if isinstance(messages[i], AIMessage):
                messages[i] = AIMessage(result.text, id=messages[i].id)
                return {"messages": [messages[i]], "guard_findings": [f.public() for f in result.findings]}
    return {"guard_findings": [f.public() for f in result.findings]}


@hub_node("finalize")
async def finalize(state: dict[str, Any], runtime: Runtime[RunContext]) -> dict[str, Any]:
    final = state.get("final")
    if not final:
        final = {"message": last_ai_text(state), "structured": None}
    ctx = runtime.context
    if ctx.spec.spec.knowledge and ctx.spec.spec.knowledge.require_citations:
        await ctx.deps.events.publish(
            ctx.tenant_id,
            ctx.run_id,
            EventType.ASSISTANT_MESSAGE,
            {"message_id": f"{ctx.run_id}:final", "text": final["message"]},
        )
    return {"final": final}
