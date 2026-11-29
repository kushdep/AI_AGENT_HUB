"""Direct workflow runner: DAG waves, conditions, for_each, approvals, idempotency, timeouts, agent steps."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_hub.audit.models import NullAudit
from agent_hub.common.errors import NotFound, ToolForbidden, ValidationError
from agent_hub.llm.client import ModelBadRequest
from agent_hub.policy.models import PolicySubject
from agent_hub.tools.direct import InvokeRequest
from agent_hub.tools.gateway import ToolCallResult
from agent_hub.workflows.llm import LlmAnswer, LlmRequest
from agent_hub.workflows.runner import WorkflowRunner
from agent_hub.workflows.spec import WorkflowSpec, load_workflows
from fakes import principal

ROOT = Path(__file__).resolve().parents[3]


def workflow(steps: list[dict[str, Any]], **body: Any) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "apiVersion": "hub/v1",
            "kind": "Workflow",
            "metadata": {"name": "demo"},
            "spec": {"steps": steps, **body},
        }
    )


class FakeTools:
    """Echoes args; ``fail`` / ``approve`` / ``deny`` / ``slow`` tool names change the outcome."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.active = 0
        self.peak = 0
        self.polls: dict[str, int] = {}

    async def get_call(self, subject: PolicySubject, tool_call_id: str, *, is_admin: bool) -> Any:
        """``long`` calls report running twice, then succeed."""
        self.polls[tool_call_id] -= 1
        done = self.polls[tool_call_id] <= 0
        return SimpleNamespace(
            id=tool_call_id,
            status="succeeded" if done else "running",
            result={"long": True} if done else None,
            result_ref=None,
            error=None,
            duration_ms=5,
            approval_id=None,
        )

    async def invoke(
        self,
        subject: PolicySubject,
        name: str,
        request: InvokeRequest,
        *,
        idempotency_key: str | None,
        request_id: str | None,
    ) -> ToolCallResult:
        self.calls.append((name, request.args, idempotency_key))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0.01)
            if name == "slow":
                await asyncio.sleep(5)
            if name == "deny":
                raise ToolForbidden("No grant.")
            tcl = f"tcl_{len(self.calls)}"
            if name == "fail":
                return ToolCallResult.model_validate(
                    {"tool_call_id": tcl, "status": "failed", "error": {"code": "BOOM", "message": "boom"}}
                )
            if name == "approve":
                return ToolCallResult(tool_call_id=tcl, status="pending_approval", approval_id="apr_1")
            if name == "long":
                self.polls[tcl] = 2
                return ToolCallResult(tool_call_id=tcl, status="running")
            return ToolCallResult(tool_call_id=tcl, status="succeeded", result={"echo": request.args})
        finally:
            self.active -= 1


def runner(spec: WorkflowSpec, tools: FakeTools | None = None, **kw: Any) -> WorkflowRunner:
    return WorkflowRunner({spec.name: spec}, tools=tools or FakeTools(), audit=NullAudit(), **kw)


async def test_passes_results_between_steps_and_keeps_types() -> None:
    spec = workflow(
        [
            {"id": "a", "tool": "echo", "args": {"n": "${input.n}"}},
            {"id": "b", "tool": "echo", "depends_on": ["a"], "args": {"got": "${steps.a.result.echo.n}"}},
            {
                "id": "c",
                "tool": "echo",
                "depends_on": ["b"],
                "args": {"text": "n=${steps.b.result.echo.got}!"},
            },
        ],
        output={"n": "${steps.b.result.echo.got}", "text": "${steps.c.result.echo.text}"},
    )
    result = await runner(spec).invoke(principal(), "demo", {"n": 3}, idempotency_key=None)
    assert result.status == "succeeded"
    assert result.output == {"n": 3, "text": "n=3!"}
    assert [s.status for s in result.steps.values()] == ["succeeded"] * 3


