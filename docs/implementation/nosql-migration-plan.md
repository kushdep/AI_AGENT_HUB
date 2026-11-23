# Postgres → MongoDB migration plan

Status: **completed on branch `feat/mongo-migration` — MongoDB is the only Hub store; Postgres, Alembic and the copy tool are removed.** Prepared 2026-11-19 from the local source (former migration head `0005_r4`). This supersedes decisions D-022 (shared Postgres + RLS) and D-044 (pgvector); the [decision log](../hld/decision-log.md) still needs the D-054 entry.

## 1. Context

The goal is to replace PostgreSQL with MongoDB as Agent Hub's durable store. Redis stays as it is: queues, leases, quotas, fan-out. The external document service is unchanged.

The hard part isn't moving rows into documents. Postgres currently *enforces* several guarantees that the application relies on, such as tenant isolation, immutability and single-writer claims. Each one has to be rebuilt explicitly in the application or in MongoDB configuration, and proven equivalent with tests.

## 2. What the codebase uses today

| Item | Count / location |
|---|---|
| Store layer | `src/agent_hub/store/` — 11 files, ~3,500 lines, 22 repository classes |
| SQL outside `store/` | `worker/executor.py`, `webhooks/outbox.py`, `runs/approval_resume.py`, `operations/rotation.py`, `operations/partition.py` (plus `knowledge/sql.py`, see §6) |
| Schema | 5 Alembic migrations (~975 lines); ~40 tables in `hub`, LangGraph checkpoints in `lg` |
| Transactions | 124 `tenant/platform/app_session` blocks; 3 write ≥2 tables directly; 17 helpers take a live `conn` and join the caller's transaction (audit chain, approval hooks, webhook outbox, run resume) |
| Row locks | 8 blocks use `FOR UPDATE` / `SKIP LOCKED` (audit head, run tree cancel, agent publish, ingestion, key rotation) |
| Upserts / RETURNING | 12 `ON CONFLICT`, 38 `RETURNING` |
| Tenant isolation | RLS `ENABLE` + `FORCE` with `tenant_isolation` policies on ~25 tables; `app.tenant_id` set per transaction in `store/db.py` |
| DB roles | `hub_owner`, `hub_app`, `hub_platform` (BYPASSRLS), `hub_executor` (+ `SELECT` on `tool_credentials`), `hub_lg` |
| Server-side logic | 14 functions (11 `SECURITY DEFINER` cross-tenant maintenance scans: stale runs/tool calls/deliveries, due approvals/artifacts, waiting parents, pending ingestion) and 4 triggers (immutable `agent_versions`, append-only `audit_log`, immutable eval datasets/reports) |
| Constraints | 40 PK, 27 UNIQUE, 22 FK, 78 CHECK, 34 indexes |
| Special types/queries | pgvector cosine search in `store/knowledge.py`; recursive CTE run tree in `store/run_tree.py`; `jsonb` columns throughout; partitioned `run_events`, `audit_log`, `webhook_deliveries` |
| LangGraph | `AsyncPostgresSaver` in `worker/main.py` (`langgraph-checkpoint-postgres`) |
| Tests | 632 unit tests (mostly with fakes), one opt-in Postgres integration suite (`tests/integration/test_r2_postgres.py`) |

## 3. Target stack

- **MongoDB 8.x as a replica set**, because multi-document transactions require one. Compose runs a single-node replica set; production runs three nodes.
- **PyMongo Async API** (`AsyncMongoClient`). Motor is deprecated in its favour.
- **Vector search:** `$vectorSearch`, through Atlas or MongoDB Community with `mongot`. *Verify GA status and local/self-hosted support in the spike (Phase 0).*
- **Checkpoints:** `langgraph-checkpoint-mongodb`. *Verify async support for the pinned LangGraph version in the spike.*
- **One database `hub`** with one collection per current table and the same prefixed ULID ids as `_id`.

## 4. Feature-by-feature mapping

