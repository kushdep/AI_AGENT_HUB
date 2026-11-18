# LLD 10: Tool & Skill Registry

**Release:** R1 (skills catalog in R2). **Status:** Draft, revision 2 (tool-suite amendments).
**HLD component:** Tool & Skill Registry. **Patterns:** #1 Tool Use, #65 Least-Privilege Tool Access, #67 Schema-Constrained Output, #79 Plugin Architecture (native tools).

## 1. Purpose and scope

**In scope**
- The `ToolSpec` model: identity, schemas, side-effect class, approval and execution hints.
- Three tool sources: native Python tools, MCP servers, OpenAPI operations.
- Registration, versioning, sync from MCP / OpenAPI sources, tenant visibility.
- Tool credentials (stored per tenant, injected only at execution).
- Offered tools (frozen per agent version) vs callable tools (policy per call).
- Conversion to LLM tool definitions.

**Out of scope**
- Authorization decisions ([LLD 11](11-policy-engine.md)).
- Execution ([LLD 12](12-tool-executor.md)).
- Skills (`SKILL.md`-style on-demand instructions) arrive in R2 with the Context Engine.

## 2. Responsibilities and module

```
tools/
  spec.py              # ToolSpec, SideEffect, ToolSource
  registry.py          # ToolRegistry (Postgres + in-process cache)
  llm_format.py        # ToolSpec -> OpenAI tool JSON
  native/
    decorator.py       # @hub_tool
    loader.py          # entry-point discovery, sync to DB at startup
    builtin/           # hub.echo, hub.time_now; web.* tools (LLD 19, LLD 20)
  sources/
    mcp_source.py      # MCP server discovery and sync
    openapi_source.py  # OpenAPI import
  credentials.py       # ToolCredentialStore (encrypted)
```

## 3. Interfaces

### 3.1 ToolSpec

```python
class SideEffect(StrEnum):
    READ = "read"                 # no state change in any system
    WRITE = "write"               # changes state, reversible or low impact
    DESTRUCTIVE = "destructive"   # deletes, sends externally, financial impact

class ToolSource(StrEnum):
    NATIVE = "native"; MCP = "mcp"; OPENAPI = "openapi"

class ToolSpec(BaseModel):
    id: str                          # tsp_...
    tenant_id: str | None            # None = platform tool, visible to all tenants
    name: str                        # dotted: crm.update_opportunity
    version: int                     # increments on any schema or behavior change
    title: str
    description: str                 # shown to the model; max 1,024 chars
    source: ToolSource
    input_schema: dict               # JSON Schema draft 2020-12, type=object
    output_schema: dict | None
    side_effect: SideEffect
    requires_approval: Literal["never", "policy", "always"] = "policy"
    scopes: list[str] = []           # required scopes, e.g. ["crm:write"]
    timeout_ms: int = 15000          # max 300000
    idempotent: bool = False         # safe to retry automatically
    sync_timeout_ms: int = 25000     # direct API waits this long before returning 202
    max_concurrency: int | None = None   # tenant-wide concurrent calls (LLD 12)
    redact_paths: list[str] = []     # JSON pointers redacted in stored and displayed args
    approver_roles: list[str] | None = None   # None = ["hub.approver"] (LLD 14)
    tags: list[str] = []
    credential_refs: list[str] = []  # tenant credentials the tool may use: exact names or a prefix
                                     # pattern ("web_*", native only); MCP / OpenAPI: at most one exact name
    source_config: dict = {}         # MCP server id + tool name, or OpenAPI operation details
    status: Literal["active", "deprecated", "disabled"] = "active"
    # Trusted execution capabilities (LLD 12 section 3.5); non-default values only for native tools
    retry_owner: Literal["executor", "tool"] = "executor"
    interruptible: bool = False
    runtime: Literal["in_process", "isolated"] = "in_process"   # "isolated" reserved for R3
    max_response_bytes: int | None = None                        # egress cap, default 5 MiB
    effect_classifier: str | None = None                         # entry point name, native only
```

**Validation rules (registration time)**
- `input_schema` must be an object schema with `additionalProperties: false`, no remote `$ref`, depth at most 8, and at most 64 properties.
- `name` matches `^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$`, contains no `__` (reserved for the LLM name mapping, section 3.8), max 64 chars, unique per `(tenant_id, name, version)`.
- A tenant tool cannot shadow a platform tool name.
- `side_effect` is mandatory; MCP and OpenAPI tools default to `write` unless explicitly overridden by an admin (safe default). With an `effect_classifier`, `side_effect` is the most severe class the classifier can return (used for catalog display and publish checks).
- Execution capabilities (`retry_owner`, `interruptible`, `runtime`, `max_response_bytes`, `effect_classifier`) come only from the `@hub_tool` decorator. Admin payloads, MCP overrides and OpenAPI imports that set them are rejected with `TOOL_SPEC_INVALID`. `runtime: isolated` is rejected in R1.
- The capabilities are part of `schema_hash`, so changing them creates a new version.

### 3.2 Registry

