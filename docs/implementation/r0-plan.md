# R0 Implementation Plan

**Status:** Approved. **Scope:** R0 only (LLD 01-07 and the R0 parts of shared 90-92).

## Goal and exit criteria

A tenant-scoped run is submitted through gateway headers, executed by a worker through LiteLLM, streamed back over SSE, can be cancelled, and resumes from its checkpoint after a worker crash ([LLD 00 section 1](../lld/00-overview.md)).

Verification in this pass is **unit tests only**. Written but not yet proven against real infrastructure:

- RLS isolation and the Alembic migration (needs real Postgres)
- AsyncPostgresSaver checkpointing
- The chaos test (kill a worker mid-run, resume elsewhere)

These are verified when the Compose stack runs, or when integration tests are added.

## Toolchain

- `uv` installed on the host; it manages Python 3.12 for the project.
- `ruff` (lint and format), `mypy`, `import-linter` contracts that mirror [LLD 00 section 4](../lld/00-overview.md#module-dependency-rules).
- No git operations in this pass.

## Milestones

| # | Milestone | Contents | LLD |
|---|-----------|----------|-----|
| M0 | Scaffold | `pyproject.toml`, src layout, `agent-hub` CLI (`api`, `worker`, `migrate`), `config/*.yaml`, import-linter contracts | 00, 91 |
| M1 | `common` | `<prefix>_<ULID>` ids, `HubError` and error envelope, time helpers, AES-256-GCM with `kek_id` prefix, HMAC cursors, request id validation, `Settings` (`HUB_*`) | 00, 91 |
| M2 | `store` + migration | SQLAlchemy models for R0 tables, `tenant_session()` with `set_config('app.tenant_id', ..., true)`, repositories; Alembic 0001 with roles, RLS + FORCE RLS, platform-visible policies, SECURITY DEFINER maintenance functions, `lg` schema, initial `run_events` partitions | 01, 90 |
| M3 | `identity` + `tenancy` | Service token verifier, header parsing into `Principal` contextvar, role mapping, FastAPI dependency; tenant resolution with 30 s cache and suspended check; tenant settings; LiteLLM team and virtual key provisioning with encrypted storage | 01 |
| M4 | `events` | Envelope and event types, Lua `INCR` + `XADD` publisher, resume-from-seq reader, archiver to `run_events` | 04 |
| M5 | `runs` | State machine, `RunManager` (admission with tenant slots and one active run per session, idempotency, commit then publish to `hub:runs`, cancellation) | 03 |
| M6 | `llm` | Alias resolver, decrypted key cache, `ChatOpenAI` against LiteLLM with `X-Request-Id` header and metadata, usage and cost accounting, error mapping | 06 |
| M7 | `graphs` + `worker` | Graph registry, `RunContext`, `GraphDeps`, node wrapper, `chat` template, AsyncPostgresSaver in schema `lg`; consumer loop (`XREADGROUP`, 30 s lease, 10 s heartbeat, `XAUTOCLAIM` recovery, cooperative cancel), maintenance leader (delayed zset, stale queued re-enqueue) | 03, 05 |
| M8 | `api` | FastAPI app, request id and error envelope middleware, all R0 endpoints in LLD 02 section 3.1 (sessions, runs, events JSON/SSE with `Last-Event-ID` and archive fallback, cancel, agents, settings, admin tenants and agents, health) | 02 |
| M9 | `observability` | structlog with `tenant_id` / `run_id` / `request_id` bound in every process, OpenTelemetry spans, R0 Prometheus metrics, Langfuse callback when keys are set | 07 |
| M10 | Deployment | `Dockerfile`, `compose.yaml` (Postgres with pgvector, Redis, api, worker, migrate, external `litellm_default` network), `.env.example`, `Makefile` | 92 |

## Unit tests

Tools: `pytest`, `pytest-asyncio`, `fakeredis` (with Lua), `respx`.

| Area | What is tested |
|------|----------------|
| `common` | Id formats, request id sanitization, encryption round trip and wrong-KEK failure, cursor tamper detection, settings validation |
| `identity` | Service token and header failures map to the right error codes, role mapping |
| `runs` | State machine transitions (legal and illegal), admission rules, idempotency hash comparison |
| `events` | Publisher seq ordering under Lua, reader resume, SSE framing |
| `worker` | Lease, heartbeat and reclaim logic |
| `llm` | Alias resolution; LiteLLM calls mocked with `respx`: headers, metadata, usage, error mapping |
| `graphs` | `chat` graph with a fake chat model and in-memory checkpointer |
| `api` | Routes via `httpx.AsyncClient` with faked store and queue: ownership 404s, error envelope, `X-Request-Id` echo |
| Architecture | import-linter contracts |

## Defaults

- CLI framework: `typer`.
- Dependencies locked in `uv.lock`.
- MinIO and Langfuse are left out of the R0 Compose file (not required by R0).

## Out of scope

- R1: tools, policy, tool-executor, approvals, guardrails, audit, jobs and webhooks.
- Integration, tenancy, end-to-end and chaos test suites.
- Kubernetes manifests.
