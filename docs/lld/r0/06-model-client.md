# LLD 06: Model Client

**Release:** R0. **Status:** Draft.
**HLD components:** Model Client, LiteLLM Gateway (existing). **Patterns:** #81 Model Routing, #71 Fallback, #70 Retry with Backoff, #67 Schema-Constrained Output.
**Decisions:** D-002 (LiteLLM for all model traffic), D-028 (key per tenant per agent).

## 1. Purpose and scope

**In scope**
- The only path from Hub code to a language model or embedding model.
- Model alias resolution, per-tenant-per-agent key selection, request metadata.
- Streaming, tool binding (used from R1), structured output.
- Usage and cost accounting, error classification, the retry split between the Hub and LiteLLM.

**Out of scope**
- Provider routing and fallback between deployments (LiteLLM router configuration).
- Key provisioning ([LLD 01](01-identity-and-tenancy.md)).
- Embedding-based retrieval (R2), though `embed()` is defined here.

## 2. Responsibilities and module

```
llm/
  client.py      # ModelClient
  aliases.py     # AliasResolver (config/model_aliases.yaml)
  keys.py        # KeyCache (wraps tenancy.llm_keys.LlmKeyService.get_secret)
  usage.py       # Usage model, merge, cost extraction
  errors.py      # error classification
```

The client wraps `langchain_openai.ChatOpenAI` pointed at LiteLLM's OpenAI-compatible endpoint, so LangGraph nodes get standard LangChain chat models.

## 3. Interfaces

```python
@dataclass(frozen=True)
class ModelCallCtx:
    tenant_id: str
    agent_id: str
    run_id: str | None
    request_id: str | None   # origin request id, for correlation with LiteLLM logs
    user_id_hash: str
    trace_id: str | None

class ModelClient(Protocol):
    def chat_model(self, ctx: ModelCallCtx, alias: str, *,
                   temperature: float | None = None, max_tokens: int | None = None) -> BaseChatModel: ...

    async def stream(self, ctx: ModelCallCtx, alias: str, messages: list[AnyMessage], *,
                     tools: list[dict] | None = None, on_token: Callable[[str], Awaitable[None]] | None = None,
                     **params) -> ModelResult: ...

    async def structured(self, ctx: ModelCallCtx, alias: str, messages: list[AnyMessage],
                         schema: type[BaseModel], **params) -> tuple[BaseModel, Usage]: ...

    async def embed(self, ctx: ModelCallCtx, alias: str, texts: list[str]) -> tuple[list[list[float]], Usage]: ...

@dataclass
class ModelResult:
    message: AIMessage          # includes tool_calls when tools were bound
    usage: Usage
    model: str                  # actual model reported by LiteLLM
    litellm_call_id: str | None
```

`ModelCallCtx` is built from `RunContext` by the node; graphs never handle keys.

### 3.1 Alias resolution

`config/model_aliases.yaml` maps Hub aliases to LiteLLM model group names. LiteLLM owns fallbacks inside a group.

```yaml
aliases:
  default:   { model: "gpt-4o",            max_tokens: 4096 }
  fast:      { model: "gpt-4o-mini",       max_tokens: 2048 }
  smart:     { model: "claude-sonnet",     max_tokens: 8192 }
  router:    { model: "gpt-4o-mini",       max_tokens: 512, temperature: 0 }   # R2
  evaluator: { model: "gpt-4o-mini",       max_tokens: 1024, temperature: 0 }  # R2
  embedding: { model: "text-embedding-3-small", kind: embedding }
```

Resolution rules:
1. The alias must be in the tenant's `allowed_model_aliases` (else `MODEL_ALIAS_NOT_ALLOWED`, non-retryable).
2. The agent spec's `model.alias` is the default; nodes may request other aliases only if listed in `spec.model.extra_aliases`.
3. Parameters merge in order: alias defaults, then agent spec, then node call.

### 3.2 Key selection