```python
class ToolRegistry(Protocol):
    async def get(self, tenant_id: str, name: str, version: int | None = None) -> ToolSpec: ...
    async def list(self, tenant_id: str, *, tags: list[str] | None = None, q: str | None = None,
                   cursor: str | None = None, limit: int = 50) -> Page[ToolSpec]: ...
    async def resolve_offered(self, tenant_id: str, refs: list[ToolRef]) -> list[ToolSpec]: ...
    async def upsert(self, spec: ToolSpec, actor: Principal) -> ToolSpec: ...      # admin
    async def set_status(self, tenant_id: str | None, name: str, status: str, actor: Principal) -> None: ...

class ToolRef(BaseModel):
    name: str          # exact name or prefix pattern "crm.*"
    version: int | None = None   # None = latest active at publish time
```

- **Visibility:** a tenant sees platform tools (`tenant_id IS NULL`) and its own tools. Disabled tools are invisible; deprecated tools stay callable by agent versions that froze them.
- **Cache:** in-process TTL 30 s keyed by `(tenant_id, name, version)`; invalidated by `PUBLISH hub:registry:invalidate {tenant_id, name}`.

### 3.3 Native tools

```python
class GetAccountArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(pattern=r"^ACC-\d{6}$", description="CRM account id")

@hub_tool(name="crm.get_account", side_effect=SideEffect.READ, scopes=["crm:read"],
          timeout_ms=5000, idempotent=True, credential_refs=["crm_api"])
async def get_account(args: GetAccountArgs, ctx: ToolExecContext) -> AccountOut:
    ...
```