async def test_independent_steps_run_in_parallel_up_to_max_parallel() -> None:
    tools = FakeTools()
    spec = workflow([{"id": f"s{i}", "tool": "echo"} for i in range(6)], max_parallel=3)
    result = await runner(spec, tools).invoke(principal(), "demo", {}, idempotency_key=None)
    assert result.status == "succeeded"
    assert tools.peak == 3


async def test_failure_skips_dependents_and_runs_fallback() -> None:
    spec = workflow(
        [
            {"id": "a", "tool": "fail"},
            {"id": "b", "tool": "echo", "depends_on": ["a"]},
            {"id": "fallback", "tool": "echo", "depends_on": ["a"], "when": "any_failed"},
            {"id": "always", "tool": "echo", "depends_on": ["b"], "when": "always"},
        ]
    )
    result = await runner(spec).invoke(principal(), "demo", {}, idempotency_key=None)
    statuses = {k: v.status for k, v in result.steps.items()}
    assert statuses == {"a": "failed", "b": "skipped", "fallback": "succeeded", "always": "succeeded"}
    assert result.status == "failed"
    assert result.steps["a"].error and result.steps["a"].error["code"] == "BOOM"


async def test_policy_errors_become_step_failures() -> None:
    spec = workflow([{"id": "a", "tool": "deny"}])
    result = await runner(spec).invoke(principal(), "demo", {}, idempotency_key=None)
    assert result.status == "failed"
    assert result.steps["a"].error == {"code": "TOOL_FORBIDDEN", "message": "No grant."}


async def test_for_each_runs_per_item_with_item_and_index() -> None:
    tools = FakeTools()
    spec = workflow(
        [{"id": "each", "tool": "echo", "for_each": "${input.names}", "args": {"q": "${index}:${item}"}}],
        output="${steps.each.result}",
    )
    result = await runner(spec, tools).invoke(
        principal(), "demo", {"names": ["x", "y"]}, idempotency_key="k1"
    )
    assert result.output == [{"echo": {"q": "0:x"}}, {"echo": {"q": "1:y"}}]
    assert sorted(c[2] or "" for c in tools.calls) == ["wf:demo:k1:each:0", "wf:demo:k1:each:1"]


async def test_for_each_needs_a_list_within_the_limit() -> None:
    spec = workflow([{"id": "each", "tool": "echo", "for_each": "${input.names}"}], max_items=1)
    r = runner(spec)
    assert (await r.invoke(principal(), "demo", {"names": "x"}, idempotency_key=None)).status == "failed"
    many = await r.invoke(principal(), "demo", {"names": [1, 2]}, idempotency_key=None)
    assert many.steps["each"].error and many.steps["each"].error["code"] == "TOO_MANY_ITEMS"


async def test_pending_approval_stops_the_workflow() -> None:
    spec = workflow([{"id": "a", "tool": "approve"}, {"id": "b", "tool": "echo", "depends_on": ["a"]}])
    result = await runner(spec).invoke(principal(), "demo", {}, idempotency_key=None)
    assert result.status == "waiting_approval"
    assert result.steps["a"].approval_id == "apr_1"
    assert result.steps["b"].status == "not_run"


async def test_idempotency_key_is_derived_per_step() -> None:
    tools = FakeTools()
    spec = workflow([{"id": "a", "tool": "echo"}])
    await runner(spec, tools).invoke(principal(), "demo", {}, idempotency_key="abc")
    await runner(spec, tools).invoke(principal(), "demo", {}, idempotency_key=None)
    assert [c[2] for c in tools.calls] == ["wf:demo:abc:a", None]


async def test_timeout_fails_the_workflow() -> None:
    spec = workflow(
        [{"id": "a", "tool": "slow"}, {"id": "b", "tool": "echo", "depends_on": ["a"]}], timeout_s=1
    )
    result = await runner(spec).invoke(principal(), "demo", {}, idempotency_key=None)
    assert result.status == "failed"
    assert result.error and result.error["code"] == "WORKFLOW_TIMEOUT"
    assert {s.status for s in result.steps.values()} == {"not_run"}


