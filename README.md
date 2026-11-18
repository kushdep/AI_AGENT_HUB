# Agent Hub

A multi-tenant AI Agent Hub: a shared platform that runs agents for dashboards, the internal CRM, and other client applications. It exposes chat (streaming), direct tool execution, async jobs, event-triggered agents, and MCP / A2A interoperability.

**Stack:** Python, FastAPI, LangGraph plus a custom runtime, LiteLLM as the model gateway, Postgres (row-level security, pgvector), Redis Streams, and the existing private document service. Docker Compose first, ready for Kubernetes later.

**Status:** R0/R1 code is present and unit-tested. An R2 implementation slice adds tenant agent publishing, durable child runs, four multi-agent graphs, token-aware compaction, and document retrieval. R2 is not release-complete; R3/R4 implementation remains pending. See the [R2–R4 plan](docs/implementation/r2-r4-plan.md) and [execution status](docs/implementation/r2-r4-status.md).

## Running locally

Requires [uv](https://docs.astral.sh/uv/), Docker, and the LiteLLM deployment running (its `litellm_default` network).

```bash
make install          # uv sync with dev dependencies
make secrets          # writes ./secrets/* (set LITELLM_MASTER_KEY first)
make env              # copies .env.example to .env
make up               # builds the image, runs migrations, starts api, worker, postgres, redis
make check            # ruff, mypy, import-linter, pytest
```

The public API listens on `HUB_API_HOST_PORT` (default 8080) and probes on port 9000 inside the containers.

## Documentation

| Document | Purpose |
|----------|---------|
| [docs/hld/HLD.md](docs/hld/HLD.md) | High-level design: requirements, architecture, components, flows, patterns, NFRs, risks, roadmap |
| [docs/hld/decision-log.md](docs/hld/decision-log.md) | Every architecture decision, with options considered and rationale |
| [docs/guides/scenario-handbook.md](docs/guides/scenario-handbook.md) | How every major request scenario is handled (entry points, agents, tools, failures, recovery) |
| [docs/lld/README.md](docs/lld/README.md) | Low-level design index (R0–R4), doc template, open questions |
| [docs/lld/00-overview.md](docs/lld/00-overview.md) | Conventions, package layout, processes, cross-cutting rules |

## Release roadmap

| Release | Theme | LLD status |
|---------|-------|------------|
| R0 | Foundation: runs, streaming, identity, tenancy, LiteLLM | Drafted, implemented |
| R1 | Tools and a governed single agent: tool registry, policy, approvals, audit, async jobs | Implemented; live baseline verification pending |
| R2 | Multi-agent and knowledge: router, orchestrators, Plan-and-Execute, Agentic RAG | [Partial implementation](docs/implementation/r2-r4-status.md) |
| R3 | Memory, triggers and interoperability: long-term memory, events, scheduler, MCP / A2A, embed SDK | Not started |
| R4 | Scale and hardening: evals, capacity, Kubernetes, isolation hardening | Not started |

## Related systems

- **LiteLLM gateway:** existing deployment in `/Users/anshulgupta/Desktop/LLM_AI_GW/litellm` (proxy on port 4000).
- **API gateway + AMS:** existing; it authorizes every client request before it reaches the Hub.

## R2 development

Run `make check` for local verification. Migration `0003_r2` is required for the new runtime and requires pgvector. Review and test it against a disposable database before deployment. Opt-in integration checks use `HUB_TEST_POSTGRES_URL` and refuse an existing `hub` or `lg` schema:

```bash
HUB_TEST_POSTGRES_URL=postgresql://owner:password@localhost/disposable_db uv run pytest tests/integration -q
```

Tenant admins create a draft with `POST /v1/agents`, then publish its full hub/v1 spec with `POST /v1/agents/{id}/versions`. Published versions are immutable. Control graphs require the `fast` alias; tenant bounds cap the agent's requested bounds. `GET /v1/agents?capability=research` discovers enabled versions.

The optional knowledge path accepts UTF-8 text documents through `/v1/knowledge`. Configure the document-service URL and its issued API key in `secrets/hub_doc_service_api_key`, allow the `embed` alias in tenant settings **before provisioning the embedding agent's LiteLLM key**, and grant `kb.search` to the agent/caller. Then run `make up-knowledge`. Query results carry verified `[kb:document:chunk]` markers. A knowledge spec can restrict collections; an explicit empty list denies all, while an omitted list allows tenant collections under tool policy and RLS.

`hub-router` targets enabled platform agents by `platform:<name>`; both the router and its targets must be enabled for a tenant. Explicit agent calls bypass routing. Root events expose child lifecycle and result summaries; child token streams remain separate.

SQL/CRM validation, deep research/skills, production router accuracy, and the R3/R4 features are still pending. The execution ledger lists the remaining gates.
