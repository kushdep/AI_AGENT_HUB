"""Identifiers: ``<prefix>_<ULID>`` in lowercase (LLD 00 section 5)."""

from __future__ import annotations

import hashlib
import re
from typing import Final

from ulid import ULID

PREFIXES: Final[dict[str, str]] = {
    "tenant": "ten",
    "session": "ses",
    "run": "run",
    "agent": "agt",
    "agent_version": "agv",
    "llm_key": "key",
    "tool_spec": "tsp",
    "tool_credential": "crd",
    "openapi_import": "oai",
    "tool_call": "tcl",
    "approval": "apr",
    "audit": "aud",
    "webhook_subscription": "whk",
    "webhook_delivery": "whd",
    "mcp_server": "mcp",
    "tool_grant": "grt",
    "request": "req",
    "audit_export": "exp",
    "tool_artifact": "art",
    "kb_collection": "kbc",
    "kb_document": "kbd",
    "kb_chunk": "kch",
    "memory": "mem",
    "prompt_proposal": "ppr",
    "service_principal": "spr",
    "partner": "par",
    "trigger": "trg",
    "schedule": "sch",
    "trigger_receipt": "trc",
    "a2a_task": "a2t",
    "skill": "skl",
    "sql_source": "sql",
    "eval_dataset": "eds",
    "eval_report": "evr",
    "file": "fil",
}

_ID_RE = re.compile(r"^([a-z]{3})_[0-9a-z]{26}$")


def new_id(prefix: str) -> str:
    """Return a new id such as ``run_01jd3x6v8k2q9w4e5r6t7y8u9i``."""
    if prefix not in PREFIXES.values():
        raise ValueError(f"unknown id prefix: {prefix}")
    return f"{prefix}_{str(ULID()).lower()}"


def derived_id(prefix: str, *parts: str) -> str:
    """Deterministic id from ``parts``, for steps that re-run after an interrupt (LLD 18 section 3.3)."""
    if prefix not in PREFIXES.values():
        raise ValueError(f"unknown id prefix: {prefix}")
    digest = hashlib.sha256("\x1f".join(parts).encode()).digest()[:16]
    return f"{prefix}_{str(ULID.from_bytes(digest)).lower()}"


def is_valid_id(value: str, prefix: str | None = None) -> bool:
    match = _ID_RE.match(value)
    if match is None:
        return False
    return prefix is None or match.group(1) == prefix
