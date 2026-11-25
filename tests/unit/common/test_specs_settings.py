from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_hub.common.errors import AgentSpecInvalid
from agent_hub.common.settings import Settings
from agent_hub.common.specs import AgentSpec, TenantSettings

ROOT = Path(__file__).resolve().parents[3]


def spec_dict(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "apiVersion": "hub/v1",
        "kind": "Agent",
        "metadata": {"name": "general-assistant", "title": "General"},
        "spec": {"graph": "chat", "model": {"alias": "default"}, "prompt": {"system": "Be brief."}},
    }
    data["spec"].update(overrides)
    return data


class TestAgentSpec:
    def test_shipped_agent_parses(self) -> None:
        raw = yaml.safe_load((ROOT / "config/agents/general-assistant.yaml").read_text())
        spec = AgentSpec.parse(raw)
        assert spec.spec.graph == "chat"
        assert spec.spec.limits.max_steps == 8

    def test_defaults(self) -> None:
        spec = AgentSpec.parse(spec_dict())
        assert spec.spec.runtime.durability == "sync"
        assert spec.spec.limits.timeout_s == 300

    def test_hash_is_stable_and_content_sensitive(self) -> None:
        assert AgentSpec.parse(spec_dict()).spec_hash() == AgentSpec.parse(spec_dict()).spec_hash()
        assert (
            AgentSpec.parse(spec_dict()).spec_hash()
            != AgentSpec.parse(spec_dict(emit_steps=True)).spec_hash()
        )

    def test_unknown_field_rejected_with_path(self) -> None:
        with pytest.raises(AgentSpecInvalid) as info:
            AgentSpec.parse(spec_dict(surprise=True))
        paths = [e["path"] for e in info.value.details["errors"]]
        assert any("surprise" in p for p in paths)

    def test_chat_agents_cannot_have_tools(self) -> None:
        with pytest.raises(AgentSpecInvalid) as info:
            AgentSpec.parse(spec_dict(tools=["crm.search"]))
        assert info.value.details["errors"][0]["path"] == "/spec/tools"


class TestTenantSettings:
    def test_defaults(self) -> None:
        settings = TenantSettings()
        assert settings.max_concurrent_runs == 20
        assert settings.max_run_duration_s == 900
        assert settings.allowed_model_aliases == ["default", "fast"]
        assert settings.trace_content == "redacted"

    def test_geo_provider_settings(self) -> None:
        from pydantic import ValidationError

        assert TenantSettings().geo.provider is None
        geo = TenantSettings.model_validate(
            {
                "geo": {
                    "provider": "google",
                    "fallback": "none",
                    "credential_ref": "geo_maps",
                    "region": "gb",
                }
            }
        ).geo
        assert geo.provider == "google" and geo.fallback == "none"
        assert geo.credential_ref == "geo_maps" and geo.region == "gb"
        for invalid in (
            {"provider": "bing"},
            {"fallback": "google"},
            {"credential_ref": "web_google"},
            {"region": "india"},
        ):
            with pytest.raises(ValidationError):
                TenantSettings.model_validate({"geo": invalid})


