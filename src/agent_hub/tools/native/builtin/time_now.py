"""``hub.time_now``: current time in a time zone."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.tool_specs import SideEffect
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.native.decorator import hub_tool


class TimeNowArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timezone: str = Field(default="UTC", max_length=64, description="IANA time zone, e.g. Asia/Kolkata")


class TimeNowOut(BaseModel):
    iso: str
    timezone: str
    unix: int


@hub_tool(
    "hub.time_now",
    title="Current time",
    description="Returns the current date and time in the given IANA time zone.",
    side_effect=SideEffect.READ,
    timeout_ms=2000,
    idempotent=True,
    tags=["hub"],
)
async def time_now(args: TimeNowArgs, ctx: ToolExecContext) -> TimeNowOut:
    try:
        zone = ZoneInfo(args.timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ToolFailure("TOOL_ARGS_INVALID", f"Unknown time zone {args.timezone!r}.") from exc
    now = datetime.now(UTC)
    return TimeNowOut(iso=now.astimezone(zone).isoformat(), timezone=args.timezone, unix=int(now.timestamp()))