- The input schema is generated from the Pydantic model; the output schema from the return type.
- `ToolExecContext` ([LLD 12 section 3.4](12-tool-executor.md#34-execution-context-for-native-tools)) gives `tenant_id`, `user_id`, `run_id`, `request_id` (origin request, [LLD 00 section 9a](../00-overview.md#9a-request-id-lifecycle)), `tool_call_id`, the deadline, an egress-policy HTTP client factory, a credential resolver limited to `credential_refs`, the scoped cache, the cancel handle and (when enabled) the artifact store. It deliberately has no database session.
- Native tools are discovered from the `agent_hub.tools` entry-point group and synced as platform tools at `api` startup (version bumps when the schema hash changes).

### 3.4 MCP source

- `mcp_servers` rows: `name`, `transport` (`streamable_http` or `sse`; `stdio` not allowed for tenant servers), `url`, `credential_ref`, `tool_overrides` (per-tool `side_effect`, `requires_approval`, `scopes`, `enabled`).
- Sync (admin action or every 6 h): connect with the MCP SDK, call `tools/list`, upsert each enabled tool as `mcp.<server_name>.<tool_name>` with `source_config = {server_id, tool_name}`. Schema changes bump the version; tools removed upstream become `deprecated`.
- LiteLLM's MCP gateway can be registered as one MCP server; the Hub still applies its own policy (decision in HLD risk "Tool policy ownership").

### 3.5 OpenAPI source

- Admin imports an OpenAPI 3.x document with an operation allowlist. Each operation becomes `api.<service>.<operationId>`.
- `input_schema` merges path, query and body parameters into one object; `source_config` keeps the HTTP mapping (method, path template, parameter locations, base URL).
- Default side effect: `GET`/`HEAD` = `read`, others = `write`; admins must explicitly mark `destructive` operations.

### 3.6 Credentials

```python
class CredentialMeta(BaseModel):
    name: str
    kind: CredentialKind
    revision: int                 # increments on every put; part of cache keys (LLD 12 section 4.8)
    configured: bool = True
    updated_at: datetime

class ToolCredentialStore(Protocol):
    async def put(self, tenant_id: str, name: str, kind: CredentialKind, secret: dict, actor: Principal) -> CredentialMeta: ...
    async def describe(self, tenant_id: str, names: list[str]) -> dict[str, CredentialMeta]: ...  # no ciphertext read
    async def get(self, tenant_id: str, name: str) -> dict: ...   # executor only
```

Kinds: `api_key` (header name + value), `bearer`, `basic`, `oauth2_client_credentials` (token cached in executor memory until expiry). Secrets are AES-256-GCM encrypted in `tool_credentials`; only the tool-executor process loads them. Credentials never appear in tool specs, model context, events or logs.

- `describe` reads only metadata columns, so api (search status, catalog availability) and executor can check which providers are configured without decrypting anything.
- In the executor, `ToolCredentialResolver` ([LLD 12](12-tool-executor.md#34-execution-context-for-native-tools)) wraps the store per call: `describe` for all of the spec's `credential_refs` up front, `get` only for the credential the tool actually uses.

### 3.7 Offered vs callable

- **Offered:** an agent spec lists `tools: [ToolRef...]`. When an agent version is published, refs are resolved to concrete `(name, version)` pairs and frozen into `agent_versions.resolved_tools`. The model always sees the same tool definitions for that version, which keeps prompts stable and cacheable.
- **Callable:** every call (agent or direct) goes through `PolicyEngine.check` ([LLD 11](11-policy-engine.md)). A tool can be offered but not callable for a given user (the model receives a structured "not permitted" tool result).
- Agent versions are published through `POST /v1/agents` admin endpoints in R1 (minimal registry); the full Agent Registry arrives in R2.

### 3.8 LLM format

`to_llm_tools(specs)` produces OpenAI tool definitions: `name` with dots replaced by `__` (providers restrict characters; the mapping is reversible because Hub names cannot contain `__`), `description`, `parameters = input_schema`. Descriptions are prefixed with the side-effect class (`[read]`, `[write]`) to help the model plan. For example `web.search` is offered to the model as `web__search`.

### 3.9 Availability at call time

The offered set is frozen at publish time, but a tool can be offered and still not runnable for a tenant (for example `web.search` with no configured provider). Availability is checked when the call executes, not when the version is published: the tool fails with `TOOL_UNAVAILABLE` and a short reason the model can relay. Publishing never depends on tenant credentials, so credential changes never require republishing an agent.

## 4. Data model

Tables (DDL in [shared/90](../shared/90-data-model.md)): `tool_specs`, `mcp_servers`, `tool_credentials`; agent versions gain `resolved_tools jsonb`. `tool_specs` uses RLS with an extra platform clause: `USING (tenant_id IS NULL OR tenant_id = current_setting('app.tenant_id', true))` for `SELECT`, and tenant-only for writes; platform tools are written by `hub_platform`.

## 5. Sequence diagrams

### 5.1 MCP sync

```mermaid
sequenceDiagram
  participant AD as TenantAdmin
  participant A as HubAPI
  participant S as McpSource
  participant M as McpServer
  participant DB as Postgres
  AD->>A: POST /v1/mcp-servers/{id}/sync
  A->>S: sync(server)
  S->>M: initialize + tools/list
  M-->>S: tools
  loop each tool
    S->>S: apply overrides, validate schema
    S->>DB: upsert tool_specs (version bump if schema hash changed)
  end
  S->>DB: mark missing tools deprecated
  S-->>A: summary (added, updated, deprecated)
```

### 5.2 Publishing an agent version (offered set)

```mermaid
sequenceDiagram
  participant AD as Admin
  participant A as HubAPI
  participant TR as ToolRegistry
  participant DB as Postgres
  AD->>A: POST /v1/agents/{id}/versions (spec with tools refs)
  A->>TR: resolve_offered(refs)
  TR-->>A: concrete tool specs
  A->>A: validate: all refs resolved, no disabled tools, side effects vs autonomy
  A->>DB: INSERT agent_versions (spec, resolved_tools)
```

## 6. LangGraph

Not applicable directly; the ReAct template binds `resolved_tools` to the model ([LLD 18](18-react-agent-template.md)).

## 7. Configuration

Admin endpoints (role `hub.admin`; platform tools via `/admin/v1` with `hub.platform_admin`):

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/v1/tool-specs` | Register or update a tenant tool (OpenAPI-imported or custom) |
| PATCH | `/v1/tool-specs/{name}` | Change status or overrides |
| POST | `/v1/mcp-servers` | Register an MCP server |
| POST | `/v1/mcp-servers/{id}/sync` | Sync tools |
| POST | `/v1/openapi-imports` | Import operations from an OpenAPI document |
| PUT | `/v1/tool-credentials/{name}` | Create or replace a credential (write-only) |
| POST | `/v1/agents`, `/v1/agents/{id}/versions` | Minimal agent registration and publishing (R1) |

The read-side catalog for clients is in [LLD 13](13-direct-tool-api.md); grant management (`/v1/tool-grants`) is in [LLD 11](11-policy-engine.md). Schemas: [shared/91](../shared/91-config-and-specs.md).

## 8. Errors, retries and idempotency

| HTTP | Code | When |
|------|------|------|
| 400 | `TOOL_SPEC_INVALID` | Schema rule violated (`details.errors`) |
| 409 | `TOOL_NAME_CONFLICT` | Shadowing a platform tool, or duplicate version |
| 404 | `TOOL_NOT_FOUND` | Unknown or invisible tool |
| 502 | `MCP_SYNC_FAILED` | MCP server unreachable or protocol error |

Sync and upsert are idempotent: the schema hash decides whether a new version is created.

## 9. Observability

- Metrics: `hub_tool_specs{source,status}` (gauge), `hub_mcp_sync_total{result}`.
- Audit: tool spec create / update / status change, credential put (never the value), MCP sync results ([LLD 16](16-audit-log.md)).

## 10. Tests and open questions

**Tests**
- Schema validation edge cases (remote refs, deep nesting, `additionalProperties`).
- Name mapping round-trip for LLM tool names.
- Capability fields: rejected from admin, MCP and OpenAPI payloads; a change bumps the version.
- `describe` returns revision and kind without reading `secret_ciphertext`; `put` increments the revision.
- MCP sync against a test MCP server: add, change schema, remove.
- Visibility: tenant A cannot see tenant B tools; both see platform tools.

**Open questions**
1. Which CRM and internal APIs become the first native or OpenAPI tools for R1?
2. Should tenant admins be allowed to register their own MCP servers in R1, or platform admins only until the R3 sandbox exists?
