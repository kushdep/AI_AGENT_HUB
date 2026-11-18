"""AMS role to Hub role and scope mapping (LLD 01 section 4.3)."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml

from agent_hub.identity.principal import HubRole


class RoleMapping:
    def __init__(self, ams_roles: dict[str, list[str]], role_scopes: dict[str, list[str]]) -> None:
        self._ams = {name: frozenset(HubRole(r) for r in roles) for name, roles in ams_roles.items()}
        self._scopes = {HubRole(role): frozenset(scopes) for role, scopes in role_scopes.items()}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RoleMapping:
        return cls(data.get("ams_roles") or {}, data.get("role_scopes") or {})

    @classmethod
    def load(cls, path: Path) -> RoleMapping:
        return cls.from_dict(yaml.safe_load(path.read_text()) or {})

    def map(self, ams_roles: Iterable[str]) -> tuple[frozenset[HubRole], frozenset[str]]:
        """Unknown AMS roles are ignored."""
        roles: set[HubRole] = set()
        for ams_role in ams_roles:
            roles |= self._ams.get(ams_role, frozenset())
        scopes: set[str] = set()
        for role in roles:
            scopes |= self._scopes.get(role, frozenset())
        return frozenset(roles), frozenset(scopes)