async def test_input_is_validated_and_defaults_applied() -> None:
    spec = workflow(
        [{"id": "a", "tool": "echo", "args": {"r": "${input.radius}"}}],
        input={
            "type": "object",
            "required": ["place"],
            "properties": {"place": {"type": "string"}, "radius": {"type": "number", "default": 10}},
        },
        output="${steps.a.result.echo.r}",
    )
    r = runner(spec)
    with pytest.raises(ValidationError):
        await r.invoke(principal(), "demo", {"radius": 1}, idempotency_key=None)
    assert (await r.invoke(principal(), "demo", {"place": "x"}, idempotency_key=None)).output == 10


async def test_unresolvable_output_fails() -> None:
    spec = workflow([{"id": "a", "tool": "echo"}], output="${steps.a.result.missing}")
    result = await runner(spec).invoke(principal(), "demo", {}, idempotency_key=None)
    assert result.status == "failed"
    assert result.error and result.error["code"] == "OUTPUT_UNRESOLVED"


async def test_unknown_workflow_is_not_found() -> None:
    with pytest.raises(NotFound):
        await runner(workflow([{"id": "a", "tool": "echo"}])).invoke(
            principal(), "nope", {}, idempotency_key=None
        )


async def test_invocation_is_audited() -> None:
    audit = NullAudit()
    spec = workflow([{"id": "a", "tool": "echo"}])
    await WorkflowRunner({"demo": spec}, tools=FakeTools(), audit=audit).invoke(
        principal(), "demo", {}, idempotency_key=None
    )
    [(_, event)] = audit.events
    assert event.action == "workflow.invoked" and event.target_id == "demo"
    assert event.details["steps"] == {"a": "succeeded"}


class FakeJobs:
    def __init__(self, final: str = "succeeded") -> None:
        self.final = final
        self.runs: dict[str, SimpleNamespace] = {}
        self.inputs: list[dict[str, Any]] = []

    async def create_job(self, p: Any, *, agent_id: str, input: dict[str, Any], **_: Any) -> Any:
        self.inputs.append(input)
        run = SimpleNamespace(id=f"run_{len(self.runs)}", status="queued", output=None, error=None)
        self.runs[run.id] = run
        return SimpleNamespace(run=run)

    async def get(self, tenant_id: str, run_id: str) -> Any:
        run = self.runs[run_id]
        run.status = self.final
        run.output = {"message": "done"} if self.final == "succeeded" else None
        return run


async def test_agent_step_waits_for_the_run() -> None:
    jobs = FakeJobs()
    spec = workflow(
        [
            {"id": "a", "tool": "echo", "args": {"x": 1}},
            {
                "id": "ask",
                "agent": "platform:general-assistant",
                "depends_on": ["a"],
                "message": "${steps.a.result}",
            },
        ],
        output="${steps.ask.result.message}",
    )
    r = runner(spec, runs=jobs, run_store=jobs, poll_s=0)
    result = await r.invoke(principal(), "demo", {}, idempotency_key=None)
    assert result.status == "succeeded" and result.output == "done"
    assert result.steps["ask"].run_id == "run_0"
    assert jobs.inputs == [{"message": '{"echo": {"x": 1}}'}]


async def test_failed_agent_run_fails_the_step() -> None:
    jobs = FakeJobs(final="failed")
    spec = workflow([{"id": "ask", "agent": "platform:general-assistant", "message": "hi"}])
    result = await runner(spec, runs=jobs, run_store=jobs, poll_s=0).invoke(
        principal(), "demo", {}, idempotency_key=None
    )
    assert result.status == "failed"
    assert result.steps["ask"].error and result.steps["ask"].error["code"] == "RUN_FAILED"


