"""Every literal prefix passed to ``new_id`` / ``derived_id`` in the source must be registered."""

from __future__ import annotations

import pathlib
import re

import pytest

import agent_hub
from agent_hub.common.ids import PREFIXES, new_id

SRC = pathlib.Path(agent_hub.__file__).parent
CALL = re.compile(r"""\b(?:new|derived)_id\(\s*["']([a-z0-9]+)["']""")


def _used_prefixes() -> set[str]:
    return {m.group(1) for path in SRC.rglob("*.py") for m in CALL.finditer(path.read_text(encoding="utf-8"))}


def test_source_uses_only_registered_prefixes() -> None:
    used = _used_prefixes()
    assert used, "no id calls found; the pattern is stale"
    assert used - set(PREFIXES.values()) == set()


def test_prefixes_are_unique() -> None:
    assert len(set(PREFIXES.values())) == len(PREFIXES)


@pytest.mark.parametrize("prefix", sorted(PREFIXES.values()))
def test_new_id_accepts_registered(prefix: str) -> None:
    assert new_id(prefix).startswith(f"{prefix}_")
