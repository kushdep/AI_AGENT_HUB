"""Workflow spec validation and ``${...}`` templating."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from agent_hub.workflows.spec import WorkflowSpec
from agent_hub.workflows.templating import TemplateError, parse_condition, render, step_references

SCOPE = {
    "input": {"name": "x", "n": 2, "items": [{"lat": 1.5}]},
    "steps": {"a": {"status": "succeeded", "result": {"list": [10, 20]}, "error": None}},
}


def test_whole_reference_keeps_type() -> None:
    assert render("${input.n}", SCOPE) == 2
    assert render(" ${ input.items.0 } ", SCOPE) == {"lat": 1.5}
    assert render("${steps.a.result.list.1}", SCOPE) == 20


def test_reference_inside_text_is_interpolated() -> None:
    assert (
        render("hi ${input.name}, n=${input.n}, l=${steps.a.result.list}", SCOPE) == "hi x, n=2, l=[10, 20]"
    )


def test_render_walks_dicts_and_lists() -> None:
    assert render({"a": ["${input.n}", {"b": "${input.name}"}], "c": 5}, SCOPE) == {
        "a": [2, {"b": "x"}],
        "c": 5,
    }


@pytest.mark.parametrize(
    "template",
    ["${input.missing}", "${steps.a.result.list.9}", "${steps.zz.result}", "${secret.x}", "${item}"],
)
def test_missing_paths_raise(template: str) -> None:
    with pytest.raises(TemplateError):
        render(template, SCOPE)


SKIPPED = {**SCOPE, "steps": {**SCOPE["steps"], "s": {"status": "skipped", "result": None, "error": None}}}


def test_optional_reference_becomes_null() -> None:
    assert render("${steps.s.result.places?}", SKIPPED) is None
    assert render("${input.missing?}", SCOPE) is None
    assert render("${input.n?}", SCOPE) == 2
    assert render("n=${input.missing?}", SCOPE) == "n=null"
    assert render(["${steps.s.result.places?}", "${steps.a.result.list}"], SKIPPED) == [None, [10, 20]]
    with pytest.raises(TemplateError):
        render("${steps.s.result.places}", SKIPPED)
    with pytest.raises(TemplateError, match="unknown root"):
        render("${secret.x?}", SCOPE)


PARSED = {
    "steps": {
        "parse": {
            "status": "succeeded",
            "result": [
                {"id": "fil_a", "low": [{"n": 2}, {"n": 3}]},
                {"id": "fil_b", "low": []},
                {"low": [{"n": 1}]},
            ],
            "error": None,
        }
    }
}


def test_wildcard_maps_and_flattens_lists() -> None:
    assert render("${steps.parse.result.*.low}", PARSED) == [{"n": 2}, {"n": 3}, {"n": 1}]
    assert render("${steps.parse.result.*.low.*.n}", PARSED) == [2, 3, 1]
    assert render("${steps.parse.result.*.id?}", PARSED) == ["fil_a", "fil_b"]
    assert render("ids=${steps.parse.result.*.id?}", PARSED) == 'ids=["fil_a", "fil_b"]'
    assert step_references("${steps.parse.result.*.low}") == {"parse"}
    with pytest.raises(TemplateError, match="nothing at 'id'"):
        render("${steps.parse.result.*.id}", PARSED)
    with pytest.raises(TemplateError, match="needs a list"):
        render("${input.name.*}", SCOPE)


def test_fallback_takes_the_first_present_value() -> None:
    assert render("${steps.s.result.lat ?? input.n}", SKIPPED) == 2
    assert render("${input.name ?? input.n}", SCOPE) == "x"
    assert render("${input.a??input.b?}", SCOPE) is None
    with pytest.raises(TemplateError):
        render("${input.a ?? input.b}", SCOPE)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("${input.n}", True),
        ("${input.missing?}", False),
        ("${steps.s.result?}", False),
        ("x in ${input.flags}", True),
        ('"y" in ${input.flags}', False),
        ("'x' in ${input.flags}", True),
        ("2 in ${input.nums}", True),
        ("ab in ${input.name}", False),
        ("x in ${input.missing?}", False),
        ("${input.n} == 2", True),
        ("${input.name} == x", True),
        ('${input.name} == "y"', False),
        ("${input.missing?} == null", True),
        ("${input.flag} == true", True),
        ("${steps.s.status} != failed", True),
        ("${steps.s.status} == skipped", True),
    ],
)
def test_conditions(text: str, expected: bool) -> None:
    scope = {
        **SKIPPED,
        "input": {**SCOPE["input"], "flags": ["x"], "nums": [1, 2], "flag": True},
    }
    assert parse_condition(text).evaluate(scope) is expected


@pytest.mark.parametrize(
    "text", ["input.n", "${input.n} > 2", "x in y", "${input.a} and ${input.b}", "not ${input.n}"]
)
def test_unsupported_conditions_are_rejected(text: str) -> None:
    with pytest.raises(ValueError, match="unsupported condition"):
        parse_condition(text)


def test_in_needs_a_container() -> None:
    with pytest.raises(TemplateError, match="'in' needs"):
        parse_condition("x in ${input.n}").evaluate(SCOPE)


def test_step_references() -> None:
    assert step_references({"x": "${steps.a.result} and ${steps.b.result.y}", "y": ["${input.z}"]}) == {
        "a",
        "b",
    }


def make(steps: list[dict[str, Any]], **body: Any) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "apiVersion": "hub/v1",
            "kind": "Workflow",
            "metadata": {"name": "demo"},
            "spec": {"steps": steps, **body},
        }
    )


@pytest.mark.parametrize(
    ("steps", "body", "message"),
    [
        ([{"id": "a"}], {}, "exactly one of tool, agent or llm"),
        ([{"id": "a", "tool": "t", "agent": "x"}], {}, "exactly one of tool, agent or llm"),
        ([{"id": "a", "agent": "x"}], {}, "agent steps take message"),
        ([{"id": "a", "tool": "t", "message": "m"}], {}, "tool steps take args"),
        (
            [{"id": "a", "tool": "t", "depends_on": ["b"]}, {"id": "b", "tool": "t", "depends_on": ["a"]}],
            {},
            "acyclic",
        ),
        ([{"id": "a", "tool": "t"}, {"id": "a", "tool": "t"}], {}, "unique"),
        (
            [{"id": "a", "tool": "t"}, {"id": "b", "tool": "t", "args": {"x": "${steps.a.result}"}}],
            {},
            "depends_on chain",
        ),
        ([{"id": "a", "tool": "t", "args": {"x": "${item}"}}], {}, "for_each"),
        ([{"id": "a", "tool": "t"}], {"output": "${steps.zz.result}"}, "unknown steps"),
        ([{"id": "a", "tool": "t"}], {"input": {"type": "nope"}}, "JSON Schema"),
        ([{"id": "a", "tool": "t", "if": "${input.x} > 1"}], {}, "unsupported condition"),
        (
            [{"id": "a", "tool": "t"}, {"id": "b", "tool": "t", "if": "${steps.a.status} == failed"}],
            {},
            "depends_on chain",
        ),
        (
            [
                {"id": "a", "tool": "t"},
                {"id": "b", "tool": "t", "args": {"x": "${input.y ?? steps.a.result}"}},
            ],
            {},
            "depends_on chain",
        ),
        ([{"id": "a", "tool": "t", "for_each": "${input.l}", "if": "${item}"}], {}, "for_each"),
    ],
)
def test_invalid_specs_are_rejected(steps: list[dict[str, Any]], body: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        make(steps, **body)


def test_transitive_dependencies_may_be_referenced() -> None:
    spec = make(
        [
            {"id": "a", "tool": "t"},
            {"id": "b", "tool": "t", "depends_on": ["a"]},
            {"id": "c", "tool": "t", "depends_on": ["b"], "args": {"x": "${steps.a.result}"}},
        ]
    )
    assert spec.summary()["steps"][2] == {"id": "c", "kind": "tool", "target": "t", "depends_on": ["b"]}


def test_if_is_kept_under_its_yaml_name() -> None:
    spec = make([{"id": "a", "tool": "t", "if": "x in ${input.l}", "timeout_s": 30}])
    assert spec.spec.steps[0].if_ == "x in ${input.l}"
    assert spec.summary()["steps"][0]["if"] == "x in ${input.l}"
    dumped = spec.spec.model_dump(mode="json", exclude_none=True)["steps"][0]
    assert dumped["if"] == "x in ${input.l}" and "if_" not in dumped and dumped["timeout_s"] == 30
