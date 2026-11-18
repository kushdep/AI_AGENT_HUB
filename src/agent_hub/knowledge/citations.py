"""Validate citation identities against receipts from the retrieval tool."""

from __future__ import annotations

import re

from agent_hub.common.errors import HubError

CITATION = re.compile(r"\[(?:kb|sql|api):[a-z0-9_.]+:[a-z0-9_]+\]")


def validate_citations(text: str, known: list[str]) -> None:
    cited = set(CITATION.findall(text))
    if cited - set(known):
        raise HubError("Answer cites a source that was not retrieved.", code="INVALID_CITATION")
    if known and not cited:
        raise HubError("Knowledge answer must cite its retrieved evidence.", code="CITATION_REQUIRED")