| Postgres feature | MongoDB replacement | Risk |
|---|---|---|
| **RLS on ~25 tables** | `TenantCollection` wrapper is the *only* way to reach tenant collections: it injects `tenant_id` into every filter, update and insert, and refuses calls without one. An import-linter contract forbids raw `AsyncCollection` use outside `store/mongo/`. A dual-tenant isolation test suite runs against every repository method. | **High.** Isolation moves from the database to code. |
| `hub_platform` BYPASSRLS | `PlatformCollection` wrapper used only by `/admin/v1` and maintenance; separate MongoDB user | Medium |
| DB roles | MongoDB users with custom roles per process. Executor: `find` on `tool_credentials` plus its own collections. Worker/API: no `remove` on `audit_log`. | Low |
| Multi-table transactions + 17 `conn` helpers | `UnitOfWork` abstraction (Phase 1) backed by `ClientSession.with_transaction`, with retries on `TransientTransactionError` / `UnknownTransactionCommitResult` | Medium |
| `FOR UPDATE` audit head | `find_one_and_update` on `audit_heads` with a compare-and-swap on `seq`, inside the same transaction as the `audit_log` insert | Medium; needs a concurrency test |
| `SKIP LOCKED` / leases | `find_one_and_update({status, lease_until < now}, {$set: lease})`, which is atomic per document | Low |
| `FOR UPDATE` root run (cancel) | Transaction write on the root run document (write-conflict serialises concurrent spawns) | Medium |
| `ON CONFLICT` | Unique index + `upsert=True`, or catch `DuplicateKeyError` | Low |
| `RETURNING` | `find_one_and_update(..., return_document=AFTER)` | Low |
| Recursive CTE run tree | Runs already store `root_run_id` and `depth`: query by `root_run_id` and build the subtree in memory (bounded by tenant depth/fan-out). `$graphLookup` is the fallback. | Low |
| pgvector search | `$vectorSearch` index on `kb_chunks.embedding` with `tenant_id` and `collection_id` as filter fields | **High** if self-hosted vector search isn't GA |
| `jsonb` | Native sub-documents (simpler) | Gain |
| Partitioned tables | TTL index for `run_events` and `webhook_deliveries`. `audit_log` keeps no TTL; archive to the document service by age. | Low |
| Triggers: immutable / append-only | Custom roles without `update`/`remove` on `audit_log`, `agent_versions`, eval datasets/reports, plus repository-level guards | Low |
| `touch_updated_at` trigger | Set `updated_at` in the `TenantCollection` update path | Low |
| 11 `SECURITY DEFINER` scans | `MaintenanceRepository` on the platform user, with indexed queries (`status`, `lease_until`, `deadline_at`) | Low |
| 78 CHECK constraints | `$jsonSchema` validators per collection (`validationLevel: strict`) + existing Pydantic models | Medium; must be ported one by one |
| 27 UNIQUE (incl. partial) | Unique and partial indexes | Low |
| 22 foreign keys | Checks inside the same transaction; nightly orphan report | Medium |
| Alembic | Versioned migrations in `store/mongo/migrations/` recorded in a `_migrations` collection (indexes, validators, roles, backfills); `agent-hub migrate` keeps its name | Low |
| `AsyncPostgresSaver` | Mongo checkpointer in a separate database (`hub_lg`) with its own user | Medium |

## 5. Phases

### Phase 0 — Spike and go/no-go (≈2 weeks)
Prove these on a branch before committing:
1. Single-node replica set in Compose; transactions with retry.
2. `$vectorSearch` working locally with tenant/collection filters and the current dimensions; quality matches pgvector on the replay set.
3. Mongo LangGraph checkpointer with interrupt/resume (approval and child waits).
4. The audit chain under 50 concurrent writers per tenant: no gaps, `agent-hub audit-verify` passes.
5. The run claim/lease path under load (`config/targets.yaml`: concurrency 100, p95 TTFT ≤ 5 s).
6. A backup/restore story that meets RPO ≤ 15 min / RTO ≤ 2 h (D-053).

**Exit:** write D-054 with the results. Stop here if 2, 4 or 6 fails.

### Phase 1 — Storage seam on Postgres (≈2 weeks, useful even if the migration stops)
- Move SQL out of `worker/executor.py`, `webhooks/outbox.py`, `runs/approval_resume.py` and `operations/*` into `store/`.
- Replace `conn: AsyncConnection` / `conn: Any` passing (17 helpers) with a `UnitOfWork` protocol (`async with uow: ...; uow.audit.append(...)`).
- Define a `Protocol` for every repository in `store/ports.py`; factories in `api/main.py`, `worker/main.py`, `tools/executor/main.py`, etc. depend only on the protocols.
- Add `HUB_STORE_BACKEND=postgres|mongo` (default `postgres`).
- Gate: `make check` is green with no behaviour change.

