"""Run lifecycle state machine (LLD 03 section 3.1)."""

from __future__ import annotations

from agent_hub.common.errors import InvalidStateTransition
from agent_hub.common.run_types import RunStatus

S = RunStatus

TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    S.QUEUED: frozenset({S.RUNNING, S.CANCELLED}),
    S.RUNNING: frozenset(
        {S.SUCCEEDED, S.FAILED, S.CANCELLED, S.WAITING_APPROVAL, S.WAITING_CHILDREN, S.QUEUED}
    ),
    S.WAITING_APPROVAL: frozenset({S.QUEUED, S.CANCELLED}),
    S.WAITING_CHILDREN: frozenset({S.QUEUED, S.CANCELLED}),
    S.SUCCEEDED: frozenset(),
    S.FAILED: frozenset(),
    S.CANCELLED: frozenset(),
}


def can_transition(from_: RunStatus | str, to: RunStatus | str) -> bool:
    return RunStatus(to) in TRANSITIONS[RunStatus(from_)]


def allowed_from(to: RunStatus | str) -> frozenset[RunStatus]:
    """States from which ``to`` is reachable; used in the conditional ``UPDATE ... WHERE status = ANY``."""
    target = RunStatus(to)
    return frozenset(src for src, targets in TRANSITIONS.items() if target in targets)


def check_transition(from_: RunStatus | str, to: RunStatus | str) -> None:
    if not can_transition(from_, to):
        raise InvalidStateTransition(f"Run cannot move from {from_} to {to}.")