async def test_agent_step_without_run_manager_fails_cleanly() -> None:
    spec = workflow([{"id": "ask", "agent": "platform:general-assistant", "message": "hi"}])
    result = await runner(spec).invoke(principal(), "demo", {}, idempotency_key=None)
    assert result.steps["ask"].error and result.steps["ask"].error["code"] == "DEPENDENCY_UNAVAILABLE"


def test_shipped_workflows_load() -> None:
    found = load_workflows(ROOT / "config" / "workflows")
    assert {
        "landmark-distance",
        "hospital-shortlist",
        "hospital-finder",
        "document-fields",
    } <= found.keys()


async def test_if_skips_step_without_blocking_all_succeeded_dependents() -> None:
    tools = FakeTools()
    spec = workflow(
        [
            {"id": "a", "tool": "echo", "if": "go in ${input.flags}"},
            {
                "id": "b",
                "tool": "echo",
                "depends_on": ["a"],
                "args": {"from_a": "${steps.a.result.echo?}", "n": "${input.n}"},
            },
            {"id": "c", "tool": "echo", "if": "${input.n} == 0", "args": {"x": 1}},
        ],
        output={"b": "${steps.b.result.echo}", "c": "${steps.c.result?}"},
    )
    result = await runner(spec, tools).invoke(
        principal(), "demo", {"flags": ["stop"], "n": 2}, idempotency_key=None
    )
    assert result.status == "succeeded"
    assert result.steps["a"].status == "skipped" and result.steps["a"].skip_reason == "condition"
    assert result.steps["b"].status == "succeeded" and result.steps["c"].status == "skipped"
    assert result.output == {"b": {"from_a": None, "n": 2}, "c": None}
    assert [c[0] for c in tools.calls] == ["echo"]


async def test_if_truthy_and_equality_run_when_true() -> None:
    tools = FakeTools()
    spec = workflow(
        [
            {"id": "flag", "tool": "echo", "if": "${input.on}", "args": {"ok": True}},
            {"id": "eq", "tool": "echo", "if": '${input.mode} == "fast"', "args": {"mode": "fast"}},
        ]
    )
    result = await runner(spec, tools).invoke(
        principal(), "demo", {"on": True, "mode": "fast"}, idempotency_key=None
    )
    assert result.status == "succeeded"
    assert {s.status for s in result.steps.values()} == {"succeeded"}
    assert len(tools.calls) == 2


async def test_long_tool_calls_are_polled_until_done() -> None:
    tools = FakeTools()
    spec = workflow([{"id": "ocr", "tool": "long"}], output="${steps.ocr.result}")
    result = await runner(spec, tools, poll_s=0).invoke(principal(), "demo", {}, idempotency_key=None)
    assert result.status == "succeeded" and result.output == {"long": True}


class FakeLlm:
    def __init__(self, answer: Any = "text", error: Exception | None = None) -> None:
        self.answer = answer
        self.error = error
        self.requests: list[LlmRequest] = []

    async def call(self, principal: Any, request: LlmRequest) -> LlmAnswer:
        self.requests.append(request)
        if self.error:
            raise self.error
        return LlmAnswer(result=self.answer, usage={"input_tokens": 10, "output_tokens": 2})


class Files:
    def __init__(self, items: dict[str, bytes]) -> None:
        self.items = items

    async def get(self, tenant_id: str, file_id: str) -> Any:
        return SimpleNamespace(content_type="image/png") if file_id in self.items else None

    async def read(self, tenant_id: str, file_id: str, *, max_bytes: int | None = None) -> bytes | None:
        return self.items.get(file_id)


SCHEMA = {"type": "object", "properties": {"invoice_number": {"type": "string"}}}