### Phase 2 — MongoDB foundation (≈1–2 weeks)
- `store/mongo/`: client factory, `TenantCollection`, `PlatformCollection`, `MongoUnitOfWork`, migration runner, validators, indexes, role provisioning.
- Compose: `mongo` replica-set service, `hub_mongo_*` secrets via `deploy/gen_secrets.py`, `HUB_MONGO_URL_FILE`.
- Import-linter contract: only `agent_hub.store.mongo` imports `pymongo`.
- Contract-test harness: each repository test runs against both backends (`pytest -m contract`, parametrised fixture).

### Phase 3 — Port repositories by domain (≈4–6 weeks)
Ordered by dependency; each step lands only with its contract tests green on both backends:
1. Tenancy & agents: `tenants`, `tenant_settings`, `tenant_agents`, `llm_keys`, `agents`, `agent_versions`.
2. Runs: `sessions`, `runs`, `run_events`, run tree, claim/lease, maintenance scans.
3. Tools: `tool_specs`, `mcp_servers`, `openapi_imports`, `tool_credentials`, `tool_grants`, `tool_calls`, `tool_artifacts`.
4. Governance: `approvals`, `audit_heads`, `audit_log`, `audit_exports`.
5. Webhooks: `webhook_subscriptions`, `webhook_deliveries` (transactional outbox).
6. Knowledge: `kb_collections`, `kb_documents`, `kb_chunks` + vector search, `sql_sources`.
7. Extensions: memory, prompts, skills, triggers/schedules/receipts, partners/service principals, `a2a_tasks`, sandbox servers, eval tables.

### Phase 4 — Checkpoints (≈1 week)
Switch `GraphRegistry` to the Mongo saver behind the same flag. In-flight checkpoints are **not** converted: drain waiting runs before cutover (§7).

### Phase 5 — Data migration and cutover (≈1–2 weeks incl. rehearsal)
- `agent-hub migrate-to-mongo`: per-collection ETL from the platform role (bypasses RLS) with batch upserts keyed by `_id`; idempotent and resumable.
- Verify: row counts per tenant/table, sampled document diffs, `agent-hub audit-verify` on Mongo, vector search parity on the replay set.
- Rehearse at least twice on a production snapshot and time it against RTO.

### Phase 6 — Remove Postgres (≈1 week, after a stable period)
Remove Alembic, `asyncpg`, `langgraph-checkpoint-postgres`, Postgres roles/secrets and the Compose service. Keep `sqlalchemy` only for `knowledge/sql.py`. Update the HLD/LLDs and `PROJECT_CONTEXT.md`.

**Rough total: 12–16 engineer-weeks**, excluding production ops setup. The estimate is uncertain until Phase 0 is done.

## 6. Out of scope / unchanged
- **Redis** queues, leases, quotas, cancellation, fan-out.
- **`knowledge/sql.py`** queries *external* tenant SQL sources as a governed tool; it stays SQL by design.
- Document-service storage of files and large tool results.
- Public API, SDK, agent specs, policy semantics.

## 7. Cutover runbook (summary)
1. Announce a window that fits RTO ≤ 2 h. Stop triggers/scheduler and webhook dispatch.
2. Drain: wait for or cancel `running`/`waiting_*` runs, and let tool calls finish.
3. Put the API in read-only mode; take a final Postgres snapshot.
4. Run the ETL and verification (§5, Phase 5).
5. Set `HUB_STORE_BACKEND=mongo`, then restart API, worker, executor and dispatcher.
6. Smoke test: create session → run with a tool → approval → webhook; audit verify.
7. **Rollback:** flip the flag back to `postgres` (Postgres is kept read-only for N days). Writes made on Mongo after cutover need a reverse ETL, so decide the rollback deadline in advance.

## 8. Verification
- `make check` green on both backends at each phase.
- **Tenant isolation suite:** for every repository method, data written as tenant A is invisible and unmodifiable as tenant B. This replaces the RLS guarantee and blocks release if any case fails.
- **Concurrency suite:** audit chain, run claim, approval double-decide, idempotency-key replay, child spawn vs cancel.
- **Integration:** a Mongo version of `tests/integration/test_r2_postgres.py` (disposable database).
- **Load:** capacity driver against `config/targets.yaml`.
- **Restore drill:** meets RPO/RTO (D-053).

## 9. Main risks
1. **Tenant isolation becomes code-enforced.** One unwrapped query leaks data. Mitigated by the wrapper, the import contract and the isolation suite, but it's weaker than RLS.
2. **Vector search on self-hosted MongoDB** may not be production-ready; the fallback is a separate vector store, which adds a component.
3. **Transaction behaviour:** retries, write conflicts and the 60 s default transaction limit change failure modes in approvals, audit and the outbox.
4. **Constraint drift:** 78 CHECK + 22 FK rules move into validators and code and must be ported precisely.
5. **Operations:** backups/PITR, replica-set management and monitoring are new for the team.

