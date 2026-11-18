# LLD 92: Deployment (Docker Compose)

**Release:** R0 + R1. **Status:** Draft, revision 2 (tool-suite amendments).
**HLD decision:** Docker Compose first, Kubernetes later (D-006 in the [decision log](../../hld/decision-log.md)).

## 1. Purpose and scope

**In scope**
- The Compose topology for local development, CI end-to-end tests and the first production-like environment.
- Networks, ports, volumes, health checks, startup order, scaling, secrets handling.
- Connecting to the existing LiteLLM deployment (`/Users/anshulgupta/Desktop/LLM_AI_GW/litellm`).
- How the same services map to Kubernetes later.

**Out of scope**
- The API gateway and AMS (owned by other teams; the gateway reaches the Hub on the `edge` network).
- LiteLLM's own Compose file (unchanged except joining a shared network).

## 2. Topology

```mermaid
flowchart LR
  subgraph edgeNet [edge network]
    Gw["API Gateway (external)"]
  end
  subgraph hubNet [hub network]
    Api["hub-api x N"]
    Worker["hub-worker x N"]
    Exec["hub-tool-executor x N"]
    Disp["hub-webhook-dispatcher x N"]
    Mig["hub-migrate (one-shot)"]
    Pg[("postgres 16 + pgvector")]
    Rd[("redis 7")]
    Otel["otel-collector"]
    Prom["prometheus"]
    Graf["grafana"]
    Lf["langfuse (profile)"]
  end
  subgraph llmNet [litellm_default network]
    LiteLLM["litellm :4000"]
  end
  subgraph docNet [document service network, optional]
    Docs["existing document service"]
  end
  Gw -->|"8080"| Api
  Api --> Pg
  Api --> Rd
  Worker --> Pg
  Worker --> Rd
  Exec --> Pg
  Exec --> Rd
  Exec -.->|"artifacts enabled"| Docs
  Api -.->|"artifacts enabled"| Docs
  Disp --> Pg
  Disp --> Rd
  Api --> LiteLLM
  Worker --> LiteLLM
  Api --> Otel
  Worker --> Otel
  Prom --> Api
  Prom --> Worker
  Graf --> Prom
```

Networks:
- `hub` (internal bridge): all Hub services and stateful dependencies.
- `edge`: only `hub-api` port 8080, shared with the gateway. Internal port 9000 is never on `edge`.
- `litellm_default` (external): created by the LiteLLM Compose project; joined by `hub-api` (key provisioning) and `hub-worker` (model calls) only.
- `hub-tool-executor` and `hub-webhook-dispatcher` get an additional `egress` network for outbound calls to tool targets, search and extraction providers, and webhook receivers; other services have no route to the internet in production.
- `doc_service` (external, optional): the network of the existing document service. Joined by `hub-tool-executor` and `hub-api` only, and only when `HUB_ARTIFACTS_ENABLED=true` (section 6a).

## 3. Services

| Service | Image | Command | Replicas (dev / prod-like) | Ports | Depends on |
|---------|-------|---------|-----------------------------|-------|------------|
| `hub-migrate` | `agent-hub:<ver>` | `agent-hub migrate` | 1, runs to completion | - | postgres, redis healthy |
| `hub-api` | `agent-hub:<ver>` | `agent-hub api` | 1 / 3 | 8080 (edge), 9000 (hub) | migrate completed |
| `hub-worker` | `agent-hub:<ver>` | `agent-hub worker` | 1 / 4 | 9000 | migrate completed |
| `hub-tool-executor` | `agent-hub:<ver>` | `agent-hub tool-executor` | 1 / 2 | 9000 | migrate completed |
| `hub-webhook-dispatcher` | `agent-hub:<ver>` | `agent-hub webhook-dispatcher` | 1 / 2 | 9000 | migrate completed |
| `postgres` | `pgvector/pgvector:pg16` | - | 1 | 5433 on host (dev only) | - |
| `redis` | `redis:7-alpine` | `redis-server /etc/redis/redis.conf` | 1 | 6380 on host (dev only) | - |
| `otel-collector` | `otel/opentelemetry-collector-contrib` | - | 1 | - | - |
| `prometheus` | `prom/prometheus` | - | 1 | 9091 on host | - |
| `grafana` | `grafana/grafana` | - | 1 | 3001 on host | prometheus |
| `langfuse` | `langfuse/langfuse` (profile `langfuse`) | - | 1 | 3002 on host | its own Postgres / ClickHouse |

