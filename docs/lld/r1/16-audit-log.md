# LLD 16: Audit Log

**Release:** R1. **Status:** Draft.
**HLD component:** Audit Log. **Patterns:** #76 Observability and Evaluation (accountability), #62 Human-in-the-Loop (decision records).

## 1. Purpose and scope

**In scope**
- An append-only, tamper-evident record of security-relevant and side-effecting actions per tenant.
- Write API used by all modules, read API for tenant admins, export, retention.

**Out of scope**
- Operational logs and traces ([LLD 07](../r0/07-observability.md)).
- Run event history (`run_events`, [LLD 04](../r0/04-run-event-bus.md)), which is for clients, not for compliance.

## 2. Responsibilities and module

```
audit/
  writer.py       # AuditWriter.record (in caller's transaction)
  chain.py        # canonical form + hash chain
  reader.py       # query, export
  verify.py       # chain verification job / CLI
  router.py       # /v1/audit
```

## 3. Interfaces

```python
class AuditActor(BaseModel):
    type: Literal["user", "service", "agent", "system", "platform_admin"]
    id: str                      # user id, client app, agent id, "maintenance"
    roles: list[str] = []
    client_app: str | None = None

class AuditEvent(BaseModel):
    action: str                  # see catalog
    actor: AuditActor
    target_type: str             # "tool", "tool_call", "approval", "agent", "tenant_settings", ...
    target_id: str
    outcome: Literal["success", "denied", "failure"]
    reason_code: str | None = None
    request_id: str | None = None
    run_id: str | None = None
    details: dict = {}           # small, redacted; never raw tool args or secrets

class AuditWriter(Protocol):
    async def record(self, session: AsyncSession, tenant_id: str | None, ev: AuditEvent) -> str: ...
```

`record` runs inside the caller's transaction, so an audited state change and its audit row commit together. Writes for the platform scope (`tenant_id = None`, for example authentication failures before a tenant is resolved, or platform admin actions) go to the same table with `tenant_id = '_platform'`.

### 3.1 Action catalog (R1)

| Action | Emitted by | Outcome values |
|--------|-----------|----------------|
| `auth.failed` | Identity adapter | failure (platform scope; rate-limited to 1 row per source per minute) |
| `tenant.provisioned`, `tenant.suspended`, `tenant.settings_changed` | Admin API | success |
| `llm_key.created`, `llm_key.rotated` | LlmKeyService | success / failure |
| `agent.version_published`, `agent.enabled`, `agent.disabled` | Agent admin | success |
| `tool_spec.changed`, `mcp_server.synced`, `tool_credential.changed` | Tool Registry | success / failure |
| `tool_grant.created`, `tool_grant.deleted` | Policy admin | success |
| `tool.denied` | Policy Engine | denied (write / destructive tools; read-tool denies sampled) |
| `tool.executed` | Tool Executor | success / failure (cancelled calls: failure with `reason_code = TOOL_CANCELLED`) |
| `tool.cancel_requested` | ToolGateway | success (`details.reason`: user, run) |
| `search.tested` | Search admin API ([LLD 19](19-web-search.md)) | success / failure |
| `tool.grant_invalid` | Tool Executor | failure (security event) |
| `approval.requested`, `approval.decided`, `approval.expired` | Approvals Service | success |
| `guardrail.blocked` | Guardrails | denied |
| `run.cancelled` | Run Manager (by user) | success |
| `webhook.created`, `webhook.deleted`, `webhook.disabled` | Webhooks | success |

`details` stores identifiers and hashes (for example `args_hash`, `matched_grant_id`, `diff_hash`), never secret values or full arguments.

For the web tools, `tool.executed` details are limited to: `args_hash`, `provider` (the provider that answered, or `null`), `fallback_used`, `result_count` or `url_count`, `cache` (`hit`, `miss`, `bypass`), `bytes`, `truncated`, and `target_hosts` (registrable domains only, at most 20, for `web:fetch` tools). Search queries, full URLs, page content and provider error bodies are never written to audit, because they can contain personal data typed by users.

## 4. Data model

```sql
CREATE TABLE audit_log (
  id           text        NOT NULL,          -- aud_<ULID>
  tenant_id    text        NOT NULL,
  seq          bigint      NOT NULL,          -- per-tenant sequence
  occurred_at  timestamptz NOT NULL DEFAULT now(),
  action       text        NOT NULL,
  actor        jsonb       NOT NULL,
  target_type  text        NOT NULL,
  target_id    text        NOT NULL,
  outcome      text        NOT NULL,
  reason_code  text,
  request_id   text,
  run_id       text,
  details      jsonb       NOT NULL DEFAULT '{}',
  prev_hash    bytea       NOT NULL,
  hash         bytea       NOT NULL,
  PRIMARY KEY (tenant_id, seq, occurred_at)
) PARTITION BY RANGE (occurred_at);
```