async def test_llm_step_reads_documents_and_images_and_returns_typed_fields() -> None:
    llm = FakeLlm(answer={"invoice_number": "INV-42"})
    files = Files({"txt1": b"Invoice No INV-42", "img1": b"\x89PNG"})
    spec = workflow(
        [
            {"id": "a", "tool": "echo", "args": {"doc": "txt1"}},
            {
                "id": "fields",
                "depends_on": ["a"],
                "llm": {
                    "agent": "platform:document-extractor",
                    "system": "Extract.",
                    "prompt": "Hints: ${input.hint}",
                    "documents": ["${steps.a.result.echo.doc}", "${input.nothing}"],
                    "images": "img1",
                    "output_schema": SCHEMA,
                },
            },
        ],
        output="${steps.fields.result}",
    )
    result = await runner(spec, llm=llm, files=files).invoke(
        principal(), "demo", {"hint": "be exact", "nothing": None}, idempotency_key=None
    )
    assert result.status == "succeeded" and result.output == {"invoice_number": "INV-42"}
    [request] = llm.requests
    assert request.prompt == "Hints: be exact\n\nInvoice No INV-42"
    assert request.system == "Extract." and request.output_schema == SCHEMA
    assert request.images == ["data:image/png;base64,iVBORw=="]
    assert result.steps["fields"].usage == {"input_tokens": 10, "output_tokens": 2, "input_truncated": False}


async def test_llm_step_for_each_over_empty_list_makes_no_calls() -> None:
    llm = FakeLlm()
    spec = workflow(
        [
            {
                "id": "vision",
                "for_each": "${input.pages}",
                "llm": {"agent": "a", "prompt": "page ${item.n}", "images": ["${item.image_file_id}"]},
            }
        ],
        output="${steps.vision.result}",
    )
    result = await runner(spec, llm=llm, files=Files({})).invoke(
        principal(), "demo", {"pages": []}, idempotency_key=None
    )
    assert result.status == "succeeded" and result.output == [] and llm.requests == []


async def test_llm_step_truncates_input_and_reports_it() -> None:
    llm = FakeLlm()
    spec = workflow([{"id": "s", "llm": {"agent": "a", "prompt": "${input.text}", "max_input_chars": 1000}}])
    result = await runner(spec, llm=llm).invoke(
        principal(), "demo", {"text": "x" * 5000}, idempotency_key=None
    )
    assert len(llm.requests[0].prompt) == 1000
    assert result.steps["s"].usage and result.steps["s"].usage["input_truncated"] is True


async def test_llm_step_failures() -> None:
    spec = workflow([{"id": "s", "llm": {"agent": "a", "prompt": "p", "documents": ["missing"]}}])
    no_llm = await runner(spec).invoke(principal(), "demo", {}, idempotency_key=None)
    assert no_llm.steps["s"].error and no_llm.steps["s"].error["code"] == "DEPENDENCY_UNAVAILABLE"
    missing = await runner(spec, llm=FakeLlm(), files=Files({})).invoke(
        principal(), "demo", {}, idempotency_key=None
    )
    assert missing.steps["s"].error and missing.steps["s"].error["code"] == "FILE_NOT_FOUND"
    broken = FakeLlm(error=ModelBadRequest("Model rejected the request."))
    spec2 = workflow([{"id": "s", "llm": {"agent": "a", "prompt": "p"}}])
    failed = await runner(spec2, llm=broken).invoke(principal(), "demo", {}, idempotency_key=None)
    assert failed.status == "failed" and failed.steps["s"].error["code"] == "MODEL_BAD_REQUEST"  # type: ignore[index]


OSM_PLACE = {
    "hospital_name": "OSM Care",
    "lat": 28.45,
    "lon": 77.05,
    "distance_km": 1.2,
    "source_urls": ["https://www.openstreetmap.org/node/1"],
    "inclusion_reason": "OpenStreetMap amenity=hospital",
}
WEB_PLACE = {
    "hospital_name": "Web Care",
    "lat": 28.448,
    "lon": 77.042,
    "phone": "+91 1",
    "source_urls": ["https://web.example/h"],
    "inclusion_reason": "web research",
}