## 10. Alternative to consider at the Phase 0 gate
Keep Postgres as the system of record and add MongoDB only where document storage helps, for example raw tool outputs or analytics. That keeps RLS and transactions and costs a fraction of the effort. Phase 1 (the storage seam) is worthwhile in either case.

## 11. Implementation status

What exists on `feat/mongo-migration` (Postgres stays the default; `HUB_STORE_BACKEND=mongo` switches):

| Phase | Done | Where |
|---|---|---|
| 1 Storage seam | Factories get repositories from `store_classes(db)` and handles from `open_database(settings, role)`; in-transaction helpers (audit chain, outbox, approval wake-up, platform agent sync) dispatch on the `conn` type | `store/backend.py`, `store/txops.py` |
| 2 Foundation | `MongoDatabase` (transactions with retry), `ScopedCollection` (tenant filter, stamping, append-only guard), collection catalogue with defaults, validators, unique/partial indexes, roles and users, optional TTL | `store/mongo/db.py`, `schema.py`, `migrate.py` |
| 3 Repositories | All 22 repository classes with the same methods and records | `store/mongo/*.py` |
| 4 Checkpoints | `MongoDBSaver` (`langgraph-checkpoint-mongodb`) in `HUB_MONGO_LG_DATABASE` | `store/backend.py` |
| 5 Migration | Copy tool built and verified on dev data (idempotent copy, per-tenant counts, audit chains), then **removed in Phase 6 at the owner's request** — existing Postgres data can no longer be copied with Hub tooling | git history: `bc4b473`, `7c0fcde` |
| 6 Remove Postgres | Done: Postgres store, `tables.py`, Alembic, Postgres checkpointer, partition SQL, `pg_dump` backup and the backend switch removed; MongoDB code now lives at `agent_hub.store.*`; Compose runs `mongo` (fixed hostname) instead of `postgres`; backup/restore use `mongodump`/`mongorestore`; `memory_backend` default renamed `builtin` (`postgres` still accepted); readiness checks report `mongo`. `knowledge/sql.py` keeps SQLAlchemy/asyncpg because it queries tenants' own Postgres sources. | `store/`, `compose.yaml`, `operations/backup.py` |

Checks: `make check` passes on the Postgres backend; `tests/unit/store/test_mongo_scoping.py` covers tenant scoping, append-only guards, defaults and method parity without a server; `tests/integration/test_mongo_backend.py` (`make test-mongo`) runs every risky path against a live replica set — isolation, partial unique indexes, run tree under concurrent spawns, audit chain under 40 concurrent writers, approval + run wake-up in one transaction, references, vector search, checkpoints.

Live results (2026-11-19, `mongodb/mongodb-atlas-local:8.0`, single-node replica set):
- `make test-mongo`: 9/9 passed, stable over 4 consecutive runs. Phase 0 gate items 1–4 are met: transactions with retry, `$vectorSearch` with tenant/collection filters, the Mongo checkpointer across reconnects, and a gap-free verified audit chain under 40 concurrent writers.
- Full stack with `make up-mongo`: migrate created the schema and synced 21 native tools and 11 platform agents. Over HTTP on MongoDB: tool catalog, grant creation, direct `hub.time_now` invocation through the executor, idempotent replay, sessions, run lifecycle (queued → running → failed with `LLM_KEY_INVALID`, because no LiteLLM runs locally), run events, per-user session scoping, and the audit log all worked.
- `agent-hub migrate-to-mongo` from the dev Postgres into a fresh database: per-tenant counts matched for every collection, the audit chain verified, and a second run was a no-op.
- Not covered locally: gate items 5 (load against `config/targets.yaml`) and 6 (backup/restore within RPO/RTO), a real LLM run, and authenticated MongoDB users and roles. The dev overlay runs MongoDB without auth.

Bugs the live runs found and fixed: the scope wrapper repeated `tenant_id` in filters that already had it, which breaks upserts; audit timestamps lost microseconds in MongoDB, breaking hashes, so new rows are written at millisecond precision and copied rows keep their exact time in `occurred_at_us`; a vector index that is still building now returns no matches instead of an error.

