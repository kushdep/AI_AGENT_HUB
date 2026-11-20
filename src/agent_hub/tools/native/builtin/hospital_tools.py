"""``hospital.filter_shortlist``: deterministic radius filtering and deduplication."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent_hub.common.tool_specs import SideEffect
from agent_hub.hospital.models import BranchCandidate, FilterResult, Landmark
from agent_hub.hospital.validate import filter_shortlist
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.native.decorator import hub_tool

MAX_SET = 200


class FilterArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    landmark_label: str | None = Field(
        default=None, min_length=1, max_length=500, description="Defaults to the coordinates"
    )
    landmark_lat: float = Field(ge=-90, le=90)
    landmark_lon: float = Field(ge=-180, le=180)
    radius_km: float = Field(default=10.0, gt=0, le=100)
    max_results: int = Field(default=20, ge=1, le=50)
    candidates: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    candidate_sets: list[list[dict[str, Any]] | None] = Field(
        default_factory=list,
        max_length=5,
        description="More candidate lists (e.g. per source), joined with candidates before de-duplication; "
        "null entries are ignored",
    )

    @field_validator("candidate_sets")
    @classmethod
    def _set_sizes(cls, sets: list[list[dict[str, Any]] | None]) -> list[list[dict[str, Any]] | None]:
        if any(s is not None and len(s) > MAX_SET for s in sets):
            raise ValueError(f"each candidate set holds at most {MAX_SET} candidates")
        return sets


@hub_tool(
    "hospital.filter_shortlist",
    title="Filter hospital shortlist",
    description=(
        "Deduplicate hospital branch candidates, apply a straight-line radius filter, "
        "and return nearby hospitals ordered by distance."
    ),
    side_effect=SideEffect.READ,
    scopes=["geo:read"],
    timeout_ms=5000,
    idempotent=True,
    tags=["hospital", "geo"],
)
async def filter_hospital_shortlist(args: FilterArgs, ctx: ToolExecContext) -> FilterResult:
    label = args.landmark_label or f"{args.landmark_lat},{args.landmark_lon}"
    landmark = Landmark(label=label, lat=args.landmark_lat, lon=args.landmark_lon)
    rows = [*args.candidates, *(row for s in args.candidate_sets if s for row in s)]
    try:
        # Structured LLM output sends every key, null when unknown.
        parsed = [
            BranchCandidate.model_validate({k: v for k, v in row.items() if v is not None}) for row in rows
        ]
    except Exception as exc:
        raise ToolFailure("TOOL_ARGS_INVALID", f"Invalid candidate payload: {exc}") from exc
    try:
        result = filter_shortlist(
            parsed,
            landmark=landmark,
            radius_km=args.radius_km,
            max_results=args.max_results,
        )
    except ValueError as exc:
        raise ToolFailure("TOOL_ARGS_INVALID", str(exc)) from exc
    ctx.report(
        eligible=len(result.eligible),
        review=len(result.review),
        excluded=len(result.excluded),
        radius_km=args.radius_km,
    )
    return result
