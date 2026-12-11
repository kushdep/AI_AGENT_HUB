"""Process settings from ``HUB_*`` environment variables (LLD 91 section 7).

Secrets may be given as files: ``HUB_X_FILE`` is read when ``HUB_X`` is unset (LLD 92 section 7).
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator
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
# Processes that build a Model Client (workflow llm steps, runs, embeddings, kb.search).
_MODEL_CALLERS: tuple[ProcessName, ...] = (
    "api",
    "worker",
    "tool-executor",
    "knowledge-worker",
    "protocol-gateway",
)
# A local model takes 1-3 minutes per document, so direct mode raises the LLM timeouts unless set.
DIRECT_LLM_READ_TIMEOUT_S = 300.0
DIRECT_LLM_STREAM_IDLE_TIMEOUT_S = 120.0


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
    db_pool_size: int = 20
    lg_pool_size: int = 20
    redis_url: str | None = None
    # MongoDB storage (a replica set: transactions need one); separate users per process role.
    mongo_url: str | None = None
    mongo_platform_url: str | None = None
    mongo_executor_url: str | None = None
    mongo_migrate_url: str | None = None
    mongo_database: str = "hub"
    mongo_lg_database: str = "hub_lg"
    # Vehicle service history records (vehicles, visits, report snapshots): a database of their own.
    service_history_database: str = "service_history"
    mongo_event_ttl_days: int | None = None
    mongo_app_password: str | None = None
    mongo_platform_password: str | None = None
    partner_port: int = 8081
    api_port: int = 8080
    internal_port: int = 9000
    uvicorn_workers: int = 1
    max_body_bytes: int = 1_048_576
    # Browser origins allowed to call the API (CORS), comma-separated, e.g. "http://localhost:5173".
    # Empty: no CORS headers, so browsers on other origins are refused.
    cors_origins: str = ""
    max_upload_bytes: int = 100 * 1_048_576  # multipart workflow invokes (documents)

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
    # "litellm": every call goes through LiteLLM with a (tenant, agent) virtual key (D-002, D-028).
    # "direct": one OpenAI-compatible endpoint such as a local Ollama, with a fixed key; LiteLLM team/key
    # provisioning is skipped and cost is reported as 0 (D-056).
    llm_backend: Literal["litellm", "direct"] = "litellm"
    llm_base_url: str | None = None  # direct only, e.g. http://host.docker.internal:11434/v1
    llm_api_key: str | None = None  # direct only; Ollama ignores it
    litellm_base_url: str = "http://litellm:4000"
    litellm_admin_key: str | None = None
    model_aliases_path: Path = Path("config/model_aliases.yaml")
    agents_dir: Path = Path("config/agents")
    workflows_dir: Path = Path("config/workflows")
    llm_key_cache_ttl_s: int = 300
    # Defaults are for LiteLLM; direct mode raises them to 300 / 120 unless set explicitly.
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
    executor_concurrency: int = 100
    executor_shutdown_grace_s: float = 10
    tool_result_inline_max_bytes: int = 65_536
    tool_cache_max_entries: int = 2000
    tool_cache_max_entry_bytes: int = 262_144
    tools_stream_maxlen: int = 1_000_000
    egress_allow_private: str = ""
    egress_proxy: str | None = None
    egress_max_redirects: int = Field(default=3, ge=0, le=10)
    # docling-serve for doc.parse (tool executor only). Its host may be private (host.docker.internal):
    # only doc.parse's own client may reach it; the shared egress policy is unchanged.
    docling_base_url: str | None = None  # e.g. http://host.docker.internal:5001
    docling_convert_path: str = "/v1/convert/source"
    docling_api_key: str | None = None  # sent as X-Api-Key when docling-serve requires one
    artifacts_enabled: bool = False
    doc_service_url: str | None = None
    doc_service_api_key: str | None = None
    doc_service_timeout_s: float = 30
    artifact_max_bytes: int = 8_388_608
    artifact_retention_days: int = 30
    webhook_timeout_s: float = 10
    webhook_concurrency: int = 200

    memory_backend: str = "builtin"
    sandbox_backend: Literal["disabled", "docker", "kubernetes"] = "disabled"
    # D-051: gVisor runsc is the production default; kata-runtime is optional where installed.
    sandbox_runtime: Literal["runsc", "kata-runtime"] = "runsc"
    sandbox_runtime_class: Literal["gvisor", "runsc", "kata"] = "gvisor"
    # D-052: dedicated DB tier is not offered in v1 (one shared database, tenant-scoped access only).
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

    @model_validator(mode="after")
    def _direct_llm_timeouts(self) -> Settings:
        if self.llm_backend == "direct":
            if "llm_read_timeout_s" not in self.model_fields_set:
                self.llm_read_timeout_s = DIRECT_LLM_READ_TIMEOUT_S
            if "llm_stream_idle_timeout_s" not in self.model_fields_set:
                self.llm_stream_idle_timeout_s = DIRECT_LLM_STREAM_IDLE_TIMEOUT_S
        return self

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
                "mongo_url",
                "mongo_platform_url",
                "redis_url",
                "kek",
                "cursor_signing_key",
                "grant_signing_key",
            ],
            "event-ingestor": ["mongo_url", "redis_url"],
            "scheduler": ["mongo_url", "redis_url"],
            "protocol-gateway": ["mongo_url", "redis_url", "kek", "grant_signing_key"],
            "knowledge-worker": [
                "mongo_url",
                "redis_url",
                "kek",
                "doc_service_url",
                "doc_service_api_key",
            ],
            "worker": ["mongo_url", "redis_url", "kek", "grant_signing_key"],
            "migrate": ["mongo_migrate_url", "redis_url"],
            "tool-executor": ["mongo_executor_url", "redis_url", "kek", "grant_signing_key"],
            "webhook-dispatcher": ["mongo_url", "redis_url", "kek"],
        }
        names = required[process]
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
        if self.llm_backend == "direct" and process in _MODEL_CALLERS and not self.llm_base_url:
            missing.append("HUB_LLM_BASE_URL")
        if missing:
            raise RuntimeError(f"missing required settings for {process}: {', '.join(missing)}")
        if self.env == "prod":
            for name in (
                "kek",
                "cursor_signing_key",
                "litellm_admin_key",
                "grant_signing_key",
                "llm_api_key",
            ):
                value = getattr(self, name) or ""
                if any(marker in value for marker in _DEV_DEFAULT_MARKERS):
                    raise RuntimeError(f"HUB_{name.upper()} looks like a development default")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
