# LLD 13: Direct Tool Execution API

**Release:** R1. **Status:** Draft, revision 2 (tool-suite amendments).
**HLD flow:** Direct tool (HLD section 6.6). **Inspiration:** OpenClaw `tools.invoke`.

## 1. Purpose and scope

**In scope**
- Endpoints that let dashboards, the CRM and other clients discover and run tools without an LLM.
- Sync and async invocation, confirmation for destructive tools, approval hand-off, result retrieval.

**Out of scope**
- Tool registration (admin, [LLD 10](10-tool-registry.md)).
- Policy rules ([LLD 11](11-policy-engine.md)) and execution internals ([LLD 12](12-tool-executor.md)).

The guiding rule: a direct call goes through exactly the same schema validation, policy, approval, execution and audit path as an agent tool call. Only the `Caller.kind` differs.

## 2. Responsibilities and module

`agent_hub.api.routers.tools` and `agent_hub.api.routers.tool_calls`; logic in `agent_hub.tools.direct.DirectToolService`.

## 3. Interfaces (HTTP)

| Method | Path | Role | Description |
|--------|------|------|-------------|
| GET | `/v1/tools` | hub.user | Catalog of tools this principal may discover |
| GET | `/v1/tools/{name}` | hub.user | One tool, current version (or `?version=`) |
| POST | `/v1/tools/{name}/invoke` | hub.tool_invoker | Invoke a tool |
| GET | `/v1/tool-calls/{tool_call_id}` | hub.user | Status and result (own calls; admins all) |
| GET | `/v1/tool-calls` | hub.admin | List calls (`tool`, `status`, `user_id`, `run_id` filters) |
| POST | `/v1/tool-calls/{tool_call_id}/cancel` | hub.tool_invoker | Cancel a queued or pending-approval call, or a running call of an interruptible tool |
| GET | `/v1/tool-calls/{tool_call_id}/artifacts` | hub.user | List the call's stored artifacts (same visibility as the call) |
| GET | `/v1/tool-calls/{tool_call_id}/artifacts/{name}` | hub.user | Bounded read (`?offset=&limit=`) or full download of one artifact |

