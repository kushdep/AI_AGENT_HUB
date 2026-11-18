from __future__ import annotations

from agent_hub.common.errors import HubError


class MaxStepsExceeded(HubError):
    code = "MAX_STEPS_EXCEEDED"
    status = 422