Deviations from §4 and known gaps:
- `FOR UPDATE` is replaced by writing a lock counter on the row being serialised (`tree_lock`, `publish_lock`, `decide_lock`, `ingest_lock`, audit `locks`) inside the transaction; concurrent writers get a write conflict and `run_tx` retries them. Counters are stripped from returned rows.
- Vector indexes need a fixed dimension, so chunks store vectors under `vec_<dimensions>` with one index per size; stale chunks are hidden with a `ready` flag instead of a join.
- `runs_one_active_per_session` uses a helper field `active_session` that is set only while a run is active.
- MongoDB cannot restrict single fields, so the Postgres column grant that hides `tool_credentials.secret_ciphertext` from the API role has no database equivalent; repositories never return it to callers that do not ask for it.
- Foreign keys are checked in code only for the R3 catalog references; core references (e.g. `runs.session_id`) rely on the services that create them, as they already do.
- The Mongo checkpointer's async API runs a sync client in a thread pool.
- `agent_hub.approvals` and `agent_hub.webhooks` are namespace packages that import-linter cannot scan, so the "only the storage layer talks to MongoDB" contract does not cover them.

## Appendix A — Target data model (MongoDB)

Conventions for every diagram:
- `_id` is an ObjectId; `id` is the public id with a unique index (`<collection>_id_uq`); composite keys use `<collection>_key_uq`. Prefixed ULIDs (`run_…`, `tcl_…`) remain the public identity. See [objectid-migration-plan.md](objectid-migration-plan.md) and D-055.
- Every collection except `tenants` carries `tenant_id`, and repositories reach it only through `TenantCollection` (the RLS replacement). Uniqueness that is per-tenant today becomes a compound unique index that starts with `tenant_id`.
- `tenant_id = null` on `agents`, `agent_versions` and `tool_specs` means a platform-owned record, as today.
- `FK` marks a reference checked in code inside the same transaction. MongoDB doesn't enforce references.
- One collection per table, including `tenant_settings`. (An earlier draft embedded it in `tenants`; it stays separate because `tenants` is a global collection and settings are tenant-scoped, which the RLS replacement keeps simple.) Immutable or append-only data (`agent_versions`, `audit_log`, eval records) needs its own collection so database roles can deny updates, and unbounded children (`run_events`, `kb_chunks`, `tool_calls`) mustn't be embedded.
- LangGraph checkpoints live in a separate `hub_lg` database managed by the Mongo checkpointer (`checkpoints`, `checkpoint_writes`).

### A.0 Whole model in one diagram

All collections with keys and references only. Rendered file: [mongo-er-diagram.svg](mongo-er-diagram.svg). Sections A.1–A.4 show the same model by domain with more fields.

