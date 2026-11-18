"""Audit actor for a human principal acting through the api."""

from __future__ import annotations

from agent_hub.audit.models import AuditActor
from agent_hub.identity.principal import Principal


def actor_for(principal: Principal) -> AuditActor:
    return AuditActor(
        type="user", id=principal.user_id, roles=sorted(principal.roles), client_app=principal.client_app
    )
