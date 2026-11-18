"""Resource representations shared by the API and webhook payloads (LLD 02 section 3, LLD 17 section 3.3)."""

from __future__ import annotations

from typing import Any

from agent_hub.common.run_types import empty_usage
from agent_hub.common.time import to_rfc3339
from agent_hub.common.tool_specs import ExecContext, ToolSpec
from agent_hub.store.records import ApprovalRecord, RunRecord, ToolCallRecord


def run_resource(run: RunRecord, *, cancel_requested: bool | None = None) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": run.id,
        "session_id": run.session_id,
        "agent_id": run.agent_id,
        "agent_version": run.agent_version,
        "parent_run_id": run.parent_run_id,
        "root_run_id": run.root_run_id,
        "depth": run.depth,
        "user_id": run.user_id,
        "request_id": run.request_id,
        "mode": run.mode,
        "status": run.status,
        "priority": run.priority,
        "labels": run.labels or {},
        "input": run.input,
        "output": run.output,
        "error": run.error,
        "usage": {**empty_usage(), **(run.tree_usage or run.usage or {})},
        "attempt": run.attempt,
        "last_event_seq": run.last_event_seq,
        "created_at": to_rfc3339(run.created_at),
        "started_at": to_rfc3339(run.started_at),
        "finished_at": to_rfc3339(run.finished_at),
        "links": {"self": f"/v1/runs/{run.id}", "events": f"/v1/runs/{run.id}/events"},
    }
    if cancel_requested is not None or run.cancel_requested_at is not None:
        view["cancel_requested"] = bool(cancel_requested or run.cancel_requested_at)
    return view


def tool_call_links(tool_call_id: str, result_ref: str | None = None) -> dict[str, str]:
    out = {"self": f"/v1/tool-calls/{tool_call_id}"}
    if result_ref:
        out["artifact"] = f"/v1/tool-calls/{tool_call_id}/artifacts/result.json"
    return out


def tool_call_resource(call: ToolCallRecord) -> dict[str, Any]:
    return {
        "id": call.id,
        "tool": call.tool_name,
        "version": call.tool_version,
        "caller": {
            "kind": call.caller_kind,
            "user_id": call.user_id,
            "client_app": call.client_app,
            "agent_id": call.agent_id,
            "run_id": call.run_id,
        },
        "session_id": call.session_id,
        "request_id": call.request_id,
        "status": call.status,
        "args": call.args,
        "exec_context": ExecContext.model_validate(call.exec_context or {}).wire(),
        "result": call.result,
        "result_ref": call.result_ref,
        "error": call.error,
        "approval_id": call.approval_id,
        "attempt": call.attempt,
        "cancel_reason": call.cancel_reason,
        "created_at": to_rfc3339(call.created_at),
        "started_at": to_rfc3339(call.started_at),
        "finished_at": to_rfc3339(call.finished_at),
        "duration_ms": call.duration_ms,
        "links": tool_call_links(call.id, call.result_ref),
    }


def approval_resource(a: ApprovalRecord, tool: ToolSpec | None = None) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": a.id,
        "kind": a.kind,
        "status": a.status,
        "run_id": a.run_id,
        "request_id": a.request_id,
        "tool_call_id": a.tool_call_id,
        "tool_name": a.tool_name,
        "tool_version": a.tool_version,
        "args": a.args,
        "args_hash": a.args_hash,
        "reason_code": a.reason_code,
        "requested_by": {k: a.requested_by.get(k) for k in ("user_id", "client_app", "agent_id")},
        "request_note": a.request_note,
        "approver_roles": a.approver_roles,
        "decision": a.decision,
        "decided_by": a.decided_by,
        "decision_note": a.decision_note,
        "edited_args": a.edited_args,
        "expires_at": to_rfc3339(a.expires_at),
        "created_at": to_rfc3339(a.created_at),
        "decided_at": to_rfc3339(a.decided_at),
        "links": {"tool_call": f"/v1/tool-calls/{a.tool_call_id}"},
    }
    if a.run_id:
        view["links"]["run"] = f"/v1/runs/{a.run_id}"
    if tool is not None:
        view["tool"] = {
            "name": tool.name,
            "version": tool.version,
            "title": tool.title,
            "description": tool.description,
            "side_effect": tool.side_effect.value,
            "input_schema": tool.input_schema,
        }
    return view