- `KeyCache.get(tenant_id, agent_id)` returns the decrypted LiteLLM virtual key for that pair, cached in process memory for 5 min (LRU 10k entries).
- On LiteLLM `401` the cache entry is dropped and the call is retried once with a freshly loaded key (handles rotation).
- `ChatOpenAI` instances are cached per `(key_id, model, temperature, max_tokens)` for 5 min to reuse HTTP connection pools.

### 3.3 Request metadata sent to LiteLLM

```python
ChatOpenAI(
    base_url=settings.litellm_base_url,      # http://litellm:4000
    api_key=virtual_key,
    model=resolved.model,
    stream_usage=True,
    timeout=httpx.Timeout(connect=5, read=120, write=10, pool=5),
    max_retries=0,                           # Hub retry policy below
    model_kwargs={"user": ctx.user_id_hash},
    extra_headers={"X-Request-Id": ctx.request_id} if ctx.request_id else {},
    extra_body={
        "metadata": {
            "tenant_id": ctx.tenant_id, "agent_id": ctx.agent_id,
            "run_id": ctx.run_id, "request_id": ctx.request_id, "trace_id": ctx.trace_id,
            "tags": [f"tenant:{ctx.tenant_id}", f"agent:{ctx.agent_id}"],
        }
    },
)
```

