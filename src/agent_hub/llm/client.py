"""Model Client: the only path from Hub code to a language model (LLD 06).

Wraps ``ChatOpenAI`` pointed at LiteLLM. Provider retries and fallbacks belong to LiteLLM; the Hub
retries only failures of the LiteLLM hop itself, so retries are never multiplied.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

import httpx
import openai
from langchain_core.messages import AIMessage, AIMessageChunk, AnyMessage, message_chunk_to_message
from langchain_openai import ChatOpenAI
from pydantic import BaseModel

from agent_hub.common.cache import TTLCache
from agent_hub.common.errors import HubError
from agent_hub.common.specs import AgentSpec, TenantSettings
from agent_hub.llm.aliases import AliasResolver, ResolvedModel
from agent_hub.llm.errors import (
    BudgetExceeded,
    LlmKeyInvalid,
    ModelBadRequest,
    ModelContentFiltered,
    ModelRateLimited,
    ModelStreamInterrupted,
    ModelUnavailable,
    is_budget_error,
    is_content_filter_error,
)
from agent_hub.llm.keys import KeyCache
from agent_hub.llm.usage import (
    CallMeta,
    Usage,
    add_usage,
    capture_response_headers,
    current_call,
    empty_usage,
    usage_from_metadata,
)
from agent_hub.observability.metrics import (
    llm_calls_total,
    llm_cost_usd_total,
    llm_latency_seconds,
    llm_tokens_total,
    llm_ttft_seconds,
)
from agent_hub.observability.tracing import span

T = TypeVar("T")

UNAVAILABLE_BACKOFF_S = (0.5, 1.5)
MAX_RETRY_AFTER_S = 10.0


@dataclass(frozen=True)
class ModelCallCtx:
    tenant_id: str
    agent_id: str
    run_id: str | None
    request_id: str | None
    user_id_hash: str
    trace_id: str | None
    spec: AgentSpec | None = None


@dataclass
class ModelResult:
    message: AIMessage
    usage: Usage
    model: str
    litellm_call_id: str | None


class StructuredOutputError(HubError):
    code = "STRUCTURED_OUTPUT_INVALID"
    status = 502


class SettingsProvider(Protocol):
    async def get(self, tenant_id: str) -> TenantSettings: ...


class ModelClient(Protocol):
    async def aclose(self) -> None: ...

    async def structured(
        self,
        ctx: ModelCallCtx,
        alias: str,
        messages: list[AnyMessage],
        schema: type[BaseModel],
        **params: Any,
    ) -> tuple[BaseModel, Usage]: ...

    async def embed(
        self, ctx: ModelCallCtx, alias: str, texts: list[str]
    ) -> tuple[list[list[float]], Usage]: ...

    async def chat_model(
        self,
        ctx: ModelCallCtx,
        alias: str,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> ChatOpenAI: ...

    async def stream(
        self,
        ctx: ModelCallCtx,
        alias: str,
        messages: list[AnyMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        on_token: Callable[[str], Awaitable[None]] | None = None,
        **params: Any,
    ) -> ModelResult: ...


def _request_kwargs(ctx: ModelCallCtx) -> dict[str, Any]:
    """Per-call correlation sent to LiteLLM (LLD 06 section 3.3, LLD 00 section 9a)."""
    return {
        "user": ctx.user_id_hash,
        "extra_headers": {"X-Request-Id": ctx.request_id} if ctx.request_id else {},
        "extra_body": {
            "metadata": {
                "tenant_id": ctx.tenant_id,
                "agent_id": ctx.agent_id,
                "run_id": ctx.run_id,
                "request_id": ctx.request_id,
                "trace_id": ctx.trace_id,
                "tags": [f"tenant:{ctx.tenant_id}", f"agent:{ctx.agent_id}"],
            }
        },
    }


def _chunk_text(chunk: AIMessageChunk) -> str:
    content = chunk.content
    if isinstance(content, str):
        return content
    return "".join(part.get("text", "") for part in content if isinstance(part, dict))


class LiteLLMModelClient:
    def __init__(
        self,
        *,
        base_url: str,
        aliases: AliasResolver,
        keys: KeyCache,
        settings: SettingsProvider,
        read_timeout_s: float = 120,
        stream_idle_timeout_s: float = 60,
        http: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._aliases = aliases
        self._keys = keys
        self._settings = settings
        self._idle_timeout = stream_idle_timeout_s
        self._timeout = httpx.Timeout(connect=5, read=read_timeout_s, write=10, pool=5)
        self._http = http or httpx.AsyncClient(timeout=self._timeout)
        hooks = dict(self._http.event_hooks)
        hooks["response"] = [*hooks.get("response", []), capture_response_headers]
        self._http.event_hooks = hooks
        self._models: TTLCache[tuple[str, str, float | None, int | None], ChatOpenAI] = TTLCache(1024, 300)
        self._sleep = sleep

    def tokenizer(self, alias: str) -> str:
        return self._aliases.tokenizer(alias)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _resolve(self, ctx: ModelCallCtx, alias: str, params: dict[str, Any]) -> ResolvedModel:
        tenant = await self._settings.get(ctx.tenant_id)
        return self._aliases.resolve(
            alias,
            tenant=tenant,
            spec=ctx.spec,
            temperature=params.pop("temperature", None),
            max_tokens=params.pop("max_tokens", None),
        )

    def _build(self, key_id: str, secret: str, resolved: ResolvedModel) -> ChatOpenAI:
        cache_key = (key_id, resolved.model, resolved.temperature, resolved.max_tokens)
        model = self._models.get(cache_key)
        if model is None:
            kwargs: dict[str, Any] = {}
            if resolved.temperature is not None:
                kwargs["temperature"] = resolved.temperature
            if resolved.max_tokens is not None:
                kwargs["max_tokens"] = resolved.max_tokens
            model = ChatOpenAI(
                base_url=self._base_url,
                api_key=secret,  # type: ignore[arg-type]
                model=resolved.model,
                stream_usage=True,
                max_retries=0,
                timeout=self._timeout,
                http_async_client=self._http,
                **kwargs,
            )
            self._models.put(cache_key, model)
        return model

    async def chat_model(
        self,
        ctx: ModelCallCtx,
        alias: str,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> ChatOpenAI:
        resolved = await self._resolve(ctx, alias, {"temperature": temperature, "max_tokens": max_tokens})
        key_id, secret = await self._keys.get(ctx.tenant_id, ctx.agent_id)
        return self._build(key_id, secret, resolved)

    async def _execute(
        self,
        ctx: ModelCallCtx,
        resolved: ResolvedModel,
        call: Callable[[ChatOpenAI, list[bool]], Awaitable[T]],
    ) -> tuple[T, CallMeta]:
        """Runs ``call`` with the Hub retry policy (LLD 06 section 5.2)."""
        unavailable_retries = 0
        key_reloaded = False
        rate_retried = False
        while True:
            key_id, secret = await self._keys.get(ctx.tenant_id, ctx.agent_id)
            model = self._build(key_id, secret, resolved)
            meta = CallMeta()
            token = current_call.set(meta)
            streamed = [False]
            try:
                return await call(model, streamed), meta
            except (openai.APIError, httpx.HTTPError, TimeoutError) as exc:
                if streamed[0]:
                    raise ModelStreamInterrupted("Model stream was interrupted.") from exc
                if isinstance(exc, openai.AuthenticationError):
                    self._keys.drop(ctx.tenant_id, ctx.agent_id)
                    if key_reloaded:
                        raise LlmKeyInvalid("LiteLLM rejected the agent key.") from exc
                    key_reloaded = True
                    continue
                if isinstance(exc, openai.RateLimitError):
                    if is_budget_error(str(exc)):
                        raise BudgetExceeded("Tenant LLM budget is exhausted.") from exc
                    if rate_retried:
                        raise ModelRateLimited("Model is rate limited.") from exc
                    rate_retried = True
                    await self._sleep(self._retry_after(exc))
                    continue
                if isinstance(exc, openai.BadRequestError):
                    if is_content_filter_error(str(exc)):
                        raise ModelContentFiltered("Request was blocked by the content policy.") from exc
                    raise ModelBadRequest("Model rejected the request.") from exc
                if isinstance(exc, openai.APIStatusError) and exc.status_code < 500:
                    raise ModelBadRequest(f"Model returned HTTP {exc.status_code}.") from exc
                if unavailable_retries >= len(UNAVAILABLE_BACKOFF_S):
                    raise ModelUnavailable("Model gateway is unavailable.") from exc
                await self._sleep(UNAVAILABLE_BACKOFF_S[unavailable_retries])
                unavailable_retries += 1
            finally:
                current_call.reset(token)

    @staticmethod
    def _retry_after(exc: openai.RateLimitError) -> float:
        raw = exc.response.headers.get("retry-after") if exc.response is not None else None
        try:
            return min(float(raw), MAX_RETRY_AFTER_S) if raw else 1.0
        except ValueError:
            return 1.0

    def _record(self, ctx: ModelCallCtx, alias: str, status: str, usage: Usage | None = None) -> None:
        llm_calls_total.labels(alias=alias, status=status).inc()
        if usage is not None:
            llm_tokens_total.labels(tenant_id=ctx.tenant_id, alias=alias, direction="input").inc(
                usage["input_tokens"]
            )
            llm_tokens_total.labels(tenant_id=ctx.tenant_id, alias=alias, direction="output").inc(
                usage["output_tokens"]
            )
            llm_cost_usd_total.labels(tenant_id=ctx.tenant_id, alias=alias).inc(usage["cost_usd"])

    async def stream(
        self,
        ctx: ModelCallCtx,
        alias: str,
        messages: list[AnyMessage],
        *,
        tools: list[dict[str, Any]] | None = None,
        on_token: Callable[[str], Awaitable[None]] | None = None,
        **params: Any,
    ) -> ModelResult:
        resolved = await self._resolve(ctx, alias, params)
        request = _request_kwargs(ctx) | params
        started = time.perf_counter()

        async def call(model: ChatOpenAI, streamed: list[bool]) -> AIMessageChunk | None:
            runnable: Any = model.bind_tools(tools) if tools else model
            iterator = runnable.astream(messages, **request).__aiter__()
            acc: AIMessageChunk | None = None
            while True:
                try:
                    async with asyncio.timeout(self._idle_timeout):
                        chunk = await iterator.__anext__()
                except StopAsyncIteration:
                    return acc
                acc = chunk if acc is None else acc + chunk
                text = _chunk_text(chunk)
                if text:
                    if not streamed[0]:
                        streamed[0] = True
                        llm_ttft_seconds.labels(alias=alias).observe(time.perf_counter() - started)
                    if on_token is not None:
                        await on_token(text)

        with span(
            "hub.llm.call",
            **{"gen_ai.system": "litellm", "gen_ai.request.model": resolved.model, "hub.alias": alias},
        ) as current:
            try:
                acc, meta = await self._execute(ctx, resolved, call)
            except HubError as exc:
                self._record(ctx, alias, exc.code.lower())
                raise
            message = message_chunk_to_message(acc) if acc is not None else AIMessage(content="")
            assert isinstance(message, AIMessage)
            usage = usage_from_metadata(dict(message.usage_metadata or {}), meta.cost_usd)
            model_name = str(message.response_metadata.get("model_name") or resolved.model)
            current.set_attribute("gen_ai.response.model", model_name)
            current.set_attribute("gen_ai.usage.input_tokens", usage["input_tokens"])
            current.set_attribute("gen_ai.usage.output_tokens", usage["output_tokens"])
            current.set_attribute("hub.cost_usd", usage["cost_usd"])
            if meta.litellm_call_id:
                current.set_attribute("hub.litellm_call_id", meta.litellm_call_id)
        llm_latency_seconds.labels(alias=alias).observe(time.perf_counter() - started)
        self._record(ctx, alias, "ok", usage)
        return ModelResult(
            message=message, usage=usage, model=model_name, litellm_call_id=meta.litellm_call_id
        )

    async def structured(
        self,
        ctx: ModelCallCtx,
        alias: str,
        messages: list[AnyMessage],
        schema: type[BaseModel],
        **params: Any,
    ) -> tuple[BaseModel, Usage]:
        resolved = await self._resolve(ctx, alias, params)
        method = "function_calling" if resolved.structured == "tool_calling" else "json_schema"
        request = _request_kwargs(ctx) | params
        conversation = list(messages)
        total_usage = empty_usage()
        for attempt in range(2):

            async def call(
                model: ChatOpenAI, _: list[bool], conversation: list[AnyMessage] = conversation
            ) -> dict[str, Any]:
                bound = model.with_structured_output(schema, method=method, include_raw=True)  # type: ignore[arg-type]
                return await bound.ainvoke(conversation, **request)

            result, meta = await self._execute(ctx, resolved, call)
            raw = result.get("raw")
            usage = usage_from_metadata(dict(getattr(raw, "usage_metadata", None) or {}), meta.cost_usd)
            total_usage = add_usage(total_usage, usage)
            parsed = result.get("parsed")
            if isinstance(parsed, schema):
                self._record(ctx, alias, "ok", total_usage)
                return parsed, total_usage
            if attempt == 0 and raw is not None:
                from langchain_core.messages import HumanMessage

                conversation += [
                    raw,
                    HumanMessage(
                        f"The output was invalid: {result.get('parsing_error')}. "
                        "Return output that matches the schema exactly."
                    ),
                ]
        self._record(ctx, alias, "structured_output_invalid")
        raise StructuredOutputError(
            "Model output did not match the schema.", details={"usage": dict(total_usage)}
        )

    async def embed(self, ctx: ModelCallCtx, alias: str, texts: list[str]) -> tuple[list[list[float]], Usage]:
        if not texts or len(texts) > 64 or any(not isinstance(t, str) or not t for t in texts):
            raise ModelBadRequest("Embedding input must contain 1 to 64 non-empty texts.")
        resolved = await self._resolve(ctx, alias, {})

        async def call(model: ChatOpenAI, _: list[bool]) -> Any:
            _key_id, secret = await self._keys.get(ctx.tenant_id, ctx.agent_id)
            response = await self._http.post(
                f"{self._base_url}/embeddings",
                headers={"Authorization": f"Bearer {secret}", **_request_kwargs(ctx)["extra_headers"]},
                json={
                    "model": resolved.model,
                    "input": texts,
                    "user": ctx.user_id_hash,
                    **_request_kwargs(ctx)["extra_body"],
                },
            )
            if response.status_code >= 400:
                error_type = {
                    400: openai.BadRequestError,
                    401: openai.AuthenticationError,
                    429: openai.RateLimitError,
                }.get(response.status_code, openai.APIStatusError)
                typed_response: Any = response
                raise error_type(response.text, response=typed_response, body=None)
            return response.json()

        body, meta = await self._execute(ctx, resolved, call)
        try:
            rows = sorted(body["data"], key=lambda item: item["index"])
            vectors = [row["embedding"] for row in rows]
            valid = (
                [row["index"] for row in rows] == list(range(len(texts)))
                and all(
                    isinstance(v, list)
                    and v
                    and all(
                        isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n)
                        for n in v
                    )
                    for v in vectors
                )
                and len({len(v) for v in vectors}) == 1
            )
            prompt_tokens = int(body["usage"]["prompt_tokens"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ModelBadRequest("Embedding gateway returned an invalid response.") from exc
        if not valid:
            raise ModelBadRequest("Embedding gateway returned invalid vectors.")
        usage: Usage = {
            "input_tokens": prompt_tokens,
            "output_tokens": 0,
            "llm_calls": 1,
            "cost_usd": meta.cost_usd,
        }
        self._record(ctx, alias, "ok", usage)
        return vectors, usage