Search provider status and the admin search test live with the search service ([LLD 19](19-web-search.md#7-configuration-and-admin-api)).

### 3.1 Catalog

`GET /v1/tools?tag=crm&q=opportunity&limit=50&cursor=`

```json
{
  "data": [
    {
      "name": "crm.update_opportunity",
      "version": 4,
      "title": "Update opportunity",
      "description": "Update stage, amount or close date of an opportunity.",
      "side_effect": "write",
      "input_schema": { "type": "object", "properties": { "opportunity_id": { "type": "string" }, "stage": { "enum": ["qualify", "propose", "closed_won", "closed_lost"] }, "amount": { "type": "number" } }, "required": ["opportunity_id"], "additionalProperties": false },
      "output_schema": { "type": "object" },
      "tags": ["crm"],
      "invocation": { "allowed": true, "approval": "conditional", "confirm_required": false, "sync_timeout_ms": 25000 }
    }
  ],
  "next_cursor": null
}
```

- Filtered by `PolicyEngine.filter_catalog`: only tools for which the principal has at least one direct-caller allow grant and the required scopes.
- `invocation.approval`: `never`, `conditional` (depends on arguments or constraints), or `always`, so UIs can warn users in advance.
- Schemas are returned as stored so clients can render forms automatically.

### 3.2 Invoke

`POST /v1/tools/{name}/invoke`

Headers: `Idempotency-Key` (required for `write` and `destructive` tools; optional for `read`).

```json
{
  "args": { "opportunity_id": "OPP-120044", "stage": "propose", "amount": 42000 },
  "version": 4,
  "confirm": false,
  "mode": "sync",
  "session_id": "ses_01jd...",
  "reason": "Updated after customer call"
}
```

| Field | Default | Notes |
|-------|---------|-------|
| `args` | required | Validated against `input_schema` (draft 2020-12) |
| `version` | latest active | Pin a version for stable clients |
| `confirm` | false | Must be true for `destructive` tools |
| `mode` | `sync` | `sync`: wait up to `sync_timeout_ms`; `async`: return 202 immediately |
| `session_id` | null | Links the call to a chat session for context and audit |
| `reason` | null | Free text (max 500 chars) stored in audit and shown to approvers |

**Responses**

| Status | Body | When |
|--------|------|------|
| 200 | `{ tool_call_id, status: "succeeded", result, duration_ms }` | Finished within the sync window |
| 200 | `{ tool_call_id, status: "failed", error, result }` | Tool ran and failed (tool-level error, not an API error). `result` is the tool's structured error payload when it has one (for example the web tools' `error` branch), otherwise null |
| 200 | `{ tool_call_id, status: "failed", error: { code: "TOOL_RESULT_TOO_LARGE", details: { size_bytes, limit_bytes } } }` | Result over the inline limit while artifacts are disabled |
| 202 | `{ tool_call_id, status: "running", links }` | Async mode, or sync window exceeded |
| 202 | `{ tool_call_id, status: "pending_approval", approval_id, links }` | Policy requires approval |
| 400 | `TOOL_ARGS_INVALID` with `details.errors` (JSON pointer + message) | Schema validation failed |
| 403 | `TOOL_FORBIDDEN` with `details.reason_code` | Policy deny |
| 404 | `TOOL_NOT_FOUND` | Unknown or invisible |
| 409 | `CONFIRMATION_REQUIRED` | Destructive tool without `confirm: true` |
| 409 | `IDEMPOTENCY_KEY_REUSED` | Same key, different args |
| 428 | `IDEMPOTENCY_KEY_REQUIRED` | Write / destructive without the header |
| 429 | `RATE_LIMITED` | Tool quota or tenant limit |

Results are inline up to 64 KB of serialized JSON ([LLD 12 section 4.6](12-tool-executor.md#46-result-handling-inline-first)). When artifacts are enabled and a result is larger, the response has `result: null`, `result_ref: "art_..."` and `links.artifact` pointing to `/v1/tool-calls/{id}/artifacts/result.json`. No document-service id or URL is ever returned.

### 3.2a Artifacts

Available only when `HUB_ARTIFACTS_ENABLED=true`; otherwise both artifact routes return `501 ARTIFACTS_DISABLED`.

- `GET /v1/tool-calls/{id}/artifacts` returns `{ data: [ { name, content_type, size_bytes, sha256, created_at, expires_at } ] }` for `stored` artifacts.
- `GET /v1/tool-calls/{id}/artifacts/{name}?offset=0&limit=65536` returns the requested byte slice (`limit` at most 1 MiB) with `Content-Range` and the artifact's `Content-Type`. Without `offset` and `limit`, the full artifact is streamed with `Content-Disposition: attachment`.
- Authorization is checked on the tool call first (own calls; `hub.admin` all calls of the tenant), then the artifact row is loaded under tenant RLS. Unknown names, other users' calls and other tenants' ids all return `404 TOOL_CALL_NOT_FOUND`, so artifact ids cannot be probed.
- The api fetches the bytes from the document service server-side ([LLD 12 section 4.9](12-tool-executor.md#49-artifacts-through-the-existing-document-service)). A service failure returns `503 STORAGE_UNAVAILABLE`; an expired or deleted artifact returns `410 ARTIFACT_EXPIRED`.

### 3.3 Tool call resource

`GET /v1/tool-calls/{id}`

```json
{
  "id": "tcl_01jd...",
  "tool": "crm.update_opportunity",
  "version": 4,
  "caller": { "kind": "direct", "user_id": "u-4821", "client_app": "crm" },
  "request_id": "req_01jd...",
  "status": "succeeded",
  "args": { "opportunity_id": "OPP-120044", "stage": "propose", "amount": 42000 },
  "result": { "updated": true },
  "error": null,
  "approval_id": null,
  "created_at": "...", "started_at": "...", "finished_at": "...", "duration_ms": 412
}
```

`args` are returned redacted according to the tool's `redact_paths` (for example card numbers). `request_id` is the origin request: the `/v1/tools/{name}/invoke` call for a direct invocation, or the run's origin request id for an agent tool call ([LLD 00 section 9a](../00-overview.md#9a-request-id-lifecycle)). Completion events are available to webhook subscribers as `tool_call.completed` / `tool_call.failed` ([LLD 17](17-async-jobs-webhooks.md)).

## 4. Data model

Uses `tool_calls`, `approvals`, `audit_log` (DDL in [shared/90](../shared/90-data-model.md)). The `Idempotency-Key` is stored in `tool_calls.idempotency_key` with key scope `direct:{user_id}:{key}`, so two users cannot collide.

## 5. Sequence diagrams

### 5.1 Sync success

```mermaid
sequenceDiagram
  participant C as Client
  participant A as HubAPI
  participant TR as ToolRegistry
  participant PE as PolicyEngine
  participant GW as ToolGateway
  participant X as ToolExecutor
  C->>A: POST /v1/tools/crm.get_account/invoke
  A->>TR: get(tool)
  A->>A: validate args vs input_schema
  A->>PE: check(principal, direct, tool, args)
  PE-->>A: allow + grant token
  A->>GW: invoke(wait_ms=sync_timeout)
  GW->>X: XADD hub:tools
  X-->>GW: reply (result)
  GW-->>A: succeeded
  A-->>C: 200 result
```

### 5.2 Approval required

```mermaid
sequenceDiagram
  participant C as Client
  participant A as HubAPI
  participant PE as PolicyEngine
  participant AP as Approvals
  participant GW as ToolGateway
  C->>A: POST invoke (destructive, confirm true)
  A->>PE: check
  PE-->>A: require_approval
  A->>GW: create tool_call (pending_approval)
  A->>AP: create approval (kind tool_call)
  A-->>C: 202 pending_approval (approval_id)
  Note over AP: approver decides later (LLD 14)
  AP->>GW: enqueue_approved (new grant token)
  GW->>GW: executes, then webhook tool_call.completed
```

### 5.3 Sync window exceeded

```mermaid
sequenceDiagram
  participant C as Client
  participant A as HubAPI
  participant GW as ToolGateway
  C->>A: POST invoke (mode sync)
  A->>GW: invoke(wait_ms=25000)
  GW-->>A: running (no reply yet)
  A-->>C: 202 running, links.self
  C->>A: GET /v1/tool-calls/{id}
  A-->>C: succeeded + result
```

## 6. LangGraph

Not applicable.

## 7. Configuration

Per-tool `sync_timeout_ms` (default 25 s, kept below typical gateway timeouts of 30 s). Tenant settings: `approval_mode_direct`, `tool_rate_limits` ([LLD 11](11-policy-engine.md)).

## 8. Errors, retries and idempotency

- Clients retry with the same `Idempotency-Key`; the Hub returns the existing call (and waits again in sync mode).
- Cancelling a `queued` or `pending_approval` call returns `200` with `status: cancelled` (one conditional update).
- Cancelling a `running` call of an `interruptible` tool (all web tools) returns `202` with the current status; the executor records `cancelled` with `TOOL_CANCELLED`, or the call finishes first and its outcome stands ([LLD 12 section 4.7](12-tool-executor.md#47-cancellation-of-running-calls)). Clients poll `GET /v1/tool-calls/{id}`.
- Cancelling a `running` call of a non-interruptible tool, or a finished call, returns `422 INVALID_STATE_TRANSITION`.

## 9. Observability

- Metric `hub_tool_calls_total{caller="direct"}` and `hub_direct_invoke_sync_overflow_total`.
- Audit entries: `tool.invoke_requested`, `tool.denied`, `tool.executed` with `reason` and `client_app`.

## 10. Tests and open questions

**Tests**
- Schema validation error format for nested fields.
- Each response status in the table.
- Idempotency: same key and args return the same `tool_call_id`; different args return 409.
- Large results: `TOOL_RESULT_TOO_LARGE` with artifacts disabled; with artifacts enabled, `result_ref` plus bounded reads, and another user's or tenant's call returns 404.
- Cancel: queued (200), running interruptible (202 then `cancelled`), running non-interruptible (422), finished (422).

**Open questions**
1. Do dashboards need batch invocation (`POST /v1/tools:batch`) in R1?
2. Should `read` tools also require `Idempotency-Key` for consistent client behavior?