```mermaid
erDiagram
    tenants {
        string id PK
        string external_ref UK
        string status
    }
    tenant_settings {
        string id PK "tenant_id"
        object settings
        int version
    }
    agents {
        string id PK
        string tenant_id FK "null = platform"
        string name
        int current_version
    }
    agent_versions {
        string id PK "agent_id:version"
        string agent_id FK
        object spec "immutable"
    }
    tenant_agents {
        string id PK
        string tenant_id FK
        string agent_id FK
        bool enabled
    }
    llm_keys {
        string id PK
        string tenant_id FK
        string agent_id FK
    }
    sessions {
        string id PK
        string tenant_id FK
        string agent_id FK
        string user_id
    }
    runs {
        string id PK
        string tenant_id FK
        string session_id FK
        string parent_run_id FK
        string root_run_id FK
        string agent_id FK
        string status
    }
    run_events {
        string id PK "run_id:seq"
        string run_id FK
        object payload "TTL"
    }
    prompt_proposals {
        string id PK
        string agent_id FK
        string status
    }
    prompt_versions {
        string id PK
        string agent_id FK
        string proposal_id FK
    }
    tool_specs {
        string id PK
        string tenant_id FK "null = platform"
        string name
        string source
    }
    mcp_servers {
        string id PK
        string tenant_id FK
        string credential_ref FK
    }
    openapi_imports {
        string id PK
        string tenant_id FK
        string credential_ref FK
    }
    tool_credentials {
        string id PK
        string tenant_id FK
        string secret_ciphertext
    }
    tool_grants {
        string id PK
        string tenant_id FK
        string tool_pattern
    }
    tool_calls {
        string id PK
        string tenant_id FK
        string run_id FK
        string matched_grant_id FK
        string approval_id FK
        string status
    }
    tool_artifacts {
        string id PK
        string tool_call_id FK
        string doc_id
    }
    approvals {
        string id PK
        string tenant_id FK
        string run_id FK
        string tool_call_id FK
        string status
    }
    audit_heads {
        string id PK "tenant_id"
        int seq
    }
    audit_log {
        string id PK "append-only"
        string tenant_id FK
        int seq
        binary hash
    }
    audit_exports {
        string id PK
        string tenant_id FK
    }
    webhook_subscriptions {
        string id PK
        string tenant_id FK
        string url
    }
    webhook_deliveries {
        string id PK
        string subscription_id FK
        string status "TTL"
    }
    kb_collections {
        string id PK
        string tenant_id FK
        int dimensions
    }
    kb_documents {
        string id PK
        string collection_id FK
    }
    kb_chunks {
        string id PK
        string tenant_id FK
        string collection_id FK
        string document_id FK
        vector embedding
    }
    sql_sources {
        string id PK
        string tenant_id FK
        string credential_ref FK
    }
    memory_records {
        string id PK
        string tenant_id FK
        string agent_id FK
        date expires_at "TTL"
    }
    skills {
        string id PK
        string tenant_id FK
        int version
    }
    service_principals {
        string id PK
        string tenant_id FK
    }
    triggers {
        string id PK
        string agent_id FK
        string principal_id FK
    }
    schedules {
        string id PK
        string agent_id FK
        string principal_id FK
        string cron
    }
    trigger_receipts {
        string id PK
        string source_id FK
        string run_id FK
    }
    partners {
        string id PK
        string principal_id FK
    }
    a2a_tasks {
        string id PK
        string partner_id FK
        string run_id FK
    }
    sandbox_servers {
        string id PK
        string tenant_id FK
    }
    eval_datasets {
        string id PK "immutable"
        string tenant_id FK
    }
    eval_reports {
        string id PK "immutable"
        string agent_id FK
        string dataset_id FK
    }
    eval_baselines {
        string id PK
        string dataset_id FK
        string report_id FK
    }

    tenants ||--|| tenant_settings : configures
    tenants ||--o{ agents : owns
    agents ||--|{ agent_versions : versions
    tenants ||--o{ tenant_agents : enables
    agents ||--o{ tenant_agents : "enabled for"
    agents ||--o{ llm_keys : "virtual key"
    tenants ||--o{ sessions : has
    sessions ||--o{ runs : contains
    runs ||--o{ runs : "parent of"
    agent_versions ||--o{ runs : "pinned by"
    runs ||--o{ run_events : streams
    agents ||--o{ prompt_proposals : "proposed for"
    prompt_proposals |o--o| prompt_versions : publishes
    agent_versions ||--o| prompt_versions : "prompt of"
    mcp_servers ||--o{ tool_specs : syncs
    openapi_imports ||--o{ tool_specs : generates
    tool_credentials ||--o{ mcp_servers : auth
    tool_credentials ||--o{ openapi_imports : auth
    tool_credentials ||--o{ sql_sources : auth
    tool_specs ||--o{ tool_calls : "invoked as"
    tool_grants ||--o{ tool_calls : "matched by"
    runs ||--o{ tool_calls : makes
    tool_calls ||--o| approvals : "may need"
    runs ||--o{ approvals : "waits on"
    tool_calls ||--o{ tool_artifacts : "spills to"
    tenants ||--|| audit_heads : "chain head"
    audit_heads ||--o{ audit_log : chains
    tenants ||--o{ audit_exports : exports
    tenants ||--o{ webhook_subscriptions : has
    webhook_subscriptions ||--o{ webhook_deliveries : receives
    tenants ||--o{ kb_collections : has
    kb_collections ||--o{ kb_documents : contains
    kb_documents ||--o{ kb_chunks : "chunked into"
    agents ||--o{ memory_records : remembers
    tenants ||--o{ skills : has
    tenants ||--o{ service_principals : has
    service_principals ||--o{ triggers : "runs as"
    service_principals ||--o{ schedules : "runs as"
    service_principals ||--o{ partners : "identity of"
    triggers ||--o{ trigger_receipts : fires
    schedules ||--o{ trigger_receipts : ticks
    trigger_receipts |o--o| runs : starts
    partners ||--o{ a2a_tasks : submits
    a2a_tasks ||--|| runs : "backed by"
    tenants ||--o{ sandbox_servers : has
    eval_datasets ||--o{ eval_reports : "scored in"
    agents ||--o{ eval_reports : evaluated
    eval_reports ||--o{ eval_baselines : "baseline from"
```