class FinderTools(FakeTools):
    """Returns shaped geo / hospital payloads; other tools fall through to FakeTools."""

    async def invoke(
        self,
        subject: PolicySubject,
        name: str,
        request: InvokeRequest,
        *,
        idempotency_key: str | None,
        request_id: str | None,
    ) -> ToolCallResult:
        if name not in {"geo.geocode", "geo.nearby_places", "hospital.filter_shortlist"}:
            return await super().invoke(
                subject, name, request, idempotency_key=idempotency_key, request_id=request_id
            )
        self.calls.append((name, request.args, idempotency_key))
        tcl = f"tcl_{len(self.calls)}"
        if name == "geo.geocode":
            return ToolCallResult(
                tool_call_id=tcl,
                status="succeeded",
                result={
                    "query": request.args["query"],
                    "results": [
                        {
                            "display_name": "Mudit Square, Sector 32, Gurugram",
                            "lat": 28.4429,
                            "lon": 77.0403,
                        }
                    ],
                    "provider": "nominatim",
                },
            )
        if name == "geo.nearby_places":
            return ToolCallResult(
                tool_call_id=tcl,
                status="succeeded",
                result={
                    "places": [OSM_PLACE],
                    "count": 1,
                    "truncated": False,
                    "provider_used": "osm",
                    "fallback_used": False,
                },
            )
        from agent_hub.tools.context import ToolExecContext
        from agent_hub.tools.native.builtin import hospital_tools

        out = await hospital_tools.filter_hospital_shortlist(
            hospital_tools.FilterArgs.model_validate(request.args),
            ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id=tcl, deadline=1e18),
        )
        return ToolCallResult(tool_call_id=tcl, status="succeeded", result=out.model_dump(mode="json"))


def _finder() -> WorkflowSpec:
    return load_workflows(ROOT / "config" / "workflows")["hospital-finder"]


async def test_hospital_finder_osm_only_with_lat_lon() -> None:
    tools = FinderTools()
    result = await WorkflowRunner({"hospital-finder": _finder()}, tools=tools, audit=NullAudit()).invoke(
        principal(),
        "hospital-finder",
        {"lat": 28.4429, "lon": 77.0403, "sources": ["osm"], "radius_km": 10},
        idempotency_key=None,
    )
    assert result.status == "succeeded"
    assert result.steps["locate"].status == "skipped"
    assert result.steps["osm"].status == "succeeded"
    assert result.steps["web"].status == "skipped" and result.steps["structure"].status == "skipped"
    assert result.steps["shortlist"].status == "succeeded"
    assert [c[0] for c in tools.calls] == ["geo.nearby_places", "hospital.filter_shortlist"]
    assert [p["hospital_name"] for p in result.output["eligible"]] == ["OSM Care"]
    assert result.output["coverage"]["sources"] == {"places": "skipped", "osm": "succeeded", "web": "skipped"}
    shortlist_args = tools.calls[1][1]
    assert shortlist_args["candidate_sets"] == [None, [OSM_PLACE], None]
    assert shortlist_args["landmark_lat"] == 28.4429
    assert tools.calls[0][1]["provider"] == "osm"


async def test_hospital_finder_osm_and_web_merges_candidates() -> None:
    tools = FinderTools()
    jobs = FakeJobs()
    llm = FakeLlm(answer={"candidates": [WEB_PLACE]})
    result = await WorkflowRunner(
        {"hospital-finder": _finder()},
        tools=tools,
        audit=NullAudit(),
        runs=jobs,
        run_store=jobs,
        llm=llm,
        poll_s=0,
    ).invoke(
        principal(),
        "hospital-finder",
        {
            "landmark": "Mudit Square Sector 32 Gurugram",
            "sources": ["osm", "web"],
            "specialty": "cardiology",
        },
        idempotency_key=None,
    )
    assert result.status == "succeeded"
    assert {k: v.status for k, v in result.steps.items()} == {
        "locate": "succeeded",
        "places": "skipped",
        "osm": "succeeded",
        "web": "succeeded",
        "structure": "succeeded",
        "shortlist": "succeeded",
    }
    assert [c[0] for c in tools.calls] == [
        "geo.geocode",
        "geo.nearby_places",
        "hospital.filter_shortlist",
    ]
    names = {p["hospital_name"] for p in result.output["eligible"]}
    assert names == {"OSM Care", "Web Care"}
    assert "cardiology" in jobs.inputs[0]["message"]
    assert llm.requests and "done" in llm.requests[0].prompt
    assert tools.calls[2][1]["candidate_sets"] == [None, [OSM_PLACE], [WEB_PLACE]]