Host ports avoid the LiteLLM stack's `5432` (its Postgres), `4000` and `9090` (its Prometheus).

## 4. Compose file (excerpt)

```yaml
name: agent-hub

x-hub: &hub
  image: ${HUB_IMAGE:-agent-hub:dev}
  env_file: [.env]
  restart: unless-stopped
  networks: [hub]
  depends_on:
    hub-migrate: { condition: service_completed_successfully }
  healthcheck:
    test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:9000/healthz')"]
    interval: 10s
    timeout: 3s
    retries: 5
    start_period: 20s
  stop_grace_period: 40s
  read_only: true
  tmpfs: [/tmp]
  user: "10001:10001"

services:
  hub-migrate:
    image: ${HUB_IMAGE:-agent-hub:dev}
    env_file: [.env]
    command: ["agent-hub", "migrate"]
    networks: [hub]
    depends_on:
      postgres: { condition: service_healthy }
      redis: { condition: service_healthy }
    restart: "no"

  hub-api:
    <<: *hub
    command: ["agent-hub", "api"]
    environment: { OTEL_SERVICE_NAME: agent-hub-api }
    ports: ["8080:8080"]
    networks: [hub, edge, litellm_default]

  hub-worker:
    <<: *hub
    command: ["agent-hub", "worker"]
    environment: { OTEL_SERVICE_NAME: agent-hub-worker }
    networks: [hub, litellm_default]
    deploy: { replicas: 2 }

  hub-tool-executor:
    <<: *hub
    command: ["agent-hub", "tool-executor"]
    environment: { OTEL_SERVICE_NAME: agent-hub-tool-executor }
    networks: [hub, egress]

  hub-webhook-dispatcher:
    <<: *hub
    command: ["agent-hub", "webhook-dispatcher"]
    environment: { OTEL_SERVICE_NAME: agent-hub-webhook-dispatcher }
    networks: [hub, egress]

  postgres:
    image: pgvector/pgvector:pg16
    environment:
      POSTGRES_DB: agent_hub
      POSTGRES_USER: hub_owner
      POSTGRES_PASSWORD_FILE: /run/secrets/pg_owner_password
    secrets: [pg_owner_password]
    volumes:
      - pg_data:/var/lib/postgresql/data
      - ./deploy/postgres/init:/docker-entrypoint-initdb.d:ro   # roles + schemas (LLD 90 section 3)
    command: ["postgres", "-c", "max_connections=400", "-c", "shared_buffers=1GB"]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U hub_owner -d agent_hub"]
      interval: 2s
      retries: 30
    ports: ["127.0.0.1:5433:5432"]
    networks: [hub]

  redis:
    image: redis:7-alpine
    command: ["redis-server", "/etc/redis/redis.conf"]
    volumes:
      - redis_data:/data
      - ./deploy/redis/redis.conf:/etc/redis/redis.conf:ro
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 2s
      retries: 30
    ports: ["127.0.0.1:6380:6379"]
    networks: [hub]

  otel-collector:
    image: otel/opentelemetry-collector-contrib
    volumes: [./deploy/otel/config.yaml:/etc/otelcol-contrib/config.yaml:ro]
    networks: [hub]

  prometheus:
    image: prom/prometheus
    volumes:
      - ./deploy/prometheus/prometheus.yml:/etc/prometheus/prometheus.yml:ro
      - ./deploy/prometheus/alerts.yml:/etc/prometheus/alerts.yml:ro
      - prom_data:/prometheus
    ports: ["127.0.0.1:9091:9090"]
    networks: [hub]

  grafana:
    image: grafana/grafana
    volumes: [./deploy/grafana:/etc/grafana/provisioning:ro, grafana_data:/var/lib/grafana]
    ports: ["127.0.0.1:3001:3000"]
    networks: [hub]

networks:
  hub: { internal: true }
  edge: { name: ${HUB_EDGE_NETWORK:-gateway_edge}, external: true }
  litellm_default: { external: true }
  egress: {}

volumes: { pg_data: {}, redis_data: {}, prom_data: {}, grafana_data: {} }

secrets:
  pg_owner_password: { file: ./secrets/pg_owner_password }
```

With artifacts enabled, an override file `compose.artifacts.yaml` adds the document-service network and key:

```yaml
services:
  hub-tool-executor:
    networks: [hub, egress, doc_service]
    secrets: [hub_doc_service_api_key]
    environment: { HUB_ARTIFACTS_ENABLED: "true", HUB_DOC_SERVICE_API_KEY_FILE: /run/secrets/hub_doc_service_api_key }
  hub-api:
    networks: [hub, edge, litellm_default, doc_service]
    secrets: [hub_doc_service_api_key]
    environment: { HUB_ARTIFACTS_ENABLED: "true", HUB_DOC_SERVICE_API_KEY_FILE: /run/secrets/hub_doc_service_api_key }
networks:
  doc_service: { name: ${HUB_DOC_SERVICE_NETWORK:-doc_service_default}, external: true }
secrets:
  hub_doc_service_api_key: { file: ./secrets/hub_doc_service_api_key }
```

`docker compose -f compose.yaml -f compose.artifacts.yaml up`. The worker and webhook dispatcher never join `doc_service` or receive the key.

`deploy.replicas` works with `docker compose up` (Compose v2). Scaling at runtime: `docker compose up -d --scale hub-worker=4`. Only `hub-api` publishes a host port, so it cannot be scaled past one replica on a single host without a load balancer; in prod-like setups the gateway (or a Traefik / Nginx sidecar on `edge`) balances across `hub-api` replicas by service DNS.

### 4.1 Redis configuration

```
appendonly yes
appendfsync everysec
maxmemory 4gb
maxmemory-policy noeviction     # queues must never be evicted
save ""                         # AOF only
```

`noeviction` makes Redis reject writes when full rather than silently dropping stream entries; the `hub_redis_memory_used_ratio` alert fires at 80 %.

### 4.2 Postgres init

`deploy/postgres/init/01-roles.sql` creates `hub_app`, `hub_executor`, `hub_platform`, `hub_lg` with passwords from env-provided files, creates schemas `hub` and `lg`, and installs extensions `vector` and `pgcrypto`. Everything else is Alembic.

## 5. Startup and shutdown

```mermaid
sequenceDiagram
  participant C as Compose
  participant PG as postgres
  participant R as redis
  participant M as hub-migrate
  participant S as Hub services
  C->>PG: start, wait healthy
  C->>R: start, wait healthy
  C->>M: run
  M->>PG: alembic upgrade head, RLS, partitions, lg setup
  M->>R: XGROUP CREATE (runs, tools, webhooks) MKSTREAM
  M->>PG: sync config/agents (new versions)
  M-->>C: exit 0
  C->>S: start api, worker, tool-executor, dispatcher
  S->>S: /readyz true when DB, Redis (and LiteLLM for api/worker) reachable
```

- `/healthz`: process alive. `/readyz`: dependencies reachable and (worker) consumer loop running. LiteLLM being down makes `/readyz` false for api and worker but does not crash them.
- **Shutdown** (`SIGTERM`, 40 s grace): api stops accepting connections and closes SSE streams with a final `: closing` comment (clients reconnect with `Last-Event-ID`); workers stop claiming, finish or checkpoint current runs within `HUB_WORKER_SHUTDOWN_GRACE_S`, then release leases so other workers resume immediately; executors finish in-flight calls; dispatchers finish in-flight deliveries.

## 6. Connecting to LiteLLM

1. Start LiteLLM from `/Users/anshulgupta/Desktop/LLM_AI_GW/litellm` (`docker compose up -d`); its default network is `litellm_default`.
2. Hub services on that network reach it at `http://litellm:4000` (`HUB_LITELLM_BASE_URL`).
3. `HUB_LITELLM_ADMIN_KEY` is the LiteLLM master key; only `hub-api` uses it (team and key provisioning).
4. LiteLLM must have `DATABASE_URL` set (it does in its Compose file), because teams and virtual keys require its database.
5. Model groups named in `config/model_aliases.yaml` must exist in LiteLLM (`/model/info` is checked by `hub-api` at startup; missing groups are logged as warnings and the alias is marked unavailable).

If LiteLLM runs on another host, drop the external network and point `HUB_LITELLM_BASE_URL` at its URL (TLS required when `HUB_ENV=prod`).

## 6a. Connecting to the existing document service (optional)

Agent Hub stores durable files (large tool results, `web.fetch` spills, audit exports) in the existing FITSIB document service instead of running its own object store ([decision D-031](../../hld/decision-log.md)).