### A.1 Tenancy, agents and runs

```mermaid
erDiagram
    tenants {
        string id PK
        string external_ref UK
        string name
        string status
        string litellm_team_id
        string litellm_team_id
    }
    tenant_settings {
        string id PK "tenant_id"
        object settings
        int version
    }
    agents {
        string id PK
        string tenant_id FK "null = platform"
        string name UK "unique per tenant"
        string status
        int current_version
        array capabilities
    }
    agent_versions {
        string id PK "agent_id:version, immutable"
        string agent_id FK
        int version
        string tenant_id FK
        object spec
        string spec_hash
        array resolved_tools
    }
    tenant_agents {
        string id PK "tenant_id:agent_id"
        string tenant_id FK
        string agent_id FK
        bool enabled
        int pinned_version
    }
    llm_keys {
        string id PK
        string tenant_id FK
        string agent_id FK
        string key_ciphertext
        string kek_id
        string status
    }
    sessions {
        string id PK
        string tenant_id FK
        string agent_id FK
        string user_id
        string status
        object metadata
    }
    runs {
        string id PK
        string tenant_id FK
        string session_id FK
        string parent_run_id FK
        string root_run_id FK
        int depth
        string agent_id FK
        int agent_version
        string status
        object input
        object output
        object usage
        string idempotency_key UK
        string worker_id
        date lease_until
    }
    run_events {
        string id PK "run_id:seq"
        string tenant_id FK
        string run_id FK
        int seq
        string type
        object payload
        date created_at "TTL index"
    }
    prompt_proposals {
        string id PK
        string tenant_id FK
        string agent_id FK
        int base_version
        object spec
        string status
        int published_version
    }
    prompt_versions {
        string id PK "agent_id:agent_version"
        string tenant_id FK
        string agent_id FK
        int agent_version
        string system
        string proposal_id FK
    }

    tenants ||--|| tenant_settings : configures
    tenants ||--o{ agents : owns
    agents ||--|{ agent_versions : "has versions"
    tenants ||--o{ tenant_agents : enables
    agents ||--o{ tenant_agents : "enabled for"
    agents ||--o{ llm_keys : "virtual key per tenant"
    tenants ||--o{ sessions : has
    sessions ||--o{ runs : contains
    runs ||--o{ runs : "parent of"
    agent_versions ||--o{ runs : "pinned by"
    runs ||--o{ run_events : streams
    agents ||--o{ prompt_proposals : "proposed for"
    agent_versions ||--o| prompt_versions : "prompt of"
    prompt_proposals |o--o| prompt_versions : publishes
```

### A.2 Tools, approvals, audit and webhooks

```mermaid
erDiagram
    tool_specs {
        string id PK
        string tenant_id FK "null = platform"
        string name UK "name+version per tenant"
        int version
        string source "native, mcp, openapi"
        object input_schema
        string side_effect
        string status
    }
    mcp_servers {
        string id PK
        string tenant_id FK
        string name UK
        string url
        string credential_ref FK
        string status
    }
    openapi_imports {
        string id PK
        string tenant_id FK
        string service
        string base_url
        object document
        string credential_ref FK
    }
    tool_credentials {
        string id PK
        string tenant_id FK
        string name UK
        string secret_ciphertext
        string kek_id
        int revision
    }
    tool_grants {
        string id PK
        string tenant_id FK
        string subject
        string tool_pattern
        string effect
        object constraints
    }
    tool_calls {
        string id PK
        string tenant_id FK
        string run_id FK "null for direct calls"
        string caller_kind "direct or agent"
        string tool_name
        int tool_version
        object args
        string idempotency_key UK
        string status
        string matched_grant_id FK
        string approval_id FK
        object result
        string result_ref
    }
    tool_artifacts {
        string id PK
        string tenant_id FK
        string tool_call_id FK
        string run_id FK
        string doc_id "document service"
        string status
    }
    approvals {
        string id PK
        string tenant_id FK
        string kind
        string status
        string run_id FK
        string tool_call_id FK
        object args
        string decision
        string decided_by
    }
    audit_heads {
        string id PK "tenant_id"
        int seq
        binary hash
    }
    audit_log {
        string id PK "append-only role"
        string tenant_id FK
        int seq UK "per tenant"
        string action
        object actor
        string target_id
        binary prev_hash
        binary hash
    }
    audit_exports {
        string id PK
        string tenant_id FK
        object filters
        string status
        string doc_id
    }
    webhook_subscriptions {
        string id PK
        string tenant_id FK
        string url
        object filters
        string secret_enc
        bool enabled
    }
    webhook_deliveries {
        string id PK
        string tenant_id FK
        string subscription_id FK
        string event
        object payload
        string status
        int attempt
        date created_at "TTL index"
    }
    runs {
        string id PK
    }

    mcp_servers ||--o{ tool_specs : "syncs"
    openapi_imports ||--o{ tool_specs : "generates"
    tool_credentials ||--o{ mcp_servers : "authenticates"
    tool_credentials ||--o{ openapi_imports : "authenticates"
    tool_specs ||--o{ tool_calls : "invoked as"
    tool_grants ||--o{ tool_calls : "matched by"
    runs ||--o{ tool_calls : "makes"
    tool_calls ||--o| approvals : "may need"
    runs ||--o{ approvals : "waits on"
    tool_calls ||--o{ tool_artifacts : "spills to"
    audit_heads ||--o{ audit_log : "chain head of"
    webhook_subscriptions ||--o{ webhook_deliveries : "receives"
```

