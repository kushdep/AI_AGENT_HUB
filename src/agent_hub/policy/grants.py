"""Grant matching and argument constraints (LLD 11 section 3.2)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from agent_hub.common.tool_specs import tool_pattern_matches
from agent_hub.policy.models import ArgConstraint, Caller, PolicySubject
from agent_hub.store.records import GrantRecord

_MISSING = object()


def _pointer(args: Any, pointer: str) -> Any:
    node = args
    for raw in pointer[1:].split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return _MISSING
    return node


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def constraint_holds(constraint: ArgConstraint, args: Mapping[str, Any]) -> bool:
    """A missing path never satisfies a constraint (fail closed)."""
    actual = _pointer(args, constraint.path)
    if actual is _MISSING:
        return False
    op, expected = constraint.op, constraint.value
    if op == "eq":
        return bool(actual == expected)
    if op == "neq":
        return bool(actual != expected)
    if op in ("in", "not_in"):
        if not isinstance(expected, list):
            return False
        return (actual in expected) == (op == "in")
    if op in ("lte", "gte"):
        a, b = _number(actual), _number(expected)
        if a is None or b is None:
            return False
        return a <= b if op == "lte" else a >= b
    if op == "regex":
        return (
            isinstance(actual, str)
            and isinstance(expected, str)
            and re.fullmatch(expected, actual) is not None
        )
    if op == "max_len":
        return isinstance(actual, str | list | dict) and isinstance(expected, int) and len(actual) <= expected
    return False


def constraints_of(grant: GrantRecord) -> list[ArgConstraint]:
    return [ArgConstraint.model_validate(c) for c in grant.constraints]


def subject_matches(grant: GrantRecord, subject: PolicySubject, caller: Caller) -> bool:
    if grant.subject_type == "role":
        return grant.subject in subject.roles
    if grant.subject_type == "user":
        return grant.subject == subject.user_id
    if grant.subject_type == "client_app":
        return subject.client_app is not None and grant.subject == subject.client_app
    if grant.subject_type == "agent":
        return caller.agent_id is not None and grant.subject == caller.agent_id
    return False


def applicable(
    grants: Iterable[GrantRecord], subject: PolicySubject, caller: Caller, tool_name: str
) -> list[GrantRecord]:
    return [
        g
        for g in grants
        if caller.kind in g.callers
        and tool_pattern_matches(g.tool_pattern, tool_name)
        and subject_matches(g, subject, caller)
    ]


@dataclass(frozen=True)
class GrantOutcome:
    denied_by: GrantRecord | None
    allowed: list[GrantRecord]
    pattern_only: bool

    @property
    def matched(self) -> GrantRecord | None:
        return self.allowed[0] if self.allowed else None


def evaluate(grants: list[GrantRecord], args: Mapping[str, Any]) -> GrantOutcome:
    """Any deny whose constraints hold wins; otherwise the allows whose constraints all hold."""
    for grant in grants:
        if grant.effect == "deny" and all(constraint_holds(c, args) for c in constraints_of(grant)):
            return GrantOutcome(denied_by=grant, allowed=[], pattern_only=False)
    allows = [g for g in grants if g.effect == "allow"]
    holding = [g for g in allows if all(constraint_holds(c, args) for c in constraints_of(g))]
    return GrantOutcome(denied_by=None, allowed=holding, pattern_only=bool(allows) and not holding)
