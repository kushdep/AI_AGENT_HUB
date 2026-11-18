"""Per-run envelope shared by every model node, including control nodes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.messages import AnyMessage
from langchain_openai import ChatOpenAI
from pydantic import BaseModel

from agent_hub.common.errors import HubError
from agent_hub.context.engine import count_tokens
from agent_hub.llm.client import ModelCallCtx, ModelClient, ModelResult


class BudgetedModels:
    def __init__(
        self,
        models: ModelClient,
        *,
        usage: dict[str, Any],
        allowance: Callable[[], Awaitable[tuple[int, float]]],
        record: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        self._models = models
        del usage  # the database is the source of truth, including tool embedding calls
        self._allowance = allowance
        self._record = record

    async def aclose(self) -> None:
        return None  # the process owns the shared transport

    def tokenizer(self, alias: str) -> str:
        return self._models.tokenizer(alias) if hasattr(self._models, "tokenizer") else "cl100k_base"

    async def _cap(
        self,
        messages: list[AnyMessage],
        requested: int,
        *,
        structured: bool = False,
        tokenizer: str = "cl100k_base",
    ) -> int:
        tokens, cost = await self._allowance()

        prompt = sum(count_tokens(m, tokenizer) for m in messages)
        if structured:
            prompt = prompt * 2 + 256  # reserve the schema-repair call and its instructions
        remaining = tokens - prompt
        cap = min(requested, remaining // (2 if structured else 1))
        if cap < 1 or cost <= 0:
            raise HubError("Run model budget exhausted.", code="RUN_BUDGET_EXCEEDED")
        return cap

    # shortcut: costs arrive after calls; use priced reservations for strict in-flight dollar ceilings.
    async def _spent(self, usage: dict[str, Any]) -> None:
        await self._record(usage)
        tokens, cost = await self._allowance()
        if tokens < 0 or cost < -1e-8:
            raise HubError("Run model budget exhausted.", code="RUN_BUDGET_EXCEEDED")

    async def stream(
        self, ctx: ModelCallCtx, alias: str, messages: list[AnyMessage], **params: Any
    ) -> ModelResult:
        params["max_tokens"] = await self._cap(
            messages,
            int(
                params.get("max_tokens")
                or (ctx.spec.spec.model.max_output_tokens if ctx.spec else None)
                or 1024
            ),
            tokenizer=self.tokenizer(alias),
        )
        result = await self._models.stream(ctx, alias, messages, **params)
        await self._spent(dict(result.usage))
        return result

    async def structured(
        self,
        ctx: ModelCallCtx,
        alias: str,
        messages: list[AnyMessage],
        schema: type[BaseModel],
        **params: Any,
    ) -> tuple[BaseModel, Any]:
        params["max_tokens"] = await self._cap(
            messages,
            int(
                params.get("max_tokens")
                or (ctx.spec.spec.model.max_output_tokens if ctx.spec else None)
                or 1024
            ),
            structured=True,
            tokenizer=self.tokenizer(alias),
        )
        try:
            result, usage = await self._models.structured(ctx, alias, messages, schema, **params)
        except HubError as exc:
            if isinstance(exc.details.get("usage"), dict):
                await self._spent(exc.details["usage"])
            raise
        await self._spent(dict(usage))
        return result, usage

    async def embed(self, ctx: ModelCallCtx, alias: str, texts: list[str]) -> tuple[list[list[float]], Any]:
        required = sum(count_tokens(t, self.tokenizer(alias)) for t in texts)
        if await self._cap([], required) < required:
            raise HubError("Embedding input exceeds the remaining budget.", code="RUN_BUDGET_EXCEEDED")
        vectors, usage = await self._models.embed(ctx, alias, texts)
        await self._spent(dict(usage))
        return vectors, usage

    async def chat_model(self, ctx: ModelCallCtx, alias: str, **params: Any) -> ChatOpenAI:
        raise HubError("Direct model handles bypass run accounting.", code="MODEL_BAD_REQUEST")
