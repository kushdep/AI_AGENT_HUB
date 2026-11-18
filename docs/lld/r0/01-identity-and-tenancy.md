# LLD 01: Identity and Tenancy

**Release:** R0. **Status:** Draft.
**HLD components:** Identity Context Adapter, Tenant Config & Quotas, LiteLLM key mapping.
**Decisions:** D-022 (shared Postgres + RLS), D-023 / D-026 (gateway service token + identity headers), D-027 (separate partner ingress), D-028 (key per tenant per agent).

## 1. Purpose and scope

**In scope**
- Verifying that a request came from the API gateway (service token).
- Turning gateway identity headers into a `Principal`.
- Resolving the AMS tenant id to an internal tenant and enforcing tenant status.
- Mapping AMS roles to Hub roles and scopes.
- Postgres row-level security (RLS) pattern and tenant session handling.
- Tenant settings (limits) and LiteLLM team / key provisioning per tenant and agent.

**Out of scope**
- Talking to AMS (the gateway does that).
- Partner authentication for A2A / MCP / events (R3). R0 only reserves the `/partner/v1` prefix on a separate listener that returns `501`.
- Per-tool authorization (R1, [LLD 11](../r1/11-policy-engine.md)).

## 2. Responsibilities and modules

| Module | Responsibility |
|--------|----------------|
| `agent_hub.identity.verifiers` | `ServiceTokenVerifier` implementations |
| `agent_hub.identity.headers` | Parse and validate identity headers |
| `agent_hub.identity.principal` | `Principal` model and contextvar |
| `agent_hub.identity.roles` | AMS role to Hub role and scope mapping |
| `agent_hub.api.deps.auth` | FastAPI dependency that ties it together |
| `agent_hub.tenancy.resolver` | AMS tenant id to internal tenant, with cache |
| `agent_hub.tenancy.settings` | Tenant settings read and cache |
| `agent_hub.tenancy.llm_keys` | LiteLLM team and key provisioning, rotation, decryption |
| `agent_hub.store.session` | `tenant_session()` that sets `app.tenant_id` |

## 3. Request contract with the API gateway

| Header | Required | Format | Notes |
|--------|----------|--------|-------|
| `Authorization` | yes | `Bearer <service token>` | Identifies the gateway, not the user |
| `X-Tenant-Id` | yes | 1-128 chars, `[A-Za-z0-9._:-]` | AMS tenant identifier |
| `X-User-Id` | yes for user APIs | 1-256 chars | AMS user identifier; for service callers use `svc:<name>` |
| `X-Roles` | yes | comma-separated, max 64 roles | AMS roles, mapped by `config/role_mapping.yaml` |
| `X-Request-Id` | no | 1-128 chars, `^[A-Za-z0-9._:-]+$` | Generated as `req_<ULID>` if absent or malformed; echoed in responses |
| `X-Client-App` | no | `[a-z0-9-]{1,64}` | Logical client (for example `sales-dashboard`, `crm`); used for routing rules and metrics |

