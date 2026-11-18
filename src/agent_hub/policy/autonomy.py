"""Agent autonomy levels (LLD 11 section 3.1)."""

from __future__ import annotations

from typing import Literal

from agent_hub.common.tool_specs import SideEffect
from agent_hub.policy.models import AutonomyLevel

Rule = Literal["allow", "deny", "approval"]

AUTONOMY: dict[AutonomyLevel, dict[SideEffect, Rule]] = {
    "read_only": {SideEffect.READ: "allow", SideEffect.WRITE: "deny", SideEffect.DESTRUCTIVE: "deny"},
    "supervised": {
        SideEffect.READ: "allow",
        SideEffect.WRITE: "approval",
        SideEffect.DESTRUCTIVE: "approval",
    },
    "autonomous_writes": {
        SideEffect.READ: "allow",
        SideEffect.WRITE: "allow",
        SideEffect.DESTRUCTIVE: "approval",
    },
}


def autonomy_rule(level: AutonomyLevel | None, effect: SideEffect) -> Rule:
    return AUTONOMY[level or "supervised"][effect]


def direct_needs_approval(mode: str, effect: SideEffect) -> bool:
    if mode == "write_and_destructive":
        return effect in (SideEffect.WRITE, SideEffect.DESTRUCTIVE)
    if mode == "destructive":
        return effect == SideEffect.DESTRUCTIVE
    return False