async def test_hospital_finder_defaults_to_places_and_reports_provider() -> None:
    tools = FinderTools()
    result = await WorkflowRunner({"hospital-finder": _finder()}, tools=tools, audit=NullAudit()).invoke(
        principal(),
        "hospital-finder",
        {"lat": 28.4429, "lon": 77.0403, "specialty": "cardiology", "provider": "google"},
        idempotency_key=None,
    )
    assert result.status == "succeeded"
    assert result.steps["places"].status == "succeeded"
    assert result.steps["osm"].status == "skipped"
    assert tools.calls[0][1]["query"] == "cardiology"
    assert tools.calls[0][1]["provider"] == "google"
    assert result.output["coverage"]["provider_used"] == "osm"
    assert result.output["coverage"]["fallback_used"] is False
    assert tools.calls[1][1]["candidate_sets"] == [[OSM_PLACE], None, None]


class FailsOnBad(FakeTools):
    """An item whose ``q`` is "bad" fails."""

    async def invoke(self, subject: PolicySubject, name: str, request: InvokeRequest, **kw: Any) -> Any:
        if request.args.get("q") == "bad":
            return await super().invoke(subject, "fail", request, **kw)
        return await super().invoke(subject, name, request, **kw)


async def test_on_item_error_continue_keeps_the_other_items() -> None:
    spec = workflow(
        [
            {
                "id": "each",
                "tool": "echo",
                "for_each": "${input.names}",
                "args": {"q": "${item}"},
                "on_item_error": "continue",
            },
            {"id": "after", "tool": "echo", "depends_on": ["each"], "args": {"got": "${steps.each.result}"}},
        ],
        output="${steps.after.result}",
    )
    names = {"names": ["ok", "bad"]}
    result = await runner(spec, FailsOnBad()).invoke(principal(), "demo", names, idempotency_key=None)
    assert result.status == "succeeded", result.view()
    each = result.steps["each"]
    assert each.status == "succeeded" and each.result == [{"echo": {"q": "ok"}}, None]
    assert each.items and [i.status for i in each.items] == ["succeeded", "failed"]
    assert result.output == {"echo": {"got": [{"echo": {"q": "ok"}}, None]}}
    # The default still fails the step on one failed item.
    strict = workflow(
        [{"id": "each", "tool": "echo", "for_each": "${input.names}", "args": {"q": "${item}"}}]
    )
    failed = await runner(strict, FailsOnBad()).invoke(principal(), "demo", names, idempotency_key=None)
    assert failed.steps["each"].status == "failed"


def test_on_item_error_needs_for_each() -> None:
    with pytest.raises(Exception, match="on_item_error needs for_each"):
        workflow([{"id": "a", "tool": "echo", "on_item_error": "continue"}])


async def test_llm_step_passes_its_answer_limit() -> None:
    llm = FakeLlm()
    spec = workflow(
        [{"id": "s", "llm": {"agent": "a", "prompt": "hi", "max_tokens": 1500, "omit_nulls": True}}]
    )
    result = await runner(spec, llm=llm).invoke(principal(), "demo", {}, idempotency_key=None)
    assert result.status == "succeeded" and llm.requests[0].max_tokens == 1500 and llm.requests[0].omit_nulls
