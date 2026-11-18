# LLD 12: Tool Executor

**Release:** R1 (container sandbox for code and browser tools in R3). **Status:** Draft, revision 2 (tool-suite amendments).
**HLD component:** Tool Executor. **Patterns:** #72 Idempotent Execution, #73 Circuit Breaker, #70 Retry with Backoff, #66 Sandboxed Execution (process isolation in R1, containers in R3).

## 1. Purpose and scope

**In scope**
- The `tool-executor` process: consumes tool call requests, verifies grants, executes native / MCP / OpenAPI tools, stores results, replies to the caller.
- The `ToolGateway` facade used by api and worker to request execution, wait for the result and request cancellation.
- Idempotency, absolute deadlines, retries, cancellation, circuit breakers, concurrency limits, result storage, scoped caching, egress controls.
- Optional durable artifacts through the existing document service (section 4.9).

**Out of scope**
- Policy decisions ([LLD 11](11-policy-engine.md)); the executor only verifies the grant token.
- Approvals ([LLD 14](14-approvals-hitl.md)).
- Running untrusted code (R3 sandbox). R1 tools are trusted code (native) or remote calls (MCP, OpenAPI).
- Tool-specific behavior of the web tools ([LLD 19](19-web-search.md), [LLD 20](20-web-retrieval.md)).

## 2. Responsibilities and module

```
tools/
  gateway.py          # ToolGateway: create tool_call row, enqueue, await reply, request cancel (api + worker)
  executor/
    main.py           # process bootstrap
    consumer.py       # XREADGROUP hub:tools (group tool-executors)
    runner.py         # verify grant, idempotency, deadline, dispatch to adapter, validate output
    adapters/         # native.py, mcp.py, openapi.py
    breaker.py        # Redis-backed circuit breaker
    limits.py         # per-tool and per-tenant semaphores
    egress.py         # httpx client factory: allowlist, SSRF checks per hop, response caps
    results.py        # inline-first result storage, size accounting
    cache.py          # executor-local scoped TTL cache
    cancel.py         # cancel listener and per-call cancel handles
    credentials.py    # ToolCredentialResolver (metadata first, decrypt on use)
    artifacts.py      # document-service client and artifact store (enabled by HUB_ARTIFACTS_ENABLED)
    sweeper.py        # artifact retention and pending-upload reconciliation
```

**Why a separate process:** credentials are loaded only here, slow or hanging tools cannot exhaust worker run slots, and tool execution scales independently of agent runs.

## 3. Interfaces

### 3.1 ToolGateway (caller side)

```python
class ToolGateway(Protocol):
    async def invoke(self, p: PrincipalLike, caller: Caller, tool: ToolSpec, args: dict, *,
                     idempotency_key: str, grant_token: str, wait_ms: int,
                     exec_context: ExecContext | None = None) -> ToolCallResult: ...
    async def enqueue_approved(self, tenant_id: str, tool_call_id: str) -> None: ...   # after approval
    async def cancel(self, tenant_id: str, tool_call_id: str, reason: CancelReason) -> ToolCall: ...
    async def get(self, tenant_id: str, tool_call_id: str) -> ToolCall: ...

CancelReason = Literal["user", "run", "deadline", "shutdown"]

class ExecContext(BaseModel):
    """Server-authored execution options. Never taken from model output or client args."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: str | None = None        # pin one provider (admin search test, approval-time pin)
    cache: Literal["use", "bypass"] = "use"

class ToolCallResult(BaseModel):
    tool_call_id: str
    status: Literal["succeeded", "failed", "running", "pending_approval", "cancelled"]
    result: Any | None           # inline result; on failure an optional tool-authored error payload
    result_ref: str | None       # artifact id (art_...) when the full result is a stored artifact
    error: ToolError | None
    duration_ms: int | None
```

`invoke` steps:
1. Compute `args_hash` and `exec_context_hash` (`sha256(canonical_json(exec_context))`, empty context hashes `{}`). Insert a `tool_calls` row (`status = queued`, `deadline_at = now + spec.timeout_ms`) with the unique `(tenant_id, idempotency_key)`. On conflict, load the existing row: both hashes must match (otherwise `IDEMPOTENCY_KEY_REUSED`); if finished, return it; if running, wait on it.
2. `XADD hub:tools` with `tool_call_id`, `tenant_id`, `grant_token`, `reply_key`, `deadline_ms`, `request_id`, `traceparent`.
3. `BLPOP hub:toolres:{tool_call_id}` up to `min(wait_ms, deadline - now + 2000)`. On timeout return `status = running` (the direct API answers 202; an agent node keeps waiting until the deadline).

