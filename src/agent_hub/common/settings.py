"""Process settings from ``HUB_*`` environment variables (LLD 91 section 7).

Secrets may be given as files: ``HUB_X_FILE`` is read when ``HUB_X`` is unset (LLD 92 section 7).
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

ProcessName = Literal[
    "api",
    "worker",
    "migrate",
    "tool-executor",
    "webhook-dispatcher",
    "knowledge-worker",
    "event-ingestor",
    "scheduler",
    "protocol-gateway",
]

_DEV_DEFAULT_MARKERS = ("change-me", "dev-only", "insecure")


class _FileSecretsSource(PydanticBaseSettingsSource):
    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        env_name = f"HUB_{field_name.upper()}"
        path = os.environ.get(f"{env_name}_FILE")
        if path and env_name not in os.environ:
            return Path(path).read_text().strip(), field_name, False
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for name, field in self.settings_cls.model_fields.items():
            value, key, _ = self.get_field_value(field, name)
            if value is not None:
                values[key] = value
        return values


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HUB_", extra="ignore", case_sensitive=False)

    # Core and connectivity
    env: Literal["dev", "staging", "prod"] = "dev"
    log_level: str = "INFO"
    version: str = "dev"
    database_url: str | None = None
    platform_database_url: str | None = None
    migrate_database_url: str | None = None
    db_pool_size: int = 20
    lg_database_url: str | None = None
    lg_pool_size: int = 20
    redis_url: str | None = None
    # Storage backend. "mongo" swaps every repository for agent_hub.store.mongo (LLD: nosql-migration-plan).
    store_backend: Literal["postgres", "mongo"] = "postgres"
    mongo_url: str | None = None
    mongo_platform_url: str | None = None
    mongo_executor_url: str | None = None
    mongo_migrate_url: str | None = None
    mongo_database: str = "hub"
    mongo_lg_database: str = "hub_lg"
    mongo_event_ttl_days: int | None = None
    mongo_app_password: str | None = None
    mongo_platform_password: str | None = None
    partner_port: int = 8081
    api_port: int = 8080
    internal_port: int = 9000
    uvicorn_workers: int = 1
    max_body_bytes: int = 1_048_576

    # Identity, secrets and signing
    identity_verifier: Literal["shared_secret", "jwks"] = "shared_secret"
    gateway_token_hashes: str = ""
    gateway_id: str = "api-gateway"
    gateway_jwks_url: str | None = None
    gateway_issuer: str | None = None
    gateway_audience: str = "agent-hub"
    gateway_allowed_subjects: str = ""
    role_mapping_path: Path = Path("config/role_mapping.yaml")
    platform_tenant_ref: str = "platform"
    kek: str | None = None
    cursor_signing_key: str | None = None
    grant_signing_key: str | None = None

    # LiteLLM and models
    litellm_base_url: str = "http://litellm:4000"
    litellm_admin_key: str | None = None
    model_aliases_path: Path = Path("config/model_aliases.yaml")
    agents_dir: Path = Path("config/agents")
    llm_key_cache_ttl_s: int = 300
    llm_read_timeout_s: float = 120
    llm_stream_idle_timeout_s: float = 60

    # Runs, events and streaming
    fair_queue_enabled: bool = True
    worker_concurrency: int = 20
    worker_shutdown_grace_s: float = 30
    run_lease_ttl_s: int = 30
    run_heartbeat_s: float = 10
    run_reclaim_idle_ms: int = 60_000
    run_recovery_interval_s: float = 15
    run_max_attempts: int = 3
    runs_stream_maxlen: int = 1_000_000
    graph_cache_size: int = 512
    events_stream_maxlen: int = 20_000
    events_ttl_s: int = 86_400
    events_delta_flush_ms: int = 50
    fanout_readers: int = 4
    fanout_subscriber_buffer: int = 1000
    sse_heartbeat_s: float = 15
    sse_max_connections: int = 5000
    tenant_cache_ttl_s: float = 60
    tenant_settings_cache_ttl_s: float = 30

    # Tools and webhooks (R1)
    executor_database_url: str | None = None
    executor_concurrency: int = 100
    executor_shutdown_grace_s: float = 10
    tool_result_inline_max_bytes: int = 65_536
    tool_cache_max_entries: int = 2000
    tool_cache_max_entry_bytes: int = 262_144
    tools_stream_maxlen: int = 1_000_000
    egress_allow_private: str = ""
    egress_proxy: str | None = None
    egress_max_redirects: int = Field(default=3, ge=0, le=10)
    artifacts_enabled: bool = False
    doc_service_url: str | None = None
    doc_service_api_key: str | None = None
    doc_service_timeout_s: float = 30
    artifact_max_bytes: int = 8_388_608
    artifact_retention_days: int = 30
    webhook_timeout_s: float = 10
    webhook_concurrency: int = 200

    memory_backend: str = "postgres"
    sandbox_backend: Literal["disabled", "docker", "kubernetes"] = "disabled"
    # D-051: gVisor runsc is the production default; kata-runtime is optional where installed.
    sandbox_runtime: Literal["runsc", "kata-runtime"] = "runsc"
    sandbox_runtime_class: Literal["gvisor", "runsc", "kata"] = "gvisor"
    # D-052: dedicated DB tier is not offered in v1 (shared Postgres + RLS only).
    dedicated_database_tier: Literal["none"] = "none"
    sandbox_image: str = ""
    sandbox_browser_image: str = ""
    sandbox_workspace_root: Path = Path("/var/lib/agent-hub/workspaces")
    sandbox_browser_network: str = ""
    sandbox_proxy_url: str = ""
    sandbox_namespace: str = "agent-hub-sandbox"
    sandbox_memory_mb: int = Field(default=512, ge=128, le=4096)
    sandbox_timeout_s: int = Field(default=120, ge=1, le=120)
    kubernetes_api_url: str = "https://kubernetes.default.svc"
    kubernetes_token_path: Path = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
    kubernetes_ca_path: Path = Path("/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")

    # Observability
    otel_exporter_otlp_endpoint: str | None = Field(default=None, alias="OTEL_EXPORTER_OTLP_ENDPOINT")
    otel_service_name: str | None = Field(default=None, alias="OTEL_SERVICE_NAME")
    langfuse_host: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    langfuse_sample_rate: float = 1.0

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings, env_settings, _FileSecretsSource(settings_cls), dotenv_settings)

    @field_validator("langfuse_sample_rate")
    @classmethod
    def _rate(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError("must be between 0 and 1")
        return value

    @property
    def token_hashes(self) -> list[str]:
        return [h.strip().lower() for h in self.gateway_token_hashes.split(",") if h.strip()]

    @property
    def allowed_subjects(self) -> list[str]:
        return [s.strip() for s in self.gateway_allowed_subjects.split(",") if s.strip()]

    def require(self, process: ProcessName) -> None:
        """Fail fast when a variable required by ``process`` is missing (LLD 91 section 7)."""
        required: dict[ProcessName, list[str]] = {
            "api": [
                "database_url",
                "platform_database_url",
                "redis_url",
                "kek",
                "cursor_signing_key",
                "grant_signing_key",
            ],
            "event-ingestor": ["database_url", "redis_url"],
            "scheduler": ["database_url", "redis_url"],
            "protocol-gateway": ["database_url", "redis_url", "kek", "grant_signing_key"],
            "knowledge-worker": [
                "database_url",
                "redis_url",
                "kek",
                "doc_service_url",
                "doc_service_api_key",
            ],
            "worker": ["database_url", "lg_database_url", "redis_url", "kek", "grant_signing_key"],
            "migrate": ["migrate_database_url", "lg_database_url", "redis_url"],
            "tool-executor": ["executor_database_url", "redis_url", "kek", "grant_signing_key"],
            "webhook-dispatcher": ["database_url", "redis_url", "kek"],
        }
        names = required[process]
        if self.store_backend == "mongo":
            swap = {
                "database_url": "mongo_url",
                "platform_database_url": "mongo_platform_url",
                "executor_database_url": "mongo_executor_url",
                "migrate_database_url": "mongo_migrate_url",
                "lg_database_url": "mongo_url",
            }
            names = list(dict.fromkeys(swap.get(name, name) for name in names))
        missing = [f"HUB_{name.upper()}" for name in names if not getattr(self, name)]
        if self.artifacts_enabled and process in ("api", "tool-executor"):
            missing += [
                f"HUB_{name.upper()}"
                for name in ("doc_service_url", "doc_service_api_key")
                if not getattr(self, name)
            ]
        if process == "api" and self.identity_verifier == "shared_secret" and not self.token_hashes:
            missing.append("HUB_GATEWAY_TOKEN_HASHES")
        if process == "api" and self.identity_verifier == "jwks" and not self.gateway_jwks_url:
            missing.append("HUB_GATEWAY_JWKS_URL")
        if missing:
            raise RuntimeError(f"missing required settings for {process}: {', '.join(missing)}")
        if self.env == "prod":
            for name in ("kek", "cursor_signing_key", "litellm_admin_key", "grant_signing_key"):
                value = getattr(self, name) or ""
                if any(marker in value for marker in _DEV_DEFAULT_MARKERS):
                    raise RuntimeError(f"HUB_{name.upper()} looks like a development default")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
