"""Incremental redaction of token deltas (LLD 15 section 5.2).

Deltas are buffered to sentence boundaries, so a match split across deltas is redacted before any
part of it is emitted. The final message is still re-checked in full by the output guard.
"""

from __future__ import annotations

import re

from agent_hub.guardrails.models import GuardContext, GuardStage
from agent_hub.guardrails.pipeline import GuardPipeline

_BOUNDARY = re.compile(r"[.!?]\s+|\n")
MAX_HOLD_CHARS = 2000
# Long runs without a sentence end are cut at whitespace, keeping a tail that may hold a partial match.
TAIL_CHARS = 128


class StreamRedactor:
    def __init__(self, pipeline: GuardPipeline, ctx: GuardContext) -> None:
        self._pipeline = pipeline
        self._ctx = GuardContext(**{**ctx.__dict__, "stage": GuardStage.output})
        self._buffer = ""
        self._redacting = any(c.name in ("pii", "secrets") for c in pipeline.configured(GuardStage.output))

    async def feed(self, delta: str) -> str:
        if not self._redacting:
            return delta
        self._buffer += delta
        cut = self._cut_point()
        if cut <= 0:
            return ""
        ready, self._buffer = self._buffer[:cut], self._buffer[cut:]
        return await self._redact(ready)

    async def flush(self) -> str:
        ready, self._buffer = self._buffer, ""
        return await self._redact(ready) if ready and self._redacting else ready

    def _cut_point(self) -> int:
        last = 0
        for match in _BOUNDARY.finditer(self._buffer):
            last = match.end()
        if last:
            return last
        if len(self._buffer) > MAX_HOLD_CHARS:
            space = self._buffer.rfind(" ", 0, len(self._buffer) - TAIL_CHARS)
            return space + 1 if space > 0 else len(self._buffer) - TAIL_CHARS
        return 0

    async def _redact(self, text: str) -> str:
        result = await self._pipeline.run(GuardStage.output, text, self._ctx)
        # A block in the delta stream is left to the final output check; deltas just stop carrying text.
        return "" if result.blocked else (result.text if result.text is not None else text)