`cancel` steps: a `queued` or `pending_approval` call is moved to `cancelled` with one conditional update (`WHERE status IN ('queued','pending_approval')`). A `running` call whose tool is `interruptible` gets the cancel flag and a pub/sub notice (section 4.7); the executor makes the terminal transition. A `running` call of a non-interruptible tool returns `INVALID_STATE_TRANSITION`.

### 3.2 Stream message

| Field | Notes |
|-------|-------|
| `tool_call_id` | `tcl_...` |
| `tenant_id` | verified against the row and the grant token |
| `grant_token` | from the Policy Engine |
| `reply_key` | `hub:toolres:{tool_call_id}` |
| `deadline_ms` | absolute epoch ms, copied from `tool_calls.deadline_at`. Time spent queued or deferred consumes the budget |
| `request_id` | copied from `tool_calls.request_id` (origin request: the direct invoke call, or the agent run's origin request); bound before any logging ([LLD 00 section 9a](../00-overview.md#9a-request-id-lifecycle)) |
| `traceparent` | trace link |

### 3.3 Adapters

```python
class ToolAdapter(Protocol):
    source: ClassVar[ToolSource]
    async def execute(self, spec: ToolSpec, args: dict, ctx: ToolExecContext) -> Any: ...
```

| Adapter | Behavior |
|---------|----------|
| `NativeAdapter` | Looks up the registered function by `(name, version)`, validates args with the Pydantic model, awaits it |
| `McpAdapter` | Pooled MCP client sessions per `(tenant_id, server_id)` (idle close after 5 min); calls `tools/call`; maps `isError` results to `ToolError(code="TOOL_REMOTE_ERROR")` |
| `OpenApiAdapter` | Builds the HTTP request from `source_config` (method, path template, parameter locations); injects the credential; maps 4xx to non-retryable and 5xx / timeouts to retryable errors |

Every outbound call (`OpenApiAdapter` requests and, where the transport supports custom headers, `McpAdapter` calls) sends `X-Request-Id: <origin request id>` so the target system's own logs can be correlated back to the Hub action that caused the call ([LLD 00 section 9a](../00-overview.md#9a-request-id-lifecycle)). Native tools receive it on `ToolExecContext.request_id` and may forward it at their own discretion.

### 3.4 Execution context for native tools

```python
class ToolExecContext(Protocol):
    tenant_id: str; user_id: str; run_id: str | None; request_id: str | None; tool_call_id: str
    attempt: int
    deadline: float                      # loop.time() value; remaining() = deadline - loop.time()
    exec_context: ExecContext
    http: EgressClientFactory            # http(max_response_bytes=..., pinned_hosts=...) -> httpx.AsyncClient
    credentials: ToolCredentialResolver  # only the spec's credential_refs
    cache: ScopedCache                   # section 4.8
    cancel: CancelHandle                 # section 4.7; always present, only signalled for interruptible tools
    artifacts: ArtifactStore | None      # section 4.9; None when HUB_ARTIFACTS_ENABLED=false
    tenant_settings: TenantSettingsView  # read-only, includes the web block (shared/91)

class ToolCredentialResolver(Protocol):
    def describe(self, name: str) -> CredentialMeta | None: ...   # kind, revision, configured; no decryption
    async def get(self, name: str) -> dict: ...                   # decrypts on first use, cached for the call

class CancelHandle(Protocol):
    def is_set(self) -> bool: ...
    async def wait(self) -> CancelReason: ...
```

Native tools get no database session and no Redis client. Credentials for names outside `spec.credential_refs` (exact names, or a prefix pattern such as `web_*`) raise `TOOL_CREDENTIAL_MISSING` without touching the store. Credential metadata (`describe`) is loaded with the call so tools can choose a configured provider without decrypting every key ([LLD 10 section 3.6](10-tool-registry.md#36-credentials)).

### 3.5 Trusted descriptor capabilities

These fields are part of `ToolSpec` ([LLD 10](10-tool-registry.md#31-toolspec)) and the version hash. Only native tools (code-reviewed) may set non-default values; MCP and OpenAPI tools always use the defaults.

| Field | Default | Effect in the executor |
|-------|---------|------------------------|
| `retry_owner` | `executor` | `tool`: the executor never retries; the tool owns fallback and retries inside its deadline (section 4.2) |
| `interruptible` | `false` | `true`: running calls can be cancelled through the cancel handle (section 4.7) |
| `runtime` | `in_process` | `isolated` is reserved for the R3 sandbox; registering such a tool in R1 fails |
| `max_response_bytes` | 5 MiB | Default response cap for the tool's egress clients (section 4.5) |
| `effect_classifier` | none | Entry point that returns the effect class for given args when it varies per action (section 4.1) |

## 4. Execution algorithm

```mermaid
sequenceDiagram
  participant Q as RedisTools
  participant X as Executor
  participant DB as Postgres
  participant CB as Breaker
  participant T as Target
  participant DS as DocService
  Q->>X: message
  X->>X: verify grant token (sig, exp, tenant, tool, ah, xh, fx)
  X->>DB: load tool_call (tenant session), check args and exec context hashes
  alt status succeeded, failed or cancelled
    X->>X: reply with stored outcome (idempotent)
  else deadline passed
    X->>DB: status=failed TOOL_TIMEOUT (phase queued), no external work
  else queued or running with expired lease
    X->>DB: UPDATE status=running, attempt+1 (conditional)
    X->>CB: allow(tool)?
    alt circuit open
      X->>DB: status=failed TOOL_CIRCUIT_OPEN
    else closed or half-open
      X->>T: execute within remaining deadline, cancel handle armed
      T-->>X: result
      X->>X: validate output_schema, measure serialized bytes
      opt over inline limit and artifacts enabled
        X->>DS: upload result.json (section 4.9)
      end
      X->>DB: terminal update WHERE status=running AND attempt matches
      X->>CB: record outcome
    end
  end
  X->>Q: LPUSH reply_key + EXPIRE 600, XACK
```

### 4.1 Idempotency and grant checks
- The `tool_calls` row is the idempotency record. Keys: `"{run_id}:{llm_tool_call_id}"` for agent calls, `direct:{user_id}:{key}` for direct calls. A replay must match both `args_hash` and `exec_context_hash`.
- The grant token carries `ah` (args hash), `xh` (exec context hash) and `fx` (effect class decided by policy). The executor rejects a mismatch with either stored hash. When the tool has an `effect_classifier`, the executor recomputes the effect class from the unredacted args and rejects a token whose `fx` differs (`TOOL_GRANT_INVALID`, audited).
- A running row has an executor lease (`hub:toolcall:{id}:lease`, TTL = remaining deadline + 30 s). Redelivered messages with a live lease are acknowledged without action; the original executor will reply.
- Non-idempotent tools (`idempotent: false`) that were `running` when an executor crashed are **not** re-executed automatically: they are marked `failed` with `TOOL_OUTCOME_UNKNOWN`, and the caller decides. Idempotent tools are re-executed if the deadline allows.
- Every terminal write is conditional: `UPDATE tool_calls SET status = ... WHERE id = :id AND status = 'running' AND attempt = :attempt`. Zero rows updated means another path (cancel, recovery) already decided the outcome; the executor discards its result and replies with the stored outcome.

### 4.2 Deadlines and retries
- `deadline_at` is fixed when the call is created (or when an approved call is enqueued: `now + timeout_ms`). Queue wait, deferral and retries all consume it.
- Execution runs inside `asyncio.timeout(remaining_ms / 1000)` (seconds, not milliseconds). Expiry fails the call with `TOOL_TIMEOUT` (`details.phase = "queued" | "running"`). Native tools can read `ctx.deadline` to budget their own steps.
- Automatic retry only when `spec.retry_owner == "executor"`, `spec.idempotent` is true and the error is transient (timeout of a single attempt, connection error, HTTP 502/503/504, MCP transport error): up to 2 retries, backoff 250 ms then 1 s, and only when at least 1 s of the deadline remains.
- `retry_owner: tool` (all web tools): the tool performs its own provider fallback ([LLD 19](19-web-search.md)); the executor does not multiply it.

### 4.3 Circuit breaker
- State per tool name in Redis hash `hub:cb:{tool}`: `state`, `failures`, `successes`, `opened_at`, sliding window counts.
- **Opens** when, in the last 60 s with at least 20 calls, the transient-failure ratio is 50 % or more, or after 5 consecutive transient failures.
- **Open** for 30 s, then **half-open**: allows 3 probe calls; all succeed means closed, any failure means open again (with open time doubling up to 5 min).
- Only transient failures count; validation errors, 4xx, `TOOL_CANCELLED`, `TOOL_TARGET_BLOCKED` and `TOOL_RESULT_TOO_LARGE` do not.
- MCP and OpenAPI tools that share an upstream (same server or base URL) share a breaker key `hub:cb:upstream:{host}` in addition to the tool key. Native multi-provider tools record provider health through `hub:cb:upstream:{provider_host}` from inside the tool so one failing provider does not open the tool-level breaker.

### 4.4 Concurrency limits
- Per process: `HUB_EXECUTOR_CONCURRENCY` (default 100) async slots.
- Per tool: optional `max_concurrency` (tenant-wide) enforced with a Redis semaphore (`hub:sem:tool:{tenant}:{tool}`, zset of leases like run slots).
- Per tenant: `max_concurrent_tool_calls` (tenant settings, default 50).
- When a limit is reached the message is deferred (delayed zset `hub:tools:delayed`), not dropped. A deferred call whose deadline passes fails with `TOOL_TIMEOUT` (`phase = "queued"`).

### 4.5 Egress and isolation (R1)
- All outbound HTTP uses `egress.client(...)`:
  - resolves DNS and blocks private, loopback, link-local, CGNAT and metadata ranges unless the host is in the platform allowlist (`HUB_EGRESS_ALLOW_PRIVATE`); a blocked target fails with `TOOL_TARGET_BLOCKED`;
  - follows redirects manually, at most `HUB_EGRESS_MAX_REDIRECTS` (default 3) hops, re-resolving and re-checking every hop; credentials and `Authorization` headers are dropped on any cross-origin hop;
  - enforces TLS for external hosts when `HUB_ENV=prod`;
  - caps the response body at the client's `max_response_bytes` (tool default from the spec, 5 MiB if unset), streaming and aborting once the cap is reached; the tool sees `ResponseTooLarge` and decides whether to truncate or fail;
  - optional `pinned_hosts`: provider clients pass their fixed API hosts so a provider key can never be sent elsewhere, even through a redirect.
- The document service (section 4.9) is reached only through its own trusted-origin client. Its host is not in the tool egress allowlist, so tools cannot fetch it by URL.
- In production the executor container runs as non-root with a read-only filesystem and an egress proxy. Container-per-call sandboxing for code and browser tools is R3.

### 4.6 Result handling (inline first)
- Output is validated against `output_schema` when present; a mismatch fails with `TOOL_OUTPUT_INVALID` (non-retryable).
- The executor serializes the validated result to canonical UTF-8 JSON and measures it. Up to `HUB_TOOL_RESULT_INLINE_MAX_BYTES` (65,536) it is stored in `tool_calls.result`.
- Over the limit:
  - artifacts disabled: the call fails with `TOOL_RESULT_TOO_LARGE` (`details.size_bytes`, `details.limit_bytes`), non-retryable. Nothing is stored outside Postgres;
  - artifacts enabled and the result is at most `HUB_ARTIFACT_MAX_BYTES`: the result is stored as artifact `result.json` (section 4.9), `result` stays null and `result_ref` holds the artifact id;
  - larger than `HUB_ARTIFACT_MAX_BYTES`: `TOOL_RESULT_TOO_LARGE`.
- Tools that can exceed the inline limit on ordinary input must bound their own output and report truncation (`truncated`, `returned_length`, `content_length`), as the web tools do ([LLD 20](20-web-retrieval.md)).
- **Failed calls with a payload:** a native tool may raise `ToolFailure(code, message, retryable, payload)`. The call ends `failed` with `error` set and `result = payload` (bounded by the same inline limit; oversized payloads are dropped). The web tools use this for their OpenClaw-compatible `error` branch so the model sees a structured explanation while the call still counts as a failure ([LLD 18](18-react-agent-template.md)).
- What the model sees is produced later by the ReAct template: truncated to `spec.limits.tool_result_tokens` and wrapped as untrusted data ([LLD 15](15-guardrails.md)).

### 4.7 Cancellation of running calls
- **Request:** `ToolGateway.cancel` sets `hub:toolcall:{id}:cancel = <reason>` (TTL 1 h) and publishes the id on `hub:toolcancel`. Reasons: `user` (direct API), `run` (the owning run was cancelled, [LLD 18](18-react-agent-template.md)), `deadline`, `shutdown`.
- **Delivery:** each executor process subscribes once to `hub:toolcancel` and keeps a map of in-flight `tool_call_id` to `CancelHandle`. The runner also checks the flag before starting and between retries, so a missed pub/sub message only delays cancellation until the next check point.
- **Interruptible tools:** the handle is signalled and the call's task scope is cancelled after a 2 s grace for cooperative cleanup. The executor writes `status = cancelled`, `error.code = TOOL_CANCELLED`, `cancel_reason`, using the conditional terminal update. If the tool finished first, its outcome stands.
- **Non-interruptible tools:** `user` and `run` requests are rejected by the gateway; the call finishes normally (for `run`, the result is recorded but not fed back to the model).
- **Deadline:** the executor's own timeout. Recorded as `failed` with `TOOL_TIMEOUT` and `cancel_reason = deadline`.
- **Shutdown or lease loss:** the attempt is abandoned, not cancelled. No terminal write is made, the lease is released and the message is left unacknowledged so recovery redelivers it (section 4.1 rules apply: idempotent tools re-run, non-idempotent ones become `TOOL_OUTCOME_UNKNOWN`).

### 4.8 Scoped cache
- `ctx.cache` is an executor-local, in-memory TTL cache (not shared across replicas in R1). Tools opt in per call with `await ctx.cache.get_or_set(namespace, key_parts, ttl_s, producer, max_entries=...)`.
- The key prefix is added by the executor and cannot be overridden: `sha256(tool name, tool version, tenant_id, visibility scope, credential revision(s), tenant settings revision (`tenant_settings.version`), tool key parts)`. Visibility scope is `user:{user_id}` by default; a tool may declare `tenant` only for results that cannot depend on the caller. Rotating a credential or changing tenant settings therefore changes the key.
- Each entry keeps the expiry set when it was written. A read with a shorter `ttl_s` also rejects entries older than that TTL; a longer `ttl_s` never extends the stored expiry; `ttl_s = 0` skips both read and write.
- Limits: per-namespace `max_entries` (web tools use 100), a process-wide `HUB_TOOL_CACHE_MAX_ENTRIES` (default 2,000) and `HUB_TOOL_CACHE_MAX_ENTRY_BYTES` (default 262,144); eviction in insertion order; expired entries are dropped on read.
- `exec_context.cache = "bypass"` skips reads and still refreshes the entry.
- Cached values are copies of validated tool output; errors are never cached.

### 4.9 Artifacts through the existing document service
Durable files live in the existing FITSIB document service; Agent Hub keeps only authorization metadata in Postgres. The integration is off by default (`HUB_ARTIFACTS_ENABLED=false`); while off, no doc-service setting is required, `ctx.artifacts` is `None`, and readiness ignores the service.

**Service contract** (frozen from the AMS and main-backend clients; header `X-API-Key: <agent-hub key>`):

| Operation | Request | Response |
|-----------|---------|----------|
| Upload | `POST /internal/documents`, multipart `files`, form `category=agent_hub_tool_artifact`, `visibility=private` | `201`, list of `{id, filename, content_type, size_bytes, visibility, category, s3_key}` |
| Link | `GET /internal/documents/{id}/url?disposition=attachment&ttl=60` | `{url}` (signed) |
| Delete | `DELETE /internal/documents/{id}` | `204`; `404` treated as already deleted |

**Write path (`ArtifactStore.put(name, data, content_type)`)**
1. Reject names outside `^[a-z0-9][a-z0-9._-]{0,63}$` and data over `HUB_ARTIFACT_MAX_BYTES`. Compute size and sha256 in Hub.
2. Insert `tool_artifacts` (`status = pending`, filename `{tool_call_id}__{name}`) in the tenant session.
3. Upload. The receipt must contain exactly one document whose `size_bytes` equals the computed size, `visibility = private` and the expected category; otherwise the artifact is marked `failed` and the call fails with `TOOL_STORAGE_UNAVAILABLE` (the uploaded id, if any, is deleted).
4. Update the row to `stored` with `doc_id` and `expires_at = now + HUB_ARTIFACT_RETENTION_DAYS`. `s3_key` is not stored.
5. Return the artifact id (`art_...`). The `doc_id` and any URL are never returned to tools' callers, clients or the model.

**Read path (`ArtifactStore.read(artifact_id, offset, limit)`, also used by the api download endpoint)**
1. Load the row under tenant RLS; the caller must be able to read the owning tool call ([LLD 13](13-direct-tool-api.md)).
2. Ask for a 60 s signed link, then fetch it from the configured internal origin only (`HUB_DOC_SERVICE_URL`); the link's host is rewritten to that origin and any redirect elsewhere is refused.
3. Verify sha256 on full reads; return the requested slice (`limit` at most 1 MiB for bounded reads). The service has no range reads, so Hub downloads at most `HUB_ARTIFACT_MAX_BYTES` and slices.

**Retention and reconciliation** (`sweeper.py`, one leader via `hub:lock:artifact-sweeper`, every 10 min): `hub_find_due_artifacts()` returns `stored` rows past `expires_at`; each is deleted in the service, then marked `deleted`. `pending` rows older than 1 h are marked `failed`; their files cannot be found because the service has no list endpoint (known gap, [r1-plan](../../implementation/r1-plan.md) section 6).

**Failures:** service timeout (`HUB_DOC_SERVICE_TIMEOUT_S`, default 30 s), 5xx or an invalid receipt give `TOOL_STORAGE_UNAVAILABLE` (retryable under section 4.2 rules). There is no local-disk fallback.

## 5. Data model

`tool_calls` (DDL in [shared/90](../shared/90-data-model.md)): `id`, `tenant_id`, `run_id`, `request_id`, `caller_kind`, `user_id`, `agent_id`, `tool_name`, `tool_version`, `args` (redacted copy), `args_hash`, `exec_context`, `exec_context_hash`, `effect_class`, `idempotency_key`, `status` (`queued`, `pending_approval`, `running`, `succeeded`, `failed`, `cancelled`), `attempt`, `deadline_at`, `result`, `result_ref`, `error`, `cancel_reason`, `approval_id`, timestamps, `duration_ms`. Unique `(tenant_id, idempotency_key)`.

`tool_artifacts`: `id`, `tenant_id`, `tool_call_id`, `run_id`, `user_id`, `name`, `content_type`, `size_bytes`, `sha256`, `doc_id`, `status` (`pending`, `stored`, `deleted`, `failed`), `expires_at`, timestamps. Unique `(tenant_id, tool_call_id, name)`.

Redis: `hub:tools` (stream, group `tool-executors`), `hub:tools:delayed`, `hub:toolres:{id}` (list, 10 min TTL), `hub:toolcall:{id}:lease`, `hub:toolcall:{id}:cancel`, `hub:toolcancel` (pub/sub), `hub:cb:{tool}`, `hub:cb:upstream:{host}`, `hub:sem:tool:{tenant}:{tool}`, `hub:lock:artifact-sweeper`.

## 6. LangGraph

The ReAct `execute_tools` node calls `ToolGateway.invoke` for each allowed call (in parallel) and waits until the call's deadline plus 2 s ([LLD 18](18-react-agent-template.md)). On run cancellation the node calls `ToolGateway.cancel(..., reason="run")` for its interruptible running calls.

## 7. Configuration

| Env var | Default | Purpose |
|---------|---------|---------|
| `HUB_EXECUTOR_CONCURRENCY` | 100 | Async slots per process |
| `HUB_TOOL_RESULT_INLINE_MAX_BYTES` | 65536 | Largest result stored in `tool_calls.result` (serialized UTF-8 JSON) |
| `HUB_TOOL_CACHE_MAX_ENTRIES` | 2000 | Scoped cache size per process |
| `HUB_TOOL_CACHE_MAX_ENTRY_BYTES` | 262144 | Largest cached value |
| `HUB_EGRESS_ALLOW_PRIVATE` | empty | CIDRs / hosts allowed despite SSRF rules (internal CRM) |
| `HUB_EGRESS_PROXY` | empty | Outbound proxy URL |
| `HUB_EGRESS_MAX_REDIRECTS` | 3 | Redirect hops, each re-checked |
| `HUB_GRANT_SIGNING_KEY` | required | Verify grant tokens |
| `HUB_ARTIFACTS_ENABLED` | false | Enables section 4.9 |
| `HUB_DOC_SERVICE_URL` | - | Internal base URL of the document service (required when enabled) |
| `HUB_DOC_SERVICE_API_KEY` (`_FILE`) | - | Agent Hub's own service key (required when enabled; executor and api only) |
| `HUB_DOC_SERVICE_TIMEOUT_S` | 30 | Per request |
| `HUB_ARTIFACT_MAX_BYTES` | 8388608 | Largest artifact (service hard limit is 50 MB) |
| `HUB_ARTIFACT_RETENTION_DAYS` | 30 | `expires_at` for new artifacts |

## 8. Errors, retries and idempotency

| Code | Retryable (auto) | Meaning |
|------|------------------|---------|
| `TOOL_GRANT_INVALID` | no | Token signature, expiry, tenant, args hash, exec context hash or effect class mismatch (security event, audited) |
| `TOOL_TIMEOUT` | if executor-owned and idempotent | Deadline reached (`details.phase`: `queued` or `running`) |
| `TOOL_CIRCUIT_OPEN` | no (caller may retry later) | Breaker open |
| `TOOL_REMOTE_ERROR` | if transient, executor-owned and idempotent | Upstream error |
| `TOOL_ARGS_INVALID` | no | Args failed validation at execution |
| `TOOL_OUTPUT_INVALID` | no | Output schema mismatch |
| `TOOL_OUTCOME_UNKNOWN` | no | Non-idempotent call interrupted by a crash |
| `TOOL_CREDENTIAL_MISSING` | no | Tenant credential not configured, or not declared in `credential_refs` |
| `TOOL_CANCELLED` | no | Running interruptible call cancelled (`details.reason`) |
| `TOOL_UNAVAILABLE` | no | Tool cannot run for this tenant (no configured provider, feature disabled) |
| `TOOL_TARGET_BLOCKED` | no | Egress policy refused the target or a redirect hop |
| `TOOL_RESULT_TOO_LARGE` | no | Serialized result over the inline limit with artifacts disabled, or over `HUB_ARTIFACT_MAX_BYTES` |
| `TOOL_STORAGE_UNAVAILABLE` | if executor-owned and idempotent | Document service failed or returned an invalid receipt |

## 9. Observability

- Spans: `hub.tool.execute` (attributes `hub.tool`, `hub.tool_version`, `hub.tool_source`, `hub.tool_call_id`, `hub.attempt`), linked to the caller's `hub.tool.call` span; child spans `hub.egress.request` (host, status, bytes, redirect hops) and `hub.artifact.upload` / `hub.artifact.read`.
- Metrics: `hub_tool_calls_total{tool,status,caller}`, `hub_tool_duration_seconds{tool}`, `hub_circuit_state{tool}` (0 closed, 1 half-open, 2 open), `hub_tool_deferred_total`, `hub_tool_cancel_total{reason,outcome}`, `hub_tool_result_bytes{tool}` (histogram), `hub_tool_cache_total{tool,result}` (hit, miss, bypass), `hub_egress_blocked_total{reason}`, `hub_artifact_ops_total{op,result}`.
- Audit: `tool.executed` (success / failure / cancelled) with tool, args hash, duration, caller ([LLD 16](16-audit-log.md)); `tool.grant_invalid`.

## 10. Tests and open questions

**Tests**
- Duplicate message delivery executes a tool once; replays with a different exec context are rejected.
- Deadline: a message that waited in the queue past its deadline fails without calling the tool; `asyncio.timeout` receives seconds.
- Retry ownership: a `retry_owner: tool` tool is attempted once by the executor.
- Cancel races: cancel before start, during execution (interruptible), after success (success stands), and shutdown (no terminal write, redelivery).
- Crash during a non-idempotent tool yields `TOOL_OUTCOME_UNKNOWN`, during an idempotent one re-executes.
- Breaker transitions under injected failures.
- SSRF: requests to `169.254.169.254`, `localhost`, private ranges, DNS rebinding, and a redirect chain that ends in a private address; credentials dropped on cross-origin redirect.
- Result sizes: exactly 65,536 bytes stored inline, 65,537 fails with `TOOL_RESULT_TOO_LARGE` when artifacts are disabled; multi-byte characters measured in bytes.
- Cache keys change when the credential revision or tenant config revision changes; two tenants never share an entry.
- Artifacts (mocked document service): upload receipt validation, forged or foreign `artifact_id` rejected, outage gives `TOOL_STORAGE_UNAVAILABLE`, retention delete treats 404 as success, nothing is called while disabled.
- Tampered grant token rejected and audited.

**Open questions**
1. Which internal hosts (CRM, analytics) must be in the private egress allowlist?
2. Should large results be summarized for the model by a cheap model alias, or only truncated (R1 plan: truncate)?
3. Can the document-service owners add list-by-category or an idempotency key, so orphaned uploads can be reconciled?
