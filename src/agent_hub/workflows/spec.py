"""Direct workflow specs (``kind: Workflow``): a DAG of tool and agent steps run in one request."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from agent_hub.common.specs import validate_task_dag
from agent_hub.workflows.templating import Condition, parse_condition, references, step_references


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LlmSpec(_Strict):
    """One model call in the API process: prompt + optional text files and images -> text or typed JSON."""

    agent: str = Field(
        min_length=1, max_length=200, description="Agent whose LLM key, budget and aliases apply"
    )
    model: str = Field(default="fast", min_length=1, max_length=64, description="Model alias")
    system: str | None = Field(default=None, max_length=20000)
    prompt: str = Field(min_length=1, max_length=50000)
    documents: list[str] | str = Field(
        default_factory=list, description="Text file IDs appended to the prompt"
    )
    images: list[str] | str = Field(default_factory=list, description="Image file IDs sent to a vision model")
    output_schema: dict[str, Any] | None = Field(default=None, description="JSON Schema of the typed result")
    max_input_chars: int = Field(default=120_000, ge=1000, le=1_000_000)
    max_tokens: int | None = Field(
        default=None,
        ge=64,
        le=32000,
        description="Answer limit in tokens; default: the agent's max_output_tokens. A short limit ends a "
        "repeating answer early instead of at the per-call time limit.",
    )
    omit_nulls: bool = Field(
        default=False,
        description="The model may leave out output_schema fields it has no value for (they read as null), "
        "instead of writing every field; a shorter answer for schemas with many empty fields.",
    )

    @model_validator(mode="after")
    def check_schema(self) -> LlmSpec:
        if self.output_schema is not None:
            if self.output_schema.get("type") != "object" or not self.output_schema.get("properties"):
                raise ValueError("llm.output_schema must be an object schema with properties")
            try:
                Draft202012Validator.check_schema(self.output_schema)
            except SchemaError as exc:
                raise ValueError(f"llm.output_schema is not a valid JSON Schema: {exc.message}") from exc
        return self


class StepSpec(_Strict):
    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    tool: str | None = Field(default=None, min_length=1, max_length=200)
    agent: str | None = Field(default=None, min_length=1, max_length=200)
    llm: LlmSpec | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    version: int | None = Field(default=None, ge=1)
    confirm: bool = False
    message: str | None = Field(default=None, min_length=1, max_length=10000)
    depends_on: list[str] = Field(default_factory=list, max_length=32)
    when: Literal["always", "all_succeeded", "any_failed"] = "all_succeeded"
    if_: str | None = Field(
        default=None,
        alias="if",
        max_length=500,
        description="Skip the step when false: '${ref}', '<value> in ${ref}' or '${ref} == <value>'. "
        "A step skipped this way does not block all_succeeded dependents.",
    )
    for_each: str | None = Field(default=None, max_length=500)
    on_item_error: Literal["fail", "continue"] = Field(
        default="fail",
        description="for_each only. fail: one failed item fails the step. continue: the step succeeds and a "
        "failed item's result is null (its error stays in items).",
    )
    timeout_s: int | None = Field(
        default=None,
        ge=1,
        le=900,
        description="Step limit in seconds. When the step runs, the workflow may also run this long "
        "from its start, even past the workflow timeout_s.",
    )

    @field_validator("if_")
    @classmethod
    def check_condition(cls, value: str | None) -> str | None:
        if value is not None:
            parse_condition(value)
        return value

    @property
    def condition(self) -> Condition | None:
        return parse_condition(self.if_) if self.if_ is not None else None

    @model_validator(mode="after")
    def one_kind(self) -> StepSpec:
        if sum(x is not None for x in (self.tool, self.agent, self.llm)) != 1:
            raise ValueError(f"step {self.id}: set exactly one of tool, agent or llm")
        if self.llm is not None and (self.message is not None or self.args or self.version or self.confirm):
            raise ValueError(f"step {self.id}: llm steps take only the llm block")
        if self.agent is not None and (self.message is None or self.args or self.version or self.confirm):
            raise ValueError(f"step {self.id}: agent steps take message only (no args, version or confirm)")
        if self.tool is not None and self.message is not None:
            raise ValueError(f"step {self.id}: tool steps take args, not message")
        if self.on_item_error != "fail" and self.for_each is None:
            raise ValueError(f"step {self.id}: on_item_error needs for_each")
        return self

    @property
    def kind(self) -> Literal["tool", "agent", "llm"]:
        return "tool" if self.tool is not None else "agent" if self.agent is not None else "llm"

    @property
    def target(self) -> str:
        return self.tool or self.agent or f"llm:{self.llm.model if self.llm else ''}"

    def templates(self) -> list[Any]:
        llm = self.llm
        llm_parts = [llm.system, llm.prompt, llm.documents, llm.images] if llm is not None else []
        return [self.args, self.message, self.for_each, self.if_, *llm_parts]


class WorkflowMetadata(_Strict):
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{1,62}$")
    title: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=2000)
    tags: list[str] = Field(default_factory=list, max_length=16)


class WorkflowBody(_Strict):
    input: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    steps: list[StepSpec] = Field(min_length=1, max_length=32)
    output: Any = None
    timeout_s: int = Field(default=60, ge=1, le=900)
    max_parallel: int = Field(default=4, ge=1, le=16)
    max_items: int = Field(default=50, ge=1, le=200)

    @model_validator(mode="after")
    def check(self) -> WorkflowBody:
        try:
            Draft202012Validator.check_schema(self.input)
        except SchemaError as exc:
            raise ValueError(f"input is not a valid JSON Schema: {exc.message}") from exc
        validate_task_dag(self.steps)
        by_id = {s.id: s for s in self.steps}
        for step in self.steps:
            upstream = ancestors(step.id, by_id)
            for template in step.templates():
                for ref in step_references(template):
                    if ref not in upstream:
                        raise ValueError(
                            f"step {step.id}: ${{steps.{ref}...}} must name a step in its depends_on chain"
                        )
            per_item = [step.for_each, step.if_] if step.for_each is not None else step.templates()
            if any(p.split(".")[0] in ("item", "index") for p in references(per_item)):
                raise ValueError(
                    f"step {step.id}: ${{item}} and ${{index}} are only available in for_each steps"
                )
        unknown = step_references(self.output) - by_id.keys()
        if unknown:
            raise ValueError(f"output references unknown steps: {sorted(unknown)}")
        return self


def ancestors(step_id: str, by_id: Mapping[str, StepSpec]) -> set[str]:
    seen: set[str] = set()
    stack = list(by_id[step_id].depends_on)
    while stack:
        current = stack.pop()
        if current not in seen:
            seen.add(current)
            stack.extend(by_id[current].depends_on)
    return seen


class WorkflowSpec(_Strict):
    apiVersion: Literal["hub/v1"]
    kind: Literal["Workflow"]
    metadata: WorkflowMetadata
    spec: WorkflowBody

    @property
    def name(self) -> str:
        return self.metadata.name

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.metadata.name,
            "title": self.metadata.title,
            "description": self.metadata.description,
            "tags": self.metadata.tags,
            "input_schema": self.spec.input,
            "steps": [
                {
                    "id": s.id,
                    "kind": s.kind,
                    "target": s.target,
                    "depends_on": s.depends_on,
                    **({"if": s.if_} if s.if_ is not None else {}),
                }
                for s in self.spec.steps
            ],
        }


def load_workflows(directory: Path) -> dict[str, WorkflowSpec]:
    """Every ``*.yaml`` in ``directory``; a bad file fails startup with its path in the message."""
    found: dict[str, WorkflowSpec] = {}
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob("*.yaml")):
        try:
            spec = WorkflowSpec.model_validate(yaml.safe_load(path.read_text()))
        except (ValidationError, yaml.YAMLError) as exc:
            raise ValueError(f"invalid workflow {path}: {exc}") from exc
        if spec.name in found:
            raise ValueError(f"duplicate workflow name {spec.name!r} in {path}")
        found[spec.name] = spec
    return found