A malformed `X-Request-Id` (wrong charset or over 128 chars) is treated as absent: the Hub generates its own and logs `request_id_rejected: true` with the first 32 characters of the offending value, so a client cannot inject control characters or oversized values into logs. The full lifecycle (generation, storage, propagation, forwarding) is in [LLD 00 section 9a](../00-overview.md#9a-request-id-lifecycle).

**Requirements on the gateway (to confirm with the gateway team)**
1. Strip any client-supplied `X-Tenant-Id`, `X-User-Id`, `X-Roles`, `X-Client-App` before setting its own values.
2. Do not buffer `text/event-stream` responses; keep idle connections open at least 120 s.
3. Only the gateway network can reach the Hub `api` listener.

## 4. Interfaces

### 4.1 Service token verification

```python
class ServiceTokenVerifier(Protocol):
    async def verify(self, token: str) -> GatewayIdentity:
        """Raise UnauthenticatedError if the token is not a valid gateway token."""

@dataclass(frozen=True)
class GatewayIdentity:
    gateway_id: str          # e.g. "api-gateway-prod"
    token_id: str | None     # kid or token hash prefix, for audit
```

Two implementations, selected by `HUB_IDENTITY_VERIFIER`:

| Implementation | Config | Verification |
|----------------|--------|--------------|
| `SharedSecretVerifier` | `HUB_GATEWAY_TOKEN_HASHES` (comma-separated SHA-256 hex, supports current + next for rotation), `HUB_GATEWAY_ID` | SHA-256 the presented token and compare with each configured hash using `hmac.compare_digest` |
| `JwksVerifier` | `HUB_GATEWAY_JWKS_URL`, `HUB_GATEWAY_ISSUER`, `HUB_GATEWAY_AUDIENCE` (default `agent-hub`), `HUB_GATEWAY_ALLOWED_SUBJECTS` | Verify signature (RS256 / ES256), `iss`, `aud`, `exp` (60 s leeway), `sub` in allowed list. JWKS cached for 10 min, refreshed on unknown `kid` (at most once per minute) |

### 4.2 Principal

```python
class HubRole(StrEnum):
    USER = "hub.user"                 # chat, own sessions, read tools
    TOOL_INVOKER = "hub.tool_invoker" # direct tool invocation (R1)
    APPROVER = "hub.approver"         # decide approvals (R1)
    ADMIN = "hub.admin"               # tenant admin: settings, grants, webhooks, audit
    PLATFORM_ADMIN = "hub.platform_admin"  # /admin/v1, platform tenant only

@dataclass(frozen=True)
class Principal:
    tenant_id: str            # internal "ten_..."
    tenant_external_id: str   # X-Tenant-Id as sent by the gateway
    user_id: str              # X-User-Id
    roles: frozenset[HubRole]
    scopes: frozenset[str]    # derived from roles (used by the Policy Engine in R1)
    client_app: str | None
    request_id: str
    gateway_id: str

current_principal: ContextVar[Principal]
```

### 4.3 Role mapping

`config/role_mapping.yaml` maps AMS roles to Hub roles and Hub roles to scopes. Unknown AMS roles are ignored. A principal with no Hub role gets `403 FORBIDDEN`.

```yaml
ams_roles:
  "crm.user": [hub.user]
  "crm.sales_ops": [hub.user, hub.tool_invoker]
  "crm.manager": [hub.user, hub.tool_invoker, hub.approver]
  "tenant.admin": [hub.user, hub.tool_invoker, hub.approver, hub.admin]
  "platform.operator": [hub.platform_admin]
role_scopes:
  hub.user: [runs:write, runs:read, tools:read]
  hub.tool_invoker: [tools:invoke]
  hub.approver: [approvals:decide]
  hub.admin: [tenant:admin, audit:read, webhooks:write, grants:write]
  hub.platform_admin: [platform:admin]
```

### 4.4 FastAPI dependency

```python
async def require_principal(request: Request) -> Principal: ...
def require_role(*roles: HubRole) -> Callable[..., Awaitable[Principal]]: ...
```

`require_principal` runs on every `/v1` and `/admin/v1` route except `/healthz`, `/readyz` and `/metrics` (those are served on a separate internal port, see [shared/92](../shared/92-deployment-compose.md)).

### 4.5 Tenant resolution and settings

```python
class TenantResolver(Protocol):
    async def resolve(self, external_id: str) -> TenantRef:  # raises TenantNotProvisioned
        ...

@dataclass(frozen=True)
class TenantRef:
    tenant_id: str
    status: Literal["active", "suspended", "deleted"]

class TenantSettingsService(Protocol):
    async def get(self, tenant_id: str) -> TenantSettings: ...
    async def update(self, tenant_id: str, patch: TenantSettingsPatch, actor: Principal) -> TenantSettings: ...
```

Resolution uses an in-process LRU (10k entries, 60 s TTL) in front of `SELECT id, status FROM tenants WHERE external_ref = $1` (the `tenants` table is not tenant-scoped; see section 5). Suspended tenants get `403 TENANT_SUSPENDED`.

`TenantSettings` (schema in [shared/91](../shared/91-config-and-specs.md)):

| Field | Default | Used by |
|-------|---------|---------|
| `max_concurrent_runs` | 20 | Run Manager admission |
| `max_queued_runs` | 200 | Run Manager admission |
| `max_runs_per_minute` | 120 | Run Manager rate limit |
| `max_run_duration_s` | 900 | Worker timeout |
| `default_model_alias` | `default` | Model Client |
| `allowed_model_aliases` | `["default", "fast"]` | Model Client |
| `approval_mode` (R1) | `approver_role` | Approvals |
| `event_retention_days` | 30 | Event archiver |

R1 adds `approval_mode_direct`, `approval_ttl_s`, `tool_rate_limits`, `max_concurrent_tool_calls`, `quota_fail_mode`, `guardrails_baseline`, `max_webhooks`, `max_job_duration_s`, plus retention and `trace_content` fields; the full schema with defaults is in [shared/91 section 4](../shared/91-config-and-specs.md).

### 4.6 LiteLLM key provisioning

```python
class LlmKeyService(Protocol):
    async def ensure_team(self, tenant_id: str) -> str: ...                       # LiteLLM team_id
    async def ensure_key(self, tenant_id: str, agent_id: str) -> LlmKeyRef: ...   # idempotent
    async def rotate_key(self, tenant_id: str, agent_id: str) -> LlmKeyRef: ...
    async def revoke_key(self, tenant_id: str, agent_id: str) -> None: ...
    async def get_secret(self, tenant_id: str, agent_id: str) -> str: ...         # decrypted, cached
```

LiteLLM admin calls use the LiteLLM master key (`HUB_LITELLM_ADMIN_KEY`), only from the `api` process for admin endpoints.

| Step | LiteLLM call | Payload highlights |
|------|--------------|--------------------|
| Create team | `POST /team/new` | `team_alias = tenant_id`, `max_budget`, `budget_duration`, `metadata.tenant_id` |
| Create key | `POST /key/generate` | `team_id`, `key_alias = "{tenant_id}:{agent_id}"`, `models` (from allowed aliases), `max_budget`, `rpm_limit`, `tpm_limit`, `metadata {tenant_id, agent_id}` |
| Rotate | `POST /key/regenerate` (or generate + `POST /key/delete` if unavailable) | old key kept valid for 10 min grace |
| Revoke | `POST /key/delete` | |

Keys are stored encrypted in `llm_keys` (AES-256-GCM, see [LLD 00 section 10](../00-overview.md)). The Model Client caches decrypted keys in process memory for 5 min. Keys are never written to Redis or logs.

## 5. Data model

Canonical DDL is in [shared/90-data-model.md](../shared/90-data-model.md). Tables owned here:

| Table | Tenant-scoped (RLS) | Purpose |
|-------|---------------------|---------|
| `tenants` | no (platform table) | `id`, `external_ref` (unique), `name`, `status`, timestamps |
| `tenant_settings` | yes | one row per tenant, `settings jsonb`, `version` |
| `llm_keys` | yes | `(tenant_id, agent_id)` unique, `litellm_team_id`, `key_alias`, `key_ciphertext`, `status`, `rotated_at` |

### 5.1 Row-level security pattern

Applied by migration to every tenant-scoped table.

```sql
ALTER TABLE runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE runs FORCE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON runs
  USING (tenant_id = current_setting('app.tenant_id', true))
  WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
```

- `current_setting(..., true)` returns `NULL` when the variable is unset, so the predicate is false and no rows are visible (fail closed).
- Database roles:

| Role | Used by | Rights |
|------|---------|--------|
| `hub_owner` | migrations only | owns tables, `BYPASSRLS` not granted (owner is subject to `FORCE`) |
| `hub_app` | api, worker, webhook-dispatcher | DML on tenant tables, subject to RLS; `SELECT` on `tenants` |
| `hub_executor` (R1) | tool-executor | `hub_app` rights plus `SELECT` on `tool_credentials.secret_ciphertext` |
| `hub_platform` | `/admin/v1` handlers | `BYPASSRLS`, separate connection pool, every use audited |
| `hub_lg` | worker only | owns schema `lg` (LangGraph checkpoints) |

- **Session helper:**

```python
@asynccontextmanager
async def tenant_session(tenant_id: str) -> AsyncIterator[AsyncSession]:
    async with session_factory() as s, s.begin():
        await s.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        yield s
```

  The setting is transaction-local, so pooled connections never leak a tenant between requests.

### 5.2 LangGraph checkpoint tables

`langgraph-checkpoint-postgres` creates tables without a `tenant_id` column, so RLS cannot be applied directly. Mitigations:
1. Checkpoint tables live in schema `lg`, accessible only to role `hub_lg`, used only by the worker's checkpointer pool. The `api` process has no grant on `lg`.
2. `thread_id` is always `"{tenant_id}:{session_id}"` (or `"{tenant_id}:{run_id}"` for session-less runs). The worker builds it from the run row it loaded inside a tenant session, never from message input.
3. A nightly job deletes checkpoints of deleted tenants by `thread_id` prefix.

## 6. Sequence diagrams

### 6.1 Normal request

```mermaid
sequenceDiagram
  participant G as APIGateway
  participant D as AuthDependency
  participant V as TokenVerifier
  participant TR as TenantResolver
  participant H as Handler
  G->>D: request + Bearer token + X-headers
  D->>V: verify(token)
  V-->>D: GatewayIdentity
  D->>D: parse headers, map roles
  D->>TR: resolve(X-Tenant-Id)
  TR-->>D: TenantRef(active)
  D->>D: build Principal, set contextvar
  D->>H: call handler
  H->>H: tenant_session(principal.tenant_id)
```

### 6.2 Failure paths

```mermaid
sequenceDiagram
  participant G as APIGateway
  participant D as AuthDependency
  G->>D: missing or wrong token
  D-->>G: 401 UNAUTHENTICATED (audit: auth.failed, platform scope)
  G->>D: valid token, X-Tenant-Id missing
  D-->>G: 400 IDENTITY_HEADERS_INVALID
  G->>D: valid token, unknown tenant
  D-->>G: 403 TENANT_NOT_PROVISIONED
  G->>D: valid token, suspended tenant
  D-->>G: 403 TENANT_SUSPENDED
  G->>D: valid token, no mapped Hub role
  D-->>G: 403 FORBIDDEN
```

### 6.3 Agent enablement and key provisioning

```mermaid
sequenceDiagram
  participant P as PlatformAdmin
  participant A as HubAPI
  participant K as LlmKeyService
  participant L as LiteLLMAdmin
  participant DB as Postgres
  P->>A: POST /admin/v1/tenants/{id}/agents/{agent_id}/enable
  A->>K: ensure_key(tenant, agent)
  K->>DB: SELECT llm_keys (tenant, agent)
  alt key exists and active
    K-->>A: existing LlmKeyRef
  else missing
    K->>L: ensure team (POST /team/new if absent)
    K->>L: POST /key/generate
    L-->>K: key
    K->>DB: INSERT llm_keys (encrypted)
    K-->>A: new LlmKeyRef
  end
  A-->>P: 200 enabled
```

If LiteLLM succeeds but the insert fails, the next `ensure_key` finds the key by `key_alias` through `GET /key/list?key_alias=...` and adopts it after regenerating it (the original secret was never stored).

## 7. LangGraph

Not applicable.

## 8. Configuration

| Env var | Default | Purpose |
|---------|---------|---------|
| `HUB_IDENTITY_VERIFIER` | `shared_secret` | `shared_secret` or `jwks` |
| `HUB_GATEWAY_TOKEN_HASHES` | - | SHA-256 hashes of accepted gateway tokens |
| `HUB_GATEWAY_ID` | `api-gateway` | Recorded on the Principal |
| `HUB_GATEWAY_JWKS_URL`, `HUB_GATEWAY_ISSUER`, `HUB_GATEWAY_AUDIENCE`, `HUB_GATEWAY_ALLOWED_SUBJECTS` | - | JWKS mode |
| `HUB_ROLE_MAPPING_PATH` | `config/role_mapping.yaml` | Role mapping |
| `HUB_LITELLM_ADMIN_KEY` | - | LiteLLM master key, admin calls only |
| `HUB_KEK` | - | Key-encryption key(s) `kid:base64,...` |

## 9. Errors, retries and idempotency

| HTTP | Code | When |
|------|------|------|
| 401 | `UNAUTHENTICATED` | token missing, malformed, unknown, expired |
| 400 | `IDENTITY_HEADERS_INVALID` | missing or malformed identity headers |
| 403 | `TENANT_NOT_PROVISIONED` | unknown tenant |
| 403 | `TENANT_SUSPENDED` | tenant not active |
| 403 | `FORBIDDEN` | no Hub role, or missing role for the route |
| 502 | `LLM_PROVISIONING_FAILED` | LiteLLM admin call failed after retries |

- LiteLLM admin calls retry 3 times with exponential backoff (0.5 s, 1 s, 2 s) on network errors and 5xx.
- `ensure_team` and `ensure_key` are idempotent by alias.

## 10. Observability

- **Span attributes:** `hub.tenant_id`, `hub.user_id_hash` (SHA-256 truncated, never raw user ids in traces), `hub.client_app`, `hub.gateway_id`.
- **Metrics:** `hub_auth_failures_total{reason}`, `hub_tenant_resolve_cache_hits_total`, `hub_llm_key_provision_total{result}`.
- **Audit:** auth failures (platform scope), tenant settings changes, key create / rotate / revoke.

## 11. Tests and open questions

**Tests**
- Verifier unit tests: valid, rotated, wrong, timing-safe compare; JWKS with rotated `kid`.
- Header fuzzing: oversized, invalid characters, duplicate headers.
- Tenancy suite: every tenant table is invisible across tenants and without `app.tenant_id`.
- Provisioning: LiteLLM failure after key creation, then recovery via adoption.

**Open questions**
1. What is the exact service token format from the gateway (static secret or signed JWT), and how is it rotated?
2. Does the gateway already strip client-supplied `X-*` identity headers?
3. Does the gateway support unbuffered SSE with long idle timeouts?
4. Final list of AMS role names to map.
