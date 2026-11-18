"""Optional Langfuse callback handler factory (LLD 07 section 3.5).

Langfuse is attached only when ``HUB_LANGFUSE_HOST`` and keys are set and the ``langfuse``
extra is installed. Export failures never affect a run.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

from agent_hub.observability.logging import get_logger, redact
from agent_hub.observability.metrics import langfuse_export_errors_total

log = get_logger(__name__)


@dataclass
class LangfuseAttachment:
    callbacks: list[Any] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


class LangfuseCallbacks:
    def __init__(self, host: str | None, public_key: str | None, secret_key: str | None, sample_rate: float):
        self._sample_rate = sample_rate
        self._client: Any = None
        if not (host and public_key and secret_key):
            return
        try:
            from langfuse import Langfuse

            self._client = Langfuse(
                host=host, public_key=public_key, secret_key=secret_key, mask=lambda data, **_: redact(data)
            )
        except Exception:
            langfuse_export_errors_total.inc()
            log.warning("langfuse_init_failed", exc_info=True)

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def for_run(
        self, *, trace_content: str, session_id: str, user_id_hash: str, tags: list[str]
    ) -> LangfuseAttachment:
        if not self.enabled or trace_content == "none" or random.random() > self._sample_rate:  # noqa: S311
            return LangfuseAttachment()
        try:
            from langfuse.langchain import CallbackHandler

            handler = CallbackHandler()
        except Exception:
            langfuse_export_errors_total.inc()
            log.warning("langfuse_handler_failed", exc_info=True)
            return LangfuseAttachment()
        return LangfuseAttachment(
            callbacks=[handler],
            metadata={
                "langfuse_session_id": session_id,
                "langfuse_user_id": user_id_hash,
                "langfuse_tags": tags,
            },
        )