- RLS: `tenant_id = current_setting('app.tenant_id', true)` for `hub_app` (SELECT and INSERT only). `REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM hub_app`; a `BEFORE UPDATE OR DELETE` trigger raises an exception as a second safeguard.
- Per-tenant chain head: `audit_heads(tenant_id PK, seq, hash)`.
- Monthly partitions; retention default 365 days (`audit_retention_days`), dropped by partition by the platform job only after export.

### 4.1 Hash chain

```
canonical = canonical_json({tenant_id, seq, occurred_at, action, actor, target_type,
                            target_id, outcome, reason_code, request_id, run_id, details})
hash = sha256(prev_hash || canonical)
```

Insertion (inside the caller's transaction):

```sql
SELECT seq, hash FROM audit_heads WHERE tenant_id = :t FOR UPDATE;   -- serializes per tenant
INSERT INTO audit_log (..., seq, prev_hash, hash) VALUES (..., :seq + 1, :prev, :hash);
UPDATE audit_heads SET seq = :seq + 1, hash = :hash WHERE tenant_id = :t;
```

The row lock on `audit_heads` serializes audit writes per tenant for the duration of the caller's transaction. Callers keep audited transactions short; high-volume actions (`tool.executed`) are written in the executor's own small transaction right after the status update.

A daily `verify` job (and `hubctl audit verify --tenant`) recomputes the chain and alerts on mismatch. An external WORM anchor for the daily head hash is deferred: the document service, which replaces object storage in R1 ([decision D-031](../../hld/decision-log.md)), has no object lock. Until then the daily head hashes are emitted as structured log records for the log pipeline.

## 5. Sequence diagrams

```mermaid
sequenceDiagram
  participant S as Service code
  participant AW as AuditWriter
  participant DB as Postgres
  S->>DB: BEGIN, set tenant
  S->>DB: business change (e.g. approval decided)
  S->>AW: record(session, tenant, event)
  AW->>DB: lock audit_heads row
  AW->>DB: insert audit_log row with hash
  AW->>DB: update head
  S->>DB: COMMIT
```

Failure: if the audit insert fails, the business transaction rolls back. For the executor, where the tool side effect has already happened, the result row and audit row are written together and retried up to 3 times; on persistent failure the executor logs a `CRITICAL` structured log with the full audit payload (collected by the log pipeline) and raises an alert.

## 6. LangGraph

Not applicable; graph nodes reach audit through services (policy, approvals, executor).

## 7. API

| Method | Path | Role | Description |
|--------|------|------|-------------|
| GET | `/v1/audit?action=&actor_id=&target_id=&from=&to=&cursor=` | hub.admin | Query own tenant |
| POST | `/v1/audit/exports` | hub.admin | Async export (gzipped JSONL uploaded to the document service as a private file, category `agent_hub_audit_export`); returns 202 with export id. Returns `501 ARTIFACTS_DISABLED` when `HUB_ARTIFACTS_ENABLED=false` |
| GET | `/v1/audit/exports/{id}` | hub.admin | Export status |
| GET | `/v1/audit/exports/{id}/download` | hub.admin | Streams the export through the api (no document-service URL is exposed); retention 7 days |
| GET | `/admin/v1/audit?tenant_id=` | hub.platform_admin | Cross-tenant and platform scope |

## 8. Errors

`AUDIT_EXPORT_NOT_FOUND` (404). Query ranges are limited to 31 days per request (`400 VALIDATION_ERROR` otherwise).

## 9. Observability

Metrics: `hub_audit_writes_total{action,outcome}`, `hub_audit_write_seconds`, `hub_audit_chain_verify_failures_total` (alert on any). Lock wait time on `audit_heads` is visible via `hub_audit_write_seconds` p99.

## 10. Tests and open questions

**Tests**
- Chain verifies after mixed concurrent writes; detects an altered row and a deleted row (sequence gap).
- `hub_app` cannot update or delete rows; RLS prevents cross-tenant reads.
- Business transaction rollback removes the audit row too.
- Web tool audit details never contain the query, full URLs or content.

**Open questions**
1. Per-tenant serialization throughput: is about 1,000 audited writes per second per tenant enough, or should high-volume actions use a batched chain (one hash per batch)?
2. Is an external WORM anchor required by compliance in R1, or later?
3. Should audit logs be forwarded to an existing SIEM, and in which format?