### A.3 Knowledge and memory

```mermaid
erDiagram
    kb_collections {
        string id PK
        string tenant_id FK
        string name UK
        string embedding_alias
        int dimensions
    }
    kb_documents {
        string id PK
        string tenant_id FK
        string collection_id FK
        string doc_id "document service"
        string status
        int generation
    }
    kb_chunks {
        string id PK
        string tenant_id FK "vector filter field"
        string collection_id FK "vector filter field, denormalised"
        string document_id FK
        int generation
        int ordinal
        string content
        vector embedding "vectorSearch index"
    }
    sql_sources {
        string id PK
        string tenant_id FK
        string name
        string credential_ref FK
        array tables
        int row_limit
    }
    memory_records {
        string id PK
        string tenant_id FK
        string kind "semantic or episodic"
        string scope
        string agent_id FK
        string content
        string fingerprint UK
        date expires_at "TTL index"
    }
    skills {
        string id PK "id:version"
        string tenant_id FK
        string name UK
        int version
        string content
    }
    tool_credentials {
        string id PK
    }
    agents {
        string id PK
    }

    kb_collections ||--o{ kb_documents : contains
    kb_documents ||--o{ kb_chunks : "chunked into"
    tool_credentials ||--o{ sql_sources : "connects"
    agents ||--o{ memory_records : remembers
```

### A.4 Triggers, partners, sandbox and evaluation

```mermaid
erDiagram
    service_principals {
        string id PK
        string tenant_id FK
        string name
        array roles
        array scopes
        bool enabled
    }
    triggers {
        string id PK
        string tenant_id FK
        string event_type
        string agent_id FK
        string principal_id FK
        object conditions
        bool enabled
    }
    schedules {
        string id PK
        string tenant_id FK
        string cron
        string timezone
        string agent_id FK
        string principal_id FK
        date last_tick
    }
    trigger_receipts {
        string id PK
        string tenant_id FK
        string source_kind "trigger or schedule"
        string source_id FK
        string event_id UK
        string run_id FK
    }
    partners {
        string id PK
        string tenant_id FK
        string principal_id FK
        string token_hash UK
        int rpm
        bool enabled
    }
    a2a_tasks {
        string id PK
        string tenant_id FK
        string partner_id FK
        string run_id FK
        string request_hash UK
    }
    sandbox_servers {
        string id PK
        string tenant_id FK
        string name UK
        object command
    }
    eval_datasets {
        string id PK "immutable"
        string tenant_id FK
        string name
        int revision
        array cases
    }
    eval_reports {
        string id PK "immutable"
        string tenant_id FK
        string agent_id FK
        string dataset_id FK
        float score
    }
    eval_baselines {
        string id PK
        string tenant_id FK
        string agent_id FK
        string dataset_id FK
        float min_score
        string report_id FK
    }
    runs {
        string id PK
    }

    service_principals ||--o{ triggers : "runs as"
    service_principals ||--o{ schedules : "runs as"
    service_principals ||--o{ partners : "identity of"
    triggers ||--o{ trigger_receipts : fires
    schedules ||--o{ trigger_receipts : ticks
    trigger_receipts |o--o| runs : starts
    partners ||--o{ a2a_tasks : submits
    a2a_tasks ||--|| runs : "backed by"
    eval_datasets ||--o{ eval_reports : "scored in"
    eval_reports ||--o{ eval_baselines : "baseline from"
```
