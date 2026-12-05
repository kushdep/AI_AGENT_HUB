"""Model Client: the only path from Hub code to a language model (LLD 06).

Both backends wrap ``ChatOpenAI`` and share the streaming, retry and structured-output code:

- ``LiteLLMModelClient`` (``HUB_LLM_BACKEND=litellm``, the default) points at LiteLLM with the
  (tenant, agent) virtual key. Provider retries and fallbacks belong to LiteLLM; the Hub retries only
  failures of the LiteLLM hop itself, so retries are never multiplied.
- ``DirectModelClient`` (``HUB_LLM_BACKEND=direct``) calls one OpenAI-compatible endpoint, such as a local
  Ollama, with a fixed API key. It sends no LiteLLM metadata and reports ``cost_usd = 0``: dollar budgets
  stop applying, token budgets remain.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, ClassVar, Protocol, TypeVar

import httpx
import openai
import pydantic
from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    AnyMessage,
    HumanMessage,
    message_chunk_to_message,
)
from langchain_openai import ChatOpenAI
from pydantic import BaseModel

from agent_hub.common.cache import TTLCache
from agent_hub.common.errors import HubError
from agent_hub.common.settings import DIRECT_LLM_READ_TIMEOUT_S, DIRECT_LLM_STREAM_IDLE_TIMEOUT_S
from agent_hub.common.specs import AgentSpec, TenantSettings
from agent_hub.llm.aliases import AliasResolver, ResolvedModel
from agent_hub.llm.errors import (
    BudgetExceeded,
    LlmKeyInvalid,
    ModelBadRequest,
    ModelContentFiltered,
    ModelContextExceeded,
    ModelRateLimited,
    ModelStreamInterrupted,
    ModelUnavailable,
    is_budget_error,
    is_content_filter_error,
    is_context_error,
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
# Ollama and LM Studio ignore the API key, but the OpenAI client refuses to send a request without one.
PLACEHOLDER_API_KEY = "no-key"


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


@dataclass(frozen=True)
class ReadinessProbe:
    """How a process checks that the model endpoint answers (``/readyz``)."""

    name: str
    url: str
    headers: dict[str, str]


class StructuredOutputError(HubError):
    code = "STRUCTURED_OUTPUT_INVALID"
    status = 502


def _stopped_at_limit(raw: Any) -> bool:
    """Whether a reply stopped at max_tokens (the SDK raises for this only with a Pydantic schema)."""
    metadata = getattr(raw, "response_metadata", None) or {}
    return bool(metadata.get("finish_reason") == "length")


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


MAX_REASON_CHARS = 300


def _provider_reason(exc: openai.APIStatusError) -> str:
    """The model server's own error text.

    OpenAI and LiteLLM send ``{"error": {"message": ...}}``; LM Studio sends ``{"error": "..."}``. LangChain
    re-raises 400s without the parsed body, so the response text is parsed as a fallback.
    """
    try:
        text = exc.response.text if exc.response is not None else ""
    except Exception:  # an unread streaming body
        text = ""
    body: Any = exc.body
    if not isinstance(body, dict) and text:
        try:
            body = json.loads(text)
        except ValueError:
            body = None
    if isinstance(body, dict):
        error = body.get("error", body.get("detail", body.get("message")))
        if isinstance(error, dict):
            error = error.get("message") or error
        if error:
            return str(error)[:MAX_REASON_CHARS]
    return (text or exc.message or f"HTTP {exc.status_code}")[:MAX_REASON_CHARS]


def _unavailable_reason(exc: Exception) -> str:
    if isinstance(exc, openai.APITimeoutError | httpx.TimeoutException | TimeoutError):
        return "the model server did not answer in time"
    if isinstance(exc, openai.APIConnectionError | httpx.ConnectError):
        return "cannot connect to the model server (is it running?)"
    if isinstance(exc, openai.APIStatusError):
        return f"HTTP {exc.status_code}: {_provider_reason(exc)}"
    if isinstance(exc, openai.APIError) and exc.message:
        return f"model server error: {str(exc.message)[:MAX_REASON_CHARS]}"
    return type(exc).__name__


def _chunk_text(chunk: AIMessageChunk) -> str:
    content = chunk.content
    if isinstance(content, str):
        return content
    return "".join(part.get("text", "") for part in content if isinstance(part, dict))


class MaxTokensChatOpenAI(ChatOpenAI):
    """Sends ``max_tokens``, which local OpenAI-compatible servers (Ollama, LM Studio) document.

    ``ChatOpenAI`` renames it to ``max_completion_tokens``, which those servers do not list.
    """

    def _get_request_payload(
        self, input_: LanguageModelInput, *, stop: list[str] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        payload: dict[str, Any] = super()._get_request_payload(input_, stop=stop, **kwargs)
        if "max_completion_tokens" in payload:
            payload["max_tokens"] = payload.pop("max_completion_tokens")
        return payload


class OpenAICompatibleModelClient:
    """Call path shared by both backends; subclasses supply credentials and request fields."""

    system: ClassVar[str] = "openai"
    chat_class: ClassVar[type[ChatOpenAI]] = ChatOpenAI
    tracks_cost: ClassVar[bool] = False
    unavailable_message: ClassVar[str] = "Model endpoint is unavailable."
    key_rejected_message: ClassVar[str] = "Model endpoint rejected the API key."

    def __init__(
        self,
        *,
        base_url: str,
        aliases: AliasResolver,
        settings: SettingsProvider,
        read_timeout_s: float = 120,
        stream_idle_timeout_s: float = 60,
        http: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._aliases = aliases
        self._settings = settings
        self._idle_timeout = stream_idle_timeout_s
        self._timeout = httpx.Timeout(connect=5, read=read_timeout_s, write=10, pool=5)
        self._http = http or httpx.AsyncClient(timeout=self._timeout)
        if self.tracks_cost:
            hooks = dict(self._http.event_hooks)
            hooks["response"] = [*hooks.get("response", []), capture_response_headers]
            self._http.event_hooks = hooks
        # (key id, base url, model, temperature, max tokens) -> chat model
        self._models: TTLCache[tuple[Any, ...], ChatOpenAI] = TTLCache(1024, 300)
        self._sleep = sleep

    # --- backend hooks ---------------------------------------------------------------------
    async def _credentials(self, ctx: ModelCallCtx) -> tuple[str, str]:
        """``(key_id, secret)`` used for this call."""
        raise NotImplementedError

    def _key_rejected(self, ctx: ModelCallCtx) -> bool:
        """Runs on HTTP 401; returns True when reloading the key and retrying once can help."""
        return False

    def _request_kwargs(self, ctx: ModelCallCtx, resolved: ResolvedModel) -> dict[str, Any]:
        """Per-call request fields: the origin request id and the alias's extra body fields."""
        return {
            "extra_headers": {"X-Request-Id": ctx.request_id} if ctx.request_id else {},
            "extra_body": dict(resolved.extra_body),
        }

    def readiness_probe(self) -> ReadinessProbe:
        raise NotImplementedError

    # --- shared call path --------------------------------------------------------------------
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
        base_url = (resolved.base_url or self._base_url).rstrip("/")
        cache_key = (key_id, base_url, resolved.model, resolved.temperature, resolved.max_tokens)
        model = self._models.get(cache_key)
        if model is None:
            kwargs: dict[str, Any] = {}
            if resolved.temperature is not None:
                kwargs["temperature"] = resolved.temperature
            if resolved.max_tokens is not None:
                kwargs["max_tokens"] = resolved.max_tokens
            model = self.chat_class(
                base_url=base_url,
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
        key_id, secret = await self._credentials(ctx)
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
            key_id, secret = await self._credentials(ctx)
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
                    if not self._key_rejected(ctx) or key_reloaded:
                        raise LlmKeyInvalid(self.key_rejected_message) from exc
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
                # A server-reported error with no HTTP status: an error event inside a stream (LM Studio
                # sends a context overflow this way on streamed calls).
                in_stream = type(exc) is openai.APIError
                if isinstance(exc, openai.BadRequestError) or in_stream:
                    assert isinstance(exc, openai.APIError)
                    reason = (
                        _provider_reason(exc)
                        if isinstance(exc, openai.APIStatusError)
                        else str(exc.message)[:MAX_REASON_CHARS]
                    )
                    text = f"{exc} {reason}"  # LangChain re-raises 400s with only "Error code: 400"
                    if is_content_filter_error(text):
                        raise ModelContentFiltered("Request was blocked by the content policy.") from exc
                    if is_context_error(text):
                        raise ModelContextExceeded(
                            f"The input is longer than the {resolved.alias} model's context window "
                            f"({resolved.model}). Load the model with a larger context length or send "
                            f"less input. Model server said: {reason}",
                            details={"alias": resolved.alias, "model": resolved.model, "reason": reason},
                        ) from exc
                if isinstance(exc, openai.BadRequestError):
                    reason = _provider_reason(exc)
                    raise ModelBadRequest(
                        f"Model rejected the request: {reason}", details={"reason": reason}
                    ) from exc
                if isinstance(exc, openai.APIStatusError) and exc.status_code < 500:
                    reason = _provider_reason(exc)
                    raise ModelBadRequest(
                        f"Model returned HTTP {exc.status_code}: {reason}", details={"reason": reason}
                    ) from exc
                if unavailable_retries >= len(UNAVAILABLE_BACKOFF_S):
                    raise ModelUnavailable(
                        f"{self.unavailable_message} Last error: {_unavailable_reason(exc)}.",
                        details={"base_url": resolved.base_url or self._base_url},
                    ) from exc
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
        request = self._request_kwargs(ctx, resolved) | params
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
            **{"gen_ai.system": self.system, "gen_ai.request.model": resolved.model, "hub.alias": alias},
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
        *,
        strict: bool = True,
        **params: Any,
    ) -> tuple[BaseModel, Usage]:
        """``schema``'s fields as the model answers them. ``strict=False`` sends the schema as plain JSON
        Schema so the model may leave out fields that have a default: the OpenAI SDK makes every field of a
        Pydantic schema required (strict mode), which has a local model write each empty field as null."""
        resolved = await self._resolve(ctx, alias, params)
        method = "function_calling" if resolved.structured == "tool_calling" else "json_schema"
        target: Any = schema
        if not strict and method == "json_schema":
            target = {"name": schema.__name__, "schema": schema.model_json_schema(), "strict": False}
        # Bound through with_structured_output: keyword arguments given to the ainvoke of the sequence it
        # returns never reach the model, which would drop the alias fields and the request correlation.
        request = self._request_kwargs(ctx, resolved) | params
        conversation = list(messages)
        total_usage = empty_usage()
        message = "Model output did not match the schema."
        for attempt in range(2):

            async def call(
                model: ChatOpenAI, _: list[bool], conversation: list[AnyMessage] = conversation
            ) -> dict[str, Any]:
                bound = model.with_structured_output(target, method=method, include_raw=True, **request)  # type: ignore[arg-type]
                try:
                    return dict(await bound.ainvoke(conversation))
                except openai.LengthFinishReasonError as exc:
                    # The SDK raises before parsing when the reply stopped at max_tokens.
                    usage = exc.completion.usage
                    return {
                        "raw": None,
                        "parsed": None,
                        "parsing_error": exc,
                        "truncated": True,
                        "usage_metadata": {
                            "input_tokens": usage.prompt_tokens if usage else 0,
                            "output_tokens": usage.completion_tokens if usage else 0,
                        },
                    }
                except pydantic.ValidationError as exc:
                    # With a Pydantic schema the SDK parses the JSON itself, so invalid output raises here.
                    return {"raw": None, "parsed": None, "parsing_error": exc}

            result, meta = await self._execute(ctx, resolved, call)
            raw = result.get("raw")
            usage_metadata = result.get("usage_metadata") or getattr(raw, "usage_metadata", None)
            usage = usage_from_metadata(dict(usage_metadata or {}), meta.cost_usd)
            total_usage = add_usage(total_usage, usage)
            parsed = result.get("parsed")
            if isinstance(parsed, dict) and target is not schema:  # plain JSON Schema: parsed as a dict
                try:
                    parsed = schema.model_validate(parsed)
                except pydantic.ValidationError as exc:
                    parsed, result["parsing_error"] = None, exc
            if not isinstance(parsed, schema) and target is not schema and _stopped_at_limit(raw):
                result["truncated"] = True
            if isinstance(parsed, schema):
                self._record(ctx, alias, "ok", total_usage)
                return parsed, total_usage
            if result.get("truncated"):
                message = "Model output reached max_tokens before the JSON was complete."
                break  # a second attempt would stop at the same limit
            if attempt == 0:
                conversation += [
                    *([raw] if raw is not None else []),
                    HumanMessage(
                        f"The output was invalid: {result.get('parsing_error')}. "
                        "Return output that matches the schema exactly."
                    ),
                ]
        self._record(ctx, alias, "structured_output_invalid")
        raise StructuredOutputError(message, details={"usage": dict(total_usage)})

    async def embed(self, ctx: ModelCallCtx, alias: str, texts: list[str]) -> tuple[list[list[float]], Usage]:
        if not texts or len(texts) > 64 or any(not isinstance(t, str) or not t for t in texts):
            raise ModelBadRequest("Embedding input must contain 1 to 64 non-empty texts.")
        resolved = await self._resolve(ctx, alias, {})
        request = self._request_kwargs(ctx, resolved)
        body = {**request["extra_body"], "model": resolved.model, "input": texts}
        if "user" in request:
            body["user"] = request["user"]

        async def call(model: ChatOpenAI, _: list[bool]) -> Any:
            _key_id, secret = await self._credentials(ctx)
            response = await self._http.post(
                f"{self._base_url}/embeddings",
                headers={"Authorization": f"Bearer {secret}", **request["extra_headers"]},
                json=body,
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

        body_out, meta = await self._execute(ctx, resolved, call)
        try:
            rows = sorted(body_out["data"], key=lambda item: item["index"])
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
            prompt_tokens = int(body_out["usage"]["prompt_tokens"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ModelBadRequest("Embedding endpoint returned an invalid response.") from exc
        if not valid:
            raise ModelBadRequest("Embedding endpoint returned invalid vectors.")
        usage: Usage = {
            "input_tokens": prompt_tokens,
            "output_tokens": 0,
            "llm_calls": 1,
            "cost_usd": meta.cost_usd,
        }
        self._record(ctx, alias, "ok", usage)
        return vectors, usage


class LiteLLMModelClient(OpenAICompatibleModelClient):
    """LiteLLM with the (tenant, agent) virtual key (D-002, D-028)."""

    system = "litellm"
    tracks_cost = True
    unavailable_message = "Model gateway is unavailable."
    key_rejected_message = "LiteLLM rejected the agent key."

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
        super().__init__(
            base_url=base_url,
            aliases=aliases,
            settings=settings,
            read_timeout_s=read_timeout_s,
            stream_idle_timeout_s=stream_idle_timeout_s,
            http=http,
            sleep=sleep,
        )
        self._keys = keys

    async def _credentials(self, ctx: ModelCallCtx) -> tuple[str, str]:
        return await self._keys.get(ctx.tenant_id, ctx.agent_id)

    def _key_rejected(self, ctx: ModelCallCtx) -> bool:
        self._keys.drop(ctx.tenant_id, ctx.agent_id)  # a rotated key is picked up on the retry
        return True

    def _request_kwargs(self, ctx: ModelCallCtx, resolved: ResolvedModel) -> dict[str, Any]:
        """Adds per-call correlation for LiteLLM (LLD 06 section 3.3, LLD 00 section 9a)."""
        request = super()._request_kwargs(ctx, resolved)
        request["user"] = ctx.user_id_hash
        request["extra_body"]["metadata"] = {
            "tenant_id": ctx.tenant_id,
            "agent_id": ctx.agent_id,
            "run_id": ctx.run_id,
            "request_id": ctx.request_id,
            "trace_id": ctx.trace_id,
            "tags": [f"tenant:{ctx.tenant_id}", f"agent:{ctx.agent_id}"],
        }
        return request

    def readiness_probe(self) -> ReadinessProbe:
        return ReadinessProbe("litellm", f"{self._base_url}/health/liveliness", {})


class DirectModelClient(OpenAICompatibleModelClient):
    """One OpenAI-compatible endpoint (e.g. Ollama at ``http://localhost:11434/v1``) with a fixed key.

    Every tenant and agent share the key, so there is no per-agent key lookup and a rejected key is not
    retried. Model names come from the alias file, which also carries per-alias request fields (thinking
    off). Cost is always 0.
    """

    system = "direct"
    chat_class = MaxTokensChatOpenAI
    key_id: ClassVar[str] = "direct"

    def __init__(
        self,
        *,
        base_url: str,
        aliases: AliasResolver,
        settings: SettingsProvider,
        api_key: str | None = None,
        read_timeout_s: float = DIRECT_LLM_READ_TIMEOUT_S,
        stream_idle_timeout_s: float = DIRECT_LLM_STREAM_IDLE_TIMEOUT_S,
        http: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(
            base_url=base_url,
            aliases=aliases,
            settings=settings,
            read_timeout_s=read_timeout_s,
            stream_idle_timeout_s=stream_idle_timeout_s,
            http=http,
            sleep=sleep,
        )
        self._api_key = api_key or PLACEHOLDER_API_KEY

    async def _credentials(self, ctx: ModelCallCtx) -> tuple[str, str]:
        return self.key_id, self._api_key

    def readiness_probe(self) -> ReadinessProbe:
        return ReadinessProbe("llm", f"{self._base_url}/models", {"Authorization": f"Bearer {self._api_key}"})
