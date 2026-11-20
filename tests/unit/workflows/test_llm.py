"""``llm:`` step model calls: JSON Schema to Pydantic, agent identity, structured vs text, images."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from agent_hub.common.errors import NotFound
from agent_hub.workflows.llm import LlmRequest, ModelLlmCaller, schema_model
from fakes import agent_spec, principal

SCHEMA = {
    "type": "object",
    "properties": {
        "invoice_number": {"type": "string"},
        "total": {"type": "number"},
        "status": {"enum": ["paid", "due"]},
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "qty": {"type": "integer"}},
            },
        },
    },
}


def test_schema_model_fields_are_required_and_nullable() -> None:
    model = schema_model(SCHEMA)
    value = model(invoice_number=None, total=12.5, status="due", lines=[{"name": "pen", "qty": 2}])
    assert value.model_dump() == {
        "invoice_number": None,
        "total": 12.5,
        "status": "due",
        "lines": [{"name": "pen", "qty": 2}],
    }
    with pytest.raises(PydanticValidationError):
        model(total=1, status="due", lines=[])  # every key must be present (null when absent)
    with pytest.raises(PydanticValidationError):
        model(invoice_number="x", total=1, status="other", lines=[])
    with pytest.raises(PydanticValidationError):
        model(invoice_number="x", total=1, status="due", lines=[], extra=1)


class Agents:
    async def get_enabled(self, tenant_id: str, agent_id: str) -> Any:
        if agent_id != "platform:document-extractor":
            return None
        spec = agent_spec()
        return SimpleNamespace(agent=SimpleNamespace(id="agt_doc"), version=1, spec=spec.document())


class Models:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any, str, list[Any]]] = []

    async def structured(
        self, ctx: Any, alias: str, messages: list[Any], schema: type[BaseModel], **_: Any
    ) -> Any:
        self.calls.append(("structured", ctx, alias, messages))
        return schema(invoice_number="INV-1", total=None, status="paid", lines=[]), {"input_tokens": 3}

    async def stream(self, ctx: Any, alias: str, messages: list[Any], **_: Any) -> Any:
        self.calls.append(("stream", ctx, alias, messages))
        return SimpleNamespace(message=AIMessage(content=[{"type": "text", "text": "page text"}]), usage={})


async def test_structured_call_uses_the_agents_identity() -> None:
    models = Models()
    caller = ModelLlmCaller(models, Agents())  # type: ignore[arg-type]
    answer = await caller.call(
        principal(),
        LlmRequest(
            agent="platform:document-extractor",
            model="fast",
            prompt="doc",
            system="sys",
            output_schema=SCHEMA,
        ),
    )
    assert answer.result == {"invoice_number": "INV-1", "total": None, "status": "paid", "lines": []}
    [(kind, ctx, alias, messages)] = models.calls
    assert kind == "structured" and alias == "fast"
    assert ctx.agent_id == "agt_doc" and ctx.tenant_id == principal().tenant_id
    assert [m.type for m in messages] == ["system", "human"]


async def test_text_call_with_images_sends_content_blocks() -> None:
    models = Models()
    caller = ModelLlmCaller(models, Agents())  # type: ignore[arg-type]
    answer = await caller.call(
        principal(),
        LlmRequest(
            agent="platform:document-extractor",
            model="vision",
            prompt="page 1",
            images=["data:image/png;base64,AA=="],
        ),
    )
    assert answer.result == "page text"
    content = models.calls[0][3][-1].content
    assert content[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}


async def test_unknown_agent_is_not_found() -> None:
    caller = ModelLlmCaller(Models(), Agents())  # type: ignore[arg-type]
    with pytest.raises(NotFound):
        await caller.call(principal(), LlmRequest(agent="platform:nope", model="fast", prompt="x"))