Spend is attributed by the virtual key (tenant and agent); `request_id` and `run_id` add request-level traceability so a LiteLLM log line can be matched back to the Hub access log or audit entry that triggered it ([LLD 00 section 9a](../00-overview.md#9a-request-id-lifecycle)).

### 3.4 Structured output

`structured()` uses `chat_model.with_structured_output(schema, method="json_schema", include_raw=True)`. If the resolved model does not support JSON schema mode (alias flag `structured: tool_calling`), it uses `method="function_calling"`. On a parse failure it retries once with the validation error appended to the conversation, then raises `StructuredOutputError` (non-retryable at run level).

### 3.5 Usage and cost

```python
class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    llm_calls: int = 0
    cost_usd: float = 0.0     # from LiteLLM response header x-litellm-response-cost when present
```

- Token counts come from `AIMessage.usage_metadata` (streaming enabled with `stream_usage=True`).
- Cost: read from the `x-litellm-response-cost` response header via a response hook; zero if absent. LiteLLM remains the source of truth for spend and budgets.
- After each call the node publishes a `usage` event and merges the result into `RunState.usage`; the Run Manager stores the total on `runs.usage`.

## 4. Data model

No tables of its own. Reads `llm_keys` through `LlmKeyService` (tenant session). Writes nothing besides events.

## 5. Sequence diagrams

### 5.1 Streaming call

```mermaid
sequenceDiagram
  participant N as call_model node
  participant M as ModelClient
  participant K as KeyCache
  participant L as LiteLLM
  participant D as DeltaWriter
  N->>M: stream(ctx, alias, messages, on_token)
  M->>M: resolve alias, check allowed
  M->>K: get(tenant, agent)
  K-->>M: virtual key
  M->>L: POST /chat/completions (stream, metadata)
  loop tokens
    L-->>M: chunk
    M->>D: on_token(text)
    M->>M: cancel check every 0.5 s
  end
  L-->>M: final chunk with usage
  M-->>N: ModelResult(message, usage)
```

### 5.2 Failure handling

```mermaid
sequenceDiagram
  participant M as ModelClient
  participant L as LiteLLM
  M->>L: request
  alt connection error or 502/503/504 before first token
    M->>M: backoff 0.5 s, 1.5 s (max 2 retries)
    M->>L: retry
  else 401
    M->>M: drop cached key, reload once, retry
  else 429 budget exceeded
    M-->>M: raise BudgetExceeded (non-retryable)
  else 429 rate limit
    M->>M: honor Retry-After up to 10 s, 1 retry, then ModelUnavailable
  else 400 content policy
    M-->>M: raise ModelContentFiltered
  else error after streaming started
    M-->>M: raise ModelStreamInterrupted (retryable at run level)
  end
```

## 6. LangGraph

Used by nodes (`nodes/model_call.py`). With tools (R1), `stream(..., tools=registry.to_llm_tools(offered))` binds the offered tool set; the returned `AIMessage.tool_calls` drives the ReAct loop ([LLD 18](../r1/18-react-agent-template.md)).

## 7. Configuration

| Env var | Default | Purpose |
|---------|---------|---------|
| `HUB_LITELLM_BASE_URL` | `http://litellm:4000` | LiteLLM proxy |
| `HUB_MODEL_ALIASES_PATH` | `config/model_aliases.yaml` | Alias map |
| `HUB_LLM_READ_TIMEOUT_S` | 120 | Non-streaming read timeout |
| `HUB_LLM_STREAM_IDLE_TIMEOUT_S` | 60 | Max gap between streamed chunks |
| `HUB_LLM_KEY_CACHE_TTL_S` | 300 | Key cache TTL |

**LiteLLM side (configured in `LLM_AI_GW`):** model groups matching the alias targets, `num_retries`, `fallbacks`, `router_settings`, guardrails per team / key ([LLD 15](../r1/15-guardrails.md)), and spend logging. Each tenant is a LiteLLM team; each (tenant, agent) a virtual key.

## 8. Errors, retries and idempotency

| Error | Code | Retry in client | Run-level class |
|-------|------|-----------------|-----------------|
| Connection / 5xx before first token | `MODEL_UNAVAILABLE` | 2 retries | retryable |
| Stream interrupted after first token | `MODEL_STREAM_INTERRUPTED` | none (tokens already sent) | retryable |
| 401 invalid key | `LLM_KEY_INVALID` | 1 retry after key reload | non-retryable after retry |
| 429 budget | `TENANT_BUDGET_EXCEEDED` | none | non-retryable |
| 429 rate | `MODEL_RATE_LIMITED` | 1 retry within 10 s | retryable |
| 400 content policy | `MODEL_CONTENT_FILTERED` | none | non-retryable |
| 400 prompt longer than the context window | `MODEL_CONTEXT_EXCEEDED` | none | non-retryable; message names the alias and model and quotes the server |
| Other 400 / 4xx | `MODEL_BAD_REQUEST` | none | non-retryable; message quotes the server's reason (first 300 characters) |
| Alias not allowed | `MODEL_ALIAS_NOT_ALLOWED` | none | non-retryable |
| Structured output invalid | `STRUCTURED_OUTPUT_INVALID` | 1 repair attempt | non-retryable |

Provider-level retries and fallbacks happen inside LiteLLM; the Hub retries only failures of the LiteLLM hop itself, to avoid multiplying retries.

## 9. Observability

- **Span:** `hub.llm.call` with `gen_ai.system = "litellm"`, `gen_ai.request.model` (alias target), `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `hub.alias`, `hub.cost_usd`, `hub.litellm_call_id`. No prompt or completion text in spans.
- **Metrics:** `hub_llm_calls_total{alias,status}`, `hub_llm_latency_seconds{alias}` (time to last token), `hub_llm_ttft_seconds{alias}` (time to first token), `hub_llm_tokens_total{alias,direction}`, `hub_llm_cost_usd_total{alias}`.
- **Langfuse:** prompts and completions go to Langfuse only (after redaction), see [LLD 07](07-observability.md).

## 10. Tests and open questions

**Tests**
- Contract tests against a LiteLLM container with a mock provider: streaming, usage, cost header, 401 rotation, 429 budget.
- Alias permission matrix per tenant.
- Structured output repair path.

**Open questions**
1. The local LiteLLM checkout (`LLM_AI_GW/litellm`) exposes the `x-litellm-response-cost` header and the `/team/new`, `/key/generate`, `/key/regenerate` endpoints. Confirm the production deployment runs the same version or newer.
2. Should budget exhaustion fail the run, or fall back to a cheaper alias when the agent spec allows it?

## Direct backend amendment (D-056)

`HUB_LLM_BACKEND` picks the client in `llm/factory.py` for the worker, the knowledge service and therefore the api process's workflow `llm:` steps (`ModelLlmCaller`), the tool executor and the knowledge worker. Both clients subclass `OpenAICompatibleModelClient`, which owns alias resolution, the retry policy (section 5.2), streaming, structured output and embeddings.

| Concern | `litellm` (default) | `direct` |
|---------|---------------------|----------|
| Endpoint | `HUB_LITELLM_BASE_URL` | `HUB_LLM_BASE_URL`, e.g. `http://host.docker.internal:11434/v1` for Ollama |
| Key | Per (tenant, agent) virtual key through `KeyCache`; 401 drops it and retries once | `HUB_LLM_API_KEY` (a placeholder when unset); 401 fails at once with `LLM_KEY_INVALID` |
| Request fields | `user`, `metadata` (section 3.3), `X-Request-Id` | `X-Request-Id` only; `max_tokens` instead of `max_completion_tokens`, which local servers do not document |
| Cost | `x-litellm-response-cost` | Always 0: dollar budgets stop applying, token budgets remain |
| Provisioning | Teams and keys (LLD 01 section 4.6) | `LlmKeyService(provisioning=False)`: ensure, rotate and revoke are no-ops; admin responses carry `llm_key: null` |
| Worker readiness | `/health/liveliness` as `litellm` | `{HUB_LLM_BASE_URL}/models` as `llm` |
| Span `gen_ai.system` | `litellm` | `direct` |

**Alias extra fields.** An alias may carry `extra_body`, a mapping merged into every request body for that alias; the local alias file uses it to send `reasoning_effort: "none"`, which turns thinking off on Ollama's OpenAI-compatible API for models with on/off thinking. On the LiteLLM backend the Hub's `metadata` wins over an alias field of the same name.

**Per-alias endpoint.** In direct mode, an alias may also have `base_url`. Its calls go there instead of to `HUB_LLM_BASE_URL`, with the same key. The client cache key includes the URL. Example: `config/model_aliases.gptoss-mac-vision.yaml` keeps `default` and `fast` on gpt-oss (vLLM) and sends `vision` to LM Studio on the developer Mac (`http://host.docker.internal:1234/v1`).

**Structured output.** Request fields are bound through `with_structured_output(..., **request)`, because keyword arguments given to the `ainvoke` of the sequence it returns never reach the model. With a Pydantic schema the OpenAI SDK parses the JSON itself, so an invalid reply raises inside the call; the client turns that into the section 3.4 repair attempt (the error is appended even when the raw reply is unavailable). A reply cut off at `max_tokens` (`finish_reason: length`) fails with `STRUCTURED_OUTPUT_INVALID` without a second attempt.

| Env var | Default | Purpose |
|---------|---------|---------|
| `HUB_LLM_BACKEND` | `litellm` | `litellm` or `direct` |
| `HUB_LLM_BASE_URL` | - | Direct endpoint; required in direct mode by api, worker, tool-executor, knowledge-worker and protocol-gateway |
| `HUB_LLM_API_KEY` (`_FILE`) | - | Direct endpoint key, when the runtime checks one |
| `HUB_LLM_READ_TIMEOUT_S` / `HUB_LLM_STREAM_IDLE_TIMEOUT_S` | 120 / 60 | Direct mode defaults to 300 / 120 unless set |
| `HUB_MODEL_ALIASES_PATH` | `config/model_aliases.yaml` | `config/model_aliases.local.yaml` points `default`, `fast` and `vision` at `hub-qwen`; `model_aliases.vllm-gptoss.yaml` at gpt-oss on vLLM; `model_aliases.gptoss-mac-vision.yaml` adds a vision model on the Mac |