class TestSettings:
    def test_file_variant_read_when_plain_unset(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        secret = tmp_path / "kek"
        secret.write_text("k1:abc\n")
        monkeypatch.delenv("HUB_KEK", raising=False)
        monkeypatch.setenv("HUB_KEK_FILE", str(secret))
        assert Settings().kek == "k1:abc"

    def test_plain_variable_wins_over_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        secret = tmp_path / "kek"
        secret.write_text("from-file")
        monkeypatch.setenv("HUB_KEK", "from-env")
        monkeypatch.setenv("HUB_KEK_FILE", str(secret))
        assert Settings().kek == "from-env"

    def test_require_lists_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("HUB_MONGO_URL", "HUB_REDIS_URL", "HUB_KEK"):
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(RuntimeError, match="HUB_MONGO_URL"):
            Settings().require("worker")

    def test_prod_rejects_dev_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = Settings(
            env="prod",
            mongo_url="mongodb://x",
            redis_url="redis://z",
            kek="k1:change-me",
            grant_signing_key="g1:secret",
        )
        with pytest.raises(RuntimeError, match="development default"):
            settings.require("worker")

    def test_tool_executor_requirements(self) -> None:
        settings = Settings(redis_url="redis://z", kek="k1:a", grant_signing_key="g1:b")
        with pytest.raises(RuntimeError, match="HUB_MONGO_EXECUTOR_URL"):
            settings.require("tool-executor")
        Settings(
            mongo_executor_url="mongodb://x",
            redis_url="redis://z",
            kek="k1:a",
            grant_signing_key="g1:b",
        ).require("tool-executor")

    def test_direct_backend_raises_llm_timeouts_unless_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("HUB_LLM_BACKEND", "HUB_LLM_READ_TIMEOUT_S", "HUB_LLM_STREAM_IDLE_TIMEOUT_S"):
            monkeypatch.delenv(name, raising=False)
        litellm = Settings()
        assert (litellm.llm_backend, litellm.llm_read_timeout_s, litellm.llm_stream_idle_timeout_s) == (
            "litellm",
            120,
            60,
        )
        direct = Settings(llm_backend="direct")
        assert (direct.llm_read_timeout_s, direct.llm_stream_idle_timeout_s) == (300, 120)
        monkeypatch.setenv("HUB_LLM_READ_TIMEOUT_S", "45")
        explicit = Settings(llm_backend="direct", llm_stream_idle_timeout_s=30)
        assert (explicit.llm_read_timeout_s, explicit.llm_stream_idle_timeout_s) == (45, 30)

    def test_direct_backend_requires_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("HUB_LLM_BACKEND", "HUB_LLM_BASE_URL"):
            monkeypatch.delenv(name, raising=False)
        base = {
            "mongo_url": "mongodb://x",
            "redis_url": "redis://z",
            "kek": "k1:a",
            "grant_signing_key": "g1:b",
        }
        with pytest.raises(RuntimeError, match="HUB_LLM_BASE_URL"):
            Settings(llm_backend="direct", **base).require("worker")
        Settings(llm_backend="direct", llm_base_url="http://ollama:11434/v1", **base).require("worker")
        Settings(**base).require("worker")  # LiteLLM mode does not use it
        # Processes that never build a Model Client do not need it either.
        Settings(llm_backend="direct", mongo_url="mongodb://x", redis_url="redis://z").require("scheduler")

    def test_artifacts_need_doc_service(self) -> None:
        settings = Settings(
            mongo_executor_url="mongodb://x",
            redis_url="redis://z",
            kek="k1:a",
            grant_signing_key="g1:b",
            artifacts_enabled=True,
        )
        with pytest.raises(RuntimeError, match="HUB_DOC_SERVICE_URL"):
            settings.require("tool-executor")

    def test_tenant_web_settings(self) -> None:
        from agent_hub.common.specs import TenantSettings

        web = TenantSettings.model_validate(
            {
                "web": {
                    "search": {
                        "enabled": True,
                        "provider": "brave",
                        "providers": {"brave": {"credential_ref": "web_brave"}},
                    }
                }
            }
        ).web
        assert web.search.provider == "brave" and web.fetch.max_chars == 20000
        with pytest.raises(ValueError):
            TenantSettings.model_validate(
                {"web": {"search": {"providers": {"brave": {"credential_ref": "crm"}}}}}
            )
        with pytest.raises(ValueError):
            TenantSettings.model_validate({"web": {"search": {"provider": "google"}}})

    def test_token_hashes_parsed(self) -> None:
        settings = Settings(gateway_token_hashes=" AB , cd ,")
        assert settings.token_hashes == ["ab", "cd"]
