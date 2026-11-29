"""Runs a direct workflow inside one request.

Tool steps go through ``DirectToolService.invoke`` (validation, policy, grants, approvals, audit and the
tool executor, exactly like ``POST /v1/tools/{name}/invoke``); a call still running after the tool's sync
window is polled until the workflow's own timeout. Agent steps start an async job and wait for it. LLM steps
call the model directly (typed JSON when the step has an ``output_schema``). Steps whose dependencies are done
run together in waves, bounded by ``max_parallel``. A step's ``if`` is checked just before it would run; when
false the step is skipped, and that skip does not block ``all_succeeded`` dependents.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from jsonschema import Draft202012Validator

from agent_hub.audit.models import AuditActor, AuditEmitter, AuditEvent
from agent_hub.common.errors import DependencyUnavailable, HubError, NotFound, ValidationError
from agent_hub.common.run_types import TERMINAL_STATUSES
from agent_hub.identity.principal import Principal
from agent_hub.policy.models import PolicySubject
from agent_hub.store.records import RunRecord, ToolCallRecord
from agent_hub.tools.direct import InvokeRequest
from agent_hub.tools.gateway import ToolCallResult
from agent_hub.workflows.llm import LlmCaller, LlmRequest
from agent_hub.workflows.spec import LlmSpec, StepSpec, WorkflowSpec
from agent_hub.workflows.templating import TemplateError, render

StepStatus = Literal["succeeded", "failed", "skipped", "pending_approval", "not_run"]
TOOL_DONE = frozenset({"succeeded", "failed", "cancelled", "pending_approval"})
MAX_LLM_FILE_BYTES = 20 * 1024 * 1024
WorkflowStatus = Literal["succeeded", "failed", "waiting_approval"]


class ToolInvoker(Protocol):
    async def invoke(
        self,
        subject: PolicySubject,
        name: str,
        request: InvokeRequest,
        *,
        idempotency_key: str | None,
        request_id: str | None,
    ) -> ToolCallResult: ...

    async def get_call(
        self, subject: PolicySubject, tool_call_id: str, *, is_admin: bool
    ) -> ToolCallRecord: ...


class FileReader(Protocol):
    async def get(self, tenant_id: str, file_id: str) -> Any: ...
    async def read(self, tenant_id: str, file_id: str, *, max_bytes: int | None = None) -> bytes | None: ...


class JobStarter(Protocol):
    async def create_job(
        self,
        p: Principal,
        *,
        agent_id: str,
        session_id: str | None,
        input: dict[str, Any],
        labels: dict[str, str],
        priority: Literal["normal", "low"],
        deadline_s: int | None,
        metadata: dict[str, str],
        idempotency_key: str | None,
        request_hash: str | None,
    ) -> Any: ...


class RunReader(Protocol):
    async def get(self, tenant_id: str, run_id: str) -> RunRecord | None: ...


@dataclass
class StepOutcome:
    status: StepStatus
    result: Any = None
    error: dict[str, Any] | None = None
    tool_call_id: str | None = None
    run_id: str | None = None
    approval_id: str | None = None
    duration_ms: int | None = None
    usage: dict[str, Any] | None = None
    items: list[StepOutcome] | None = None
    skip_reason: Literal["condition", "dependencies"] | None = None

    def view(self) -> dict[str, Any]:
        body: dict[str, Any] = {"status": self.status}
        for key in (
            "skip_reason",
            "tool_call_id",
            "run_id",
            "approval_id",
            "result",
            "error",
            "usage",
            "duration_ms",
        ):
            value = getattr(self, key)
            if value is not None:
                body[key] = value
        if self.items is not None:
            body["items"] = [item.view() for item in self.items]
        return body

    def scope(self) -> dict[str, Any]:
        return {"status": self.status, "result": self.result, "error": self.error}


@dataclass
class WorkflowResult:
    workflow: str
    status: WorkflowStatus
    output: Any = None
    steps: dict[str, StepOutcome] = field(default_factory=dict)
    error: dict[str, Any] | None = None
    duration_ms: int = 0

    def view(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "workflow": self.workflow,
            "status": self.status,
            "output": self.output,
            "steps": {k: v.view() for k, v in self.steps.items()},
            "duration_ms": self.duration_ms,
        }
        if self.error is not None:
            body["error"] = self.error
        return body


def _error(code: str, message: str) -> dict[str, Any]:
    return {"code": code, "message": message}


def _ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, default=str)


def _ids(value: Any) -> list[str]:
    """File IDs from a rendered ``documents``/``images`` value: one ID, a list, or empties to skip."""
    items = value if isinstance(value, list) else [value]
    return [v for v in items if isinstance(v, str) and v]


class WorkflowRunner:
    def __init__(
        self,
        workflows: Mapping[str, WorkflowSpec],
        *,
        tools: ToolInvoker,
        audit: AuditEmitter,
        runs: JobStarter | None = None,
        run_store: RunReader | None = None,
        llm: LlmCaller | None = None,
        files: FileReader | None = None,
        poll_s: float = 0.5,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self._workflows = dict(workflows)
        self._tools = tools
        self._audit = audit
        self._runs = runs
        self._run_store = run_store
        self._llm = llm
        self._files = files
        self._poll_s = poll_s
        self._sleep = sleep

    def list(self) -> list[WorkflowSpec]:
        return [self._workflows[name] for name in sorted(self._workflows)]

    def get(self, name: str) -> WorkflowSpec:
        spec = self._workflows.get(name)
        if spec is None:
            raise NotFound("workflow", name)
        return spec

    async def invoke(
        self, principal: Principal, name: str, input: dict[str, Any], *, idempotency_key: str | None
    ) -> WorkflowResult:
        spec = self.get(name)
        input = self._validate_input(spec, input)
        started = time.monotonic()
        result = WorkflowResult(workflow=name, status="succeeded")
        loop_start = asyncio.get_running_loop().time()
        deadline = asyncio.timeout(spec.spec.timeout_s)
        try:
            async with deadline:
                await self._run(principal, spec, input, idempotency_key, result.steps, deadline, loop_start)
        except TimeoutError:
            limit = round((deadline.when() or loop_start) - loop_start)
            result.status = "failed"
            result.error = _error("WORKFLOW_TIMEOUT", f"Workflow exceeded {limit}s.")
        for step in spec.spec.steps:
            result.steps.setdefault(step.id, StepOutcome(status="not_run"))
        result.steps = {s.id: result.steps[s.id] for s in spec.spec.steps}
        if result.error is None:
            self._finish(spec, input, result)
        result.duration_ms = _ms(started)
        await self._audit_invoked(principal, result)
        return result

    # --- internals -----------------------------------------------------------------------
    @staticmethod
    def _validate_input(spec: WorkflowSpec, input: dict[str, Any]) -> dict[str, Any]:
        schema = spec.spec.input
        defaults = {
            k: v["default"]
            for k, v in (schema.get("properties") or {}).items()
            if isinstance(v, dict) and "default" in v and k not in input
        }
        merged = {**defaults, **input}
        errors = sorted(Draft202012Validator(schema).iter_errors(merged), key=lambda e: list(e.path))
        if errors:
            raise ValidationError(
                "Workflow input does not match its schema.",
                details={
                    "errors": [
                        {"path": "/".join(str(p) for p in e.path), "message": e.message} for e in errors[:20]
                    ]
                },
            )
        return merged

    async def _run(
        self,
        principal: Principal,
        spec: WorkflowSpec,
        input: dict[str, Any],
        key: str | None,
        done: dict[str, StepOutcome],
        deadline: asyncio.Timeout,
        loop_start: float,
    ) -> None:
        steps = spec.spec.steps
        gate = asyncio.Semaphore(spec.spec.max_parallel)
        while len(done) < len(steps):
            ready = [s for s in steps if s.id not in done and set(s.depends_on) <= done.keys()]
            scope = {"input": input, "steps": {k: v.scope() for k, v in done.items()}}
            runnable: list[StepSpec] = []
            for step in ready:
                deps = [done[d] for d in step.depends_on]
                succeeded = all(d.status == "succeeded" or d.skip_reason == "condition" for d in deps)
                failed = any(d.status == "failed" for d in deps)
                if (step.when == "all_succeeded" and not succeeded) or (
                    step.when == "any_failed" and not failed
                ):
                    done[step.id] = StepOutcome(status="skipped", skip_reason="dependencies")
                    continue
                condition = step.condition
                try:
                    if condition is not None and not condition.evaluate(scope):
                        done[step.id] = StepOutcome(status="skipped", skip_reason="condition")
                        continue
                except TemplateError as exc:
                    done[step.id] = StepOutcome(status="failed", error=_error("TEMPLATE_ERROR", str(exc)))
                    continue
                runnable.append(step)
            if not runnable:
                continue
            for step in runnable:
                current = deadline.when()
                if step.timeout_s is not None and current is not None:
                    deadline.reschedule(max(current, loop_start + step.timeout_s))
            outcomes = await asyncio.gather(
                *(self._step(principal, spec, step, scope, key, gate) for step in runnable)
            )
            done.update({step.id: outcome for step, outcome in zip(runnable, outcomes, strict=True)})
            if any(o.status == "pending_approval" for o in outcomes):
                return

    async def _step(
        self,
        principal: Principal,
        spec: WorkflowSpec,
        step: StepSpec,
        scope: dict[str, Any],
        key: str | None,
        gate: asyncio.Semaphore,
    ) -> StepOutcome:
        if step.timeout_s is None:
            return await self._step_body(principal, spec, step, scope, key, gate)
        started = time.monotonic()
        try:
            async with asyncio.timeout(step.timeout_s):
                return await self._step_body(principal, spec, step, scope, key, gate)
        except TimeoutError:
            return StepOutcome(
                status="failed",
                error=_error("STEP_TIMEOUT", f"Step exceeded {step.timeout_s}s."),
                duration_ms=_ms(started),
            )

    async def _step_body(
        self,
        principal: Principal,
        spec: WorkflowSpec,
        step: StepSpec,
        scope: dict[str, Any],
        key: str | None,
        gate: asyncio.Semaphore,
    ) -> StepOutcome:
        started = time.monotonic()
        if step.for_each is None:
            async with gate:
                outcome = await self._once(principal, spec, step, scope, key and f"{key}:{step.id}")
            outcome.duration_ms = outcome.duration_ms or _ms(started)
            return outcome
        try:
            items = render(step.for_each, scope)
        except TemplateError as exc:
            return StepOutcome(
                status="failed", error=_error("TEMPLATE_ERROR", str(exc)), duration_ms=_ms(started)
            )
        if not isinstance(items, list):
            return StepOutcome(
                status="failed",
                error=_error(
                    "TEMPLATE_ERROR", f"for_each must resolve to a list, got {type(items).__name__}"
                ),
            )
        if len(items) > spec.spec.max_items:
            return StepOutcome(
                status="failed",
                error=_error(
                    "TOO_MANY_ITEMS", f"for_each has {len(items)} items; the limit is {spec.spec.max_items}"
                ),
            )

        async def one(index: int, item: Any) -> StepOutcome:
            async with gate:
                item_key = key and f"{key}:{step.id}:{index}"
                return await self._once(
                    principal, spec, step, {**scope, "item": item, "index": index}, item_key
                )

        per_item = list(await asyncio.gather(*(one(i, item) for i, item in enumerate(items))))
        tolerate = step.on_item_error == "continue"
        outcome = StepOutcome(
            status="succeeded",
            result=[None if tolerate and o.status == "failed" else o.result for o in per_item],
            items=per_item,
        )
        if any(o.status == "pending_approval" for o in per_item):
            outcome.status = "pending_approval"
        elif not tolerate and (failed := next((o for o in per_item if o.status == "failed"), None)):
            outcome.status = "failed"
            outcome.error = failed.error
        outcome.duration_ms = _ms(started)
        return outcome

    async def _once(
        self, principal: Principal, spec: WorkflowSpec, step: StepSpec, scope: dict[str, Any], key: str | None
    ) -> StepOutcome:
        derived = key and f"wf:{spec.name}:{key}"
        try:
            if step.tool is not None:
                return await self._tool(principal, step, step.tool, render(step.args, scope), derived)
            if step.llm is not None:
                return await self._llm_step(principal, step.llm, scope)
            assert step.agent is not None and step.message is not None
            message = render(step.message, scope)
            return await self._agent(principal, spec, step, step.agent, message, derived)
        except TemplateError as exc:
            return StepOutcome(status="failed", error=_error("TEMPLATE_ERROR", str(exc)))
        except HubError as exc:
            return StepOutcome(status="failed", error=_error(exc.code, exc.message))

    async def _tool(
        self, principal: Principal, step: StepSpec, tool: str, args: Any, key: str | None
    ) -> StepOutcome:
        if not isinstance(args, dict):
            return StepOutcome(
                status="failed", error=_error("TEMPLATE_ERROR", "args must resolve to an object")
            )
        subject = PolicySubject.from_principal(principal)
        called = await self._tools.invoke(
            subject,
            tool,
            InvokeRequest(args=args, version=step.version, confirm=step.confirm, mode="sync"),
            idempotency_key=key,
            request_id=principal.request_id,
        )
        # Long tools (OCR) outlive the sync window; keep waiting until the workflow timeout cancels us.
        while called.status not in TOOL_DONE:
            await self._sleep(self._poll_s)
            record = await self._tools.get_call(subject, called.tool_call_id, is_admin=False)
            called = ToolCallResult.from_record(record)
        outcome = StepOutcome(
            status="failed",
            result=called.result,
            tool_call_id=called.tool_call_id,
            duration_ms=called.duration_ms,
            error=called.error.model_dump() if called.error is not None else None,
        )
        if called.status == "succeeded":
            outcome.status = "succeeded"
        elif called.status == "pending_approval":
            outcome.status = "pending_approval"
            outcome.approval_id = called.approval_id
        return outcome

    async def _llm_step(self, principal: Principal, cfg: LlmSpec, scope: dict[str, Any]) -> StepOutcome:
        if self._llm is None:
            raise DependencyUnavailable("LLM steps are not available in this process.")
        prompt = _as_text(render(cfg.prompt, scope))
        system = _as_text(render(cfg.system, scope)) if cfg.system else None
        texts = [
            (await self._file(principal, file_id)).decode("utf-8", errors="replace")
            for file_id in _ids(render(cfg.documents, scope))
        ]
        body = "\n\n".join([prompt, *texts])
        truncated = len(body) > cfg.max_input_chars
        images = []
        for file_id in _ids(render(cfg.images, scope)):
            stored = await self._files.get(principal.tenant_id, file_id) if self._files else None
            data = await self._file(principal, file_id)
            content_type = getattr(stored, "content_type", "image/png")
            images.append(f"data:{content_type};base64,{base64.b64encode(data).decode()}")
        answer = await self._llm.call(
            principal,
            LlmRequest(
                agent=cfg.agent,
                model=cfg.model,
                system=system,
                prompt=body[: cfg.max_input_chars],
                images=images,
                output_schema=cfg.output_schema,
                max_tokens=cfg.max_tokens,
                omit_nulls=cfg.omit_nulls,
            ),
        )
        usage = {**answer.usage, "input_truncated": truncated}
        return StepOutcome(status="succeeded", result=answer.result, usage=usage)

    async def _file(self, principal: Principal, file_id: str) -> bytes:
        if self._files is None:
            raise DependencyUnavailable("File storage is not available in this process.")
        data = await self._files.read(principal.tenant_id, file_id, max_bytes=MAX_LLM_FILE_BYTES)
        if data is None:
            raise NotFound("file", file_id)
        return data

    async def _agent(
        self,
        principal: Principal,
        spec: WorkflowSpec,
        step: StepSpec,
        agent: str,
        message: Any,
        key: str | None,
    ) -> StepOutcome:
        if self._runs is None or self._run_store is None:
            raise DependencyUnavailable("Agent steps are not available in this process.")
        created = await self._runs.create_job(
            principal,
            agent_id=agent,
            session_id=None,
            input={"message": message if isinstance(message, str) else json.dumps(message, default=str)},
            labels={},
            priority="normal",
            deadline_s=None,
            metadata={"workflow": spec.name, "workflow_step": step.id},
            idempotency_key=key,
            request_hash=None,
        )
        run: RunRecord = created.run
        while run.status not in TERMINAL_STATUSES:
            await self._sleep(self._poll_s)
            latest = await self._run_store.get(principal.tenant_id, run.id)
            if latest is None:
                raise NotFound("run", run.id)
            run = latest
        if run.status == "succeeded":
            return StepOutcome(status="succeeded", result=run.output, run_id=run.id)
        return StepOutcome(
            status="failed",
            run_id=run.id,
            error=run.error or _error("RUN_" + run.status.upper(), f"Agent run ended {run.status}."),
        )

    @staticmethod
    def _finish(spec: WorkflowSpec, input: dict[str, Any], result: WorkflowResult) -> None:
        if any(o.status == "pending_approval" for o in result.steps.values()):
            result.status = "waiting_approval"
            return
        if any(o.status == "failed" for o in result.steps.values()):
            result.status = "failed"
        scope = {"input": input, "steps": {k: v.scope() for k, v in result.steps.items()}}
        try:
            result.output = render(spec.spec.output, scope)
        except TemplateError as exc:
            result.output = None
            if result.status == "succeeded":
                result.status = "failed"
                result.error = _error("OUTPUT_UNRESOLVED", str(exc))

    async def _audit_invoked(self, principal: Principal, result: WorkflowResult) -> None:
        await self._audit.emit(
            principal.tenant_id,
            AuditEvent(
                action="workflow.invoked",
                actor=AuditActor(
                    type="user",
                    id=principal.user_id,
                    roles=sorted(str(r) for r in principal.roles),
                    client_app=principal.client_app,
                ),
                target_type="workflow",
                target_id=result.workflow,
                outcome="success" if result.status != "failed" else "failure",
                request_id=principal.request_id,
                details={
                    "status": result.status,
                    "steps": {k: v.status for k, v in result.steps.items()},
                    "duration_ms": result.duration_ms,
                },
            ),
        )