1. The document-service owners issue Agent Hub its own API key (sent as `X-API-Key`); store it in `./secrets/hub_doc_service_api_key`.
2. Set `HUB_DOC_SERVICE_URL` to the service's internal base URL (the one other backends use for `/internal/documents`, not the public viewer URL).
3. Start with `compose.artifacts.yaml` (section 4). `/readyz` of `hub-tool-executor` and `hub-api` then includes a TCP connect check to the `HUB_DOC_SERVICE_URL` host (no document-service health endpoint is assumed); a failure marks them not ready for artifact work but basic tool execution continues.
4. Without these steps (`HUB_ARTIFACTS_ENABLED=false`, the default), no document-service setting is needed and readiness ignores it.

Agent Hub uploads only with `visibility=private` and the categories in [shared/90 section 9](90-data-model.md#9-files-in-the-existing-document-service), and deletes its own files when their Hub retention expires.

## 7. Secrets and configuration

- `.env` holds non-secret settings; secrets are provided as files under `./secrets/` (git-ignored) and read through `*_FILE` variants (`HUB_KEK_FILE`, `HUB_GRANT_SIGNING_KEY_FILE`, `HUB_LITELLM_ADMIN_KEY_FILE`, database URLs with passwords). pydantic-settings reads `X_FILE` when `X` is unset.
- `make secrets` generates development secrets (random KEK, signing keys, DB passwords).
- Production-like environments mount secrets from the platform secret store instead of files.

## 8. Capacity starting point (prod-like single host)

| Service | CPU / memory per replica | Notes |
|---------|--------------------------|-------|
| hub-api | 1 vCPU / 1 GiB | ~2,000 concurrent SSE streams per replica comfortably |
| hub-worker | 1 vCPU / 2 GiB | 20 concurrent runs (I/O bound on LLM calls) |
| hub-tool-executor | 0.5 vCPU / 512 MiB | 100 concurrent calls |
| hub-webhook-dispatcher | 0.25 vCPU / 256 MiB | |
| postgres | 4 vCPU / 8 GiB | Connection budget: (api 3 + worker 4 + exec 2 + disp 2) x 20 + lg 4 x 20 = 300 < 400 |
| redis | 1 vCPU / 4 GiB | |

Beyond one host, move to Kubernetes (section 9) or add PgBouncer in transaction mode (compatible with `set_config(..., true)` because the setting is transaction-local; prepared statements must be disabled in asyncpg).

## 9. Kubernetes mapping (later)

| Compose | Kubernetes |
|---------|------------|
| `hub-api` | Deployment + Service + Ingress (from gateway), HPA on CPU and SSE connections |
| `hub-worker` | Deployment, KEDA scaler on `hub:runs` pending entries |
| `hub-tool-executor` | Deployment, KEDA on `hub:tools`; NetworkPolicy allowing egress only via proxy |
| `hub-webhook-dispatcher` | Deployment, KEDA on `hub:webhooks` |
| `hub-migrate` | Job (Helm pre-upgrade hook) |
| postgres | Managed Postgres (with pgvector) or CloudNativePG operator |
| redis | Managed Redis or Redis Operator (AOF on) |
| document service (external) | Unchanged; reached through a NetworkPolicy egress rule from executor and api only |
| secrets files | External Secrets / Vault CSI |
| networks | NetworkPolicies (default deny, explicit allow per service) |

## 10. Tests and open questions

**Tests**
- `docker compose up` from a clean checkout reaches all services healthy in under 2 minutes (CI job).
- E2E suite runs against the Compose stack with scripted gateway headers.
- Chaos: `docker kill` a worker during a run; run resumes on the other replica.

**Open questions**
1. Which network does the existing API gateway use, so the `edge` network name can be fixed?
2. Should the Hub share LiteLLM's Prometheus and Grafana instead of running its own?
3. Is a single-host Compose deployment acceptable for the first production tenants, or is Kubernetes needed before go-live?


## R2 amendment

The knowledge profile adds hub-knowledge-worker. `make up-knowledge` combines the base and document-service override with this profile. API, tool executor and knowledge worker need the document-service network; embedding callers also need LiteLLM connectivity. Tokenizer data is baked into the image for offline read-only workers. Real Compose smoke tests and production rollout remain unverified.
