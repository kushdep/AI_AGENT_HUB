"""Runtime wiring for catalogs, memory, triggers and protocols."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agent_hub.catalog.service import CatalogService
from agent_hub.common.crypto import KeyRing
from agent_hub.evaluation.service import EvalService
from agent_hub.knowledge.sql import SqlRetriever
from agent_hub.plugins import memory_service
from agent_hub.prompts.service import PromptService
from agent_hub.protocols.auth import PartnerAuth
from agent_hub.sandbox.runtime import SandboxService
from agent_hub.store.agent_registry import AgentRegistryStore
from agent_hub.store.extensions import ExtensionStore
from agent_hub.store.repositories import AgentStore, SettingsStore
from agent_hub.tenancy.settings import TenantSettingsService
from agent_hub.triggers.service import TriggerService


@dataclass
class ExtensionServices:
    store: ExtensionStore
    catalog: CatalogService
    sql: SqlRetriever
    memory: Any
    prompts: PromptService
    triggers: TriggerService
    partners: PartnerAuth
    gates: Any = None
    sandbox: Any = None


def build_extensions(
    settings: Any, db: Any, redis: Any, manager: Any, credentials: Any, audit: Any
) -> ExtensionServices:
    store = ExtensionStore(db)
    triggers = TriggerService(store, manager, redis)
    gates = EvalService(store, TenantSettingsService(SettingsStore(db), redis))
    prompts = PromptService(store, AgentStore(db), AgentRegistryStore(db), audit, gates)
    return ExtensionServices(
        store,
        CatalogService(store, manager),
        SqlRetriever(store, credentials),
        memory_service(settings, store),
        prompts,
        triggers,
        PartnerAuth(store, triggers, redis, KeyRing.parse(settings.kek)),
        gates=gates,
        sandbox=SandboxService(settings, store),
    )
