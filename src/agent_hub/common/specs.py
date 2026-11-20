"""Agent Spec and Tenant Settings models (LLD 91). JSON Schemas are generated from these."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_hub.common.errors import AgentSpecInvalid
from agent_hub.common.jsonutil import canonical_json, sha256_hex


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentMetadata(_Strict):
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{1,62}$")
    title: str = Field(max_length=120)
    description: str = Field(default="", max_length=2000)
    tags: list[str] = Field(default_factory=list, max_length=16)


class ModelSpec(_Strict):
    alias: str
    extra_aliases: list[str] = Field(default_factory=list)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_output_tokens: int | None = Field(default=None, ge=1, le=32000)


class PromptSpec(_Strict):
    system: str = Field(max_length=20000)
    variables: list[Literal["tenant_name", "user_id", "now", "client_app"]] = Field(default_factory=list)


class LimitsSpec(_Strict):
    max_steps: int = Field(default=16, ge=1, le=200)
    max_tool_calls: int = Field(default=8, ge=0, le=100)
    max_tool_calls_per_step: int = Field(default=5, ge=1, le=20)
    max_parallel_tools: int = Field(default=4, ge=1, le=10)
    max_tool_errors: int = Field(default=3, ge=1, le=20)
    context_tokens: int = Field(default=24000, ge=1000)
    tool_result_tokens: int = Field(default=2000, ge=100)
    timeout_s: int = Field(default=300, ge=5, le=3600)


class RuntimeSpec(_Strict):
    durability: Literal["sync", "async"] = "sync"


class GuardrailsSpec(_Strict):
    input: list[dict[str, Any]] = Field(default_factory=list)
    tool_output: list[dict[str, Any]] = Field(default_factory=list)
    output: list[dict[str, Any]] = Field(default_factory=list)
    on_error: Literal["block", "allow"] = "block"


class MemorySpec(_Strict):
    semantic: bool = True
    episodic: bool = True
    scope: Literal["user", "agent", "tenant"] = "user"
    retention_days: int = Field(default=30, ge=1, le=365)
    max_items: int = Field(default=5, ge=1, le=20)
    context_tokens: int = Field(default=1000, ge=100, le=4000)


class ContextSpec(_Strict):
    compact: bool = True
    summary_tokens: int = Field(default=512, ge=64, le=2048)


class BoundsSpec(_Strict):
    max_depth: int = Field(default=3, ge=0, le=3)
    max_fanout: int = Field(default=4, ge=1, le=32)
    max_tokens: int = Field(default=64000, ge=256, le=1000000)
    max_cost_usd: float = Field(default=1, gt=0, le=1000, allow_inf_nan=False)


class TaskSpec(_Strict):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    agent_id: str
    instruction: str = Field(min_length=1, max_length=10000)
    depends_on: list[str] = Field(default_factory=list, max_length=32)
    when: Literal["always", "all_succeeded", "any_failed"] = "all_succeeded"


class WorkflowSpec(_Strict):
    steps: list[TaskSpec] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def validate_dag(self) -> WorkflowSpec:
        validate_task_dag(self.steps)
        return self


class DagNode(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def depends_on(self) -> list[str]: ...


def validate_task_dag(steps: Sequence[DagNode]) -> None:
    ids = {s.id for s in steps}
    if len(ids) != len(steps):
        raise ValueError("step IDs must be unique")
    done: set[str] = set()
    for _ in steps:
        ready = {s.id for s in steps if set(s.depends_on) <= done}
        done |= ready
    if done != ids or any(set(s.depends_on) - ids for s in steps):
        raise ValueError("dependencies must form an acyclic graph of existing steps")


class OrchestratorSpec(_Strict):
    capabilities: list[str] = Field(min_length=1, max_length=32)
    max_specialists: int = Field(default=4, ge=1, le=32)


class PlannerSpec(_Strict):
    agent_ids: list[str] = Field(min_length=1, max_length=32)
    max_steps: int = Field(default=8, ge=1, le=32)
    max_replans: int = Field(default=2, ge=0, le=5)


class EvaluatorSpec(_Strict):
    after_step: bool = False
    max_iterations: int = Field(default=2, ge=1, le=5)
    max_tokens: int = Field(default=4096, ge=128, le=32000)


class RouteSpec(_Strict):
    domain: str = Field(min_length=1, max_length=64)
    agent_id: str
    mode: Literal["react", "plan_execute"] = "react"
    client_app: str | None = None
    contains: list[str] = Field(default_factory=list, max_length=32)


class RouterSpec(_Strict):
    routes: list[RouteSpec] = Field(min_length=1, max_length=32)
    fallback_agent_id: str
    min_confidence: float = Field(default=0.7, ge=0, le=1)


class KnowledgeSpec(_Strict):
    collections: list[str] | None = Field(default=None, max_length=32)
    require_citations: bool = True


R2_FIELDS = frozenset(
    {
        "capabilities",
        "bounds",
        "orchestrator",
        "planner",
        "evaluators",
        "workflow",
        "router",
        "knowledge",
        "context",
        "memory",
    }
)


class AgentBody(_Strict):
    graph: Literal["chat", "react", "router", "orchestrator", "plan_execute", "workflow"]
    model: ModelSpec
    prompt: PromptSpec
    tools: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*(\.[a-z0-9_*]+)+(@[0-9]+)?$")]] = Field(
        default_factory=list, max_length=64
    )
    autonomy: Literal["read_only", "supervised", "autonomous_writes"] = "supervised"
    limits: LimitsSpec = Field(default_factory=LimitsSpec)
    guardrails: GuardrailsSpec | None = None
    output_schema: dict[str, Any] | None = None
    stream_mode: Literal["tokens", "buffered"] = "tokens"
    emit_steps: bool = False
    runtime: RuntimeSpec = Field(default_factory=RuntimeSpec)
    capabilities: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")]] | None = Field(
        default=None, max_length=32
    )
    bounds: BoundsSpec | None = None
    orchestrator: OrchestratorSpec | None = None
    planner: PlannerSpec | None = None
    evaluators: EvaluatorSpec | None = None
    workflow: WorkflowSpec | None = None
    router: RouterSpec | None = None
    knowledge: KnowledgeSpec | None = None
    context: ContextSpec | None = None
    memory: MemorySpec | None = None


class AgentSpec(_Strict):
    apiVersion: Literal["hub/v1"]
    kind: Literal["Agent"]
    metadata: AgentMetadata
    spec: AgentBody

    def document(self) -> dict[str, Any]:
        data = self.model_dump(mode="json")
        for key in R2_FIELDS:
            if data["spec"].get(key) is None:
                data["spec"].pop(key, None)
        return data

    def spec_hash(self) -> str:
        return sha256_hex(canonical_json(self.document()))

    @classmethod
    def parse(cls, data: dict[str, Any]) -> AgentSpec:
        from pydantic import ValidationError as PydanticValidationError

        try:
            parsed = cls.model_validate(data)
        except PydanticValidationError as exc:
            raise AgentSpecInvalid(
                "Agent spec is invalid.", details={"errors": pydantic_errors(exc)}
            ) from exc
        if parsed.spec.graph == "chat" and parsed.spec.tools:
            raise AgentSpecInvalid(
                "Agent spec is invalid.",
                details={"errors": [{"path": "/spec/tools", "message": "chat agents cannot have tools"}]},
            )
        graph = parsed.spec.graph
        section = {
            "router": "router",
            "workflow": "workflow",
            "orchestrator": "orchestrator",
            "plan_execute": "planner",
        }.get(graph)
        if section and getattr(parsed.spec, section) is None:
            raise AgentSpecInvalid(
                "Graph configuration is required.",
                details={"errors": [{"path": f"/spec/{section}", "message": f"required for {graph}"}]},
            )
        if section and (parsed.spec.tools or parsed.spec.autonomy == "autonomous_writes"):
            raise AgentSpecInvalid(
                "Control graphs must be tool-less and read-only or supervised.",
                details={"errors": [{"path": "/spec/tools", "message": "not allowed"}]},
            )
        return parsed


class LlmBudget(_Strict):
    max_budget_usd: float | None = None
    budget_duration: str = "30d"


WebCredentialRef = Annotated[str, Field(pattern=r"^web_[a-z0-9_]{1,58}$")]
SearchProviderId = Literal[
    "brave", "minimax", "kimi", "firecrawl", "exa", "tavily", "parallel", "deepseek", "duckduckgo", "searxng"
]


class SearchProviderSettings(_Strict):
    credential_ref: WebCredentialRef | None = None
    base_url: str | None = None
    mode: Literal["web", "llm_context"] | None = None
    region: Literal["global", "cn"] | None = None

    @field_validator("base_url")
    @classmethod
    def _url(cls, value: str | None) -> str | None:
        return _http_url(value)


class WebSearchSettings(_Strict):
    enabled: bool = False
    provider: SearchProviderId | None = None
    max_results: int = Field(default=5, ge=1, le=10)
    provider_timeout_ms: int = Field(default=30000, ge=1000, le=60000)
    cache_ttl_minutes: int = Field(default=15, ge=0, le=1440)
    providers: dict[SearchProviderId, SearchProviderSettings] = Field(default_factory=dict)


class WebFetchSettings(_Strict):
    enabled: bool = False
    max_chars: int = Field(default=20000, ge=100)
    max_chars_cap: int = Field(default=40000, ge=100, le=40000)
    max_response_bytes: int = Field(default=750_000, ge=32_000, le=10_000_000)
    max_redirects: int = Field(default=3, ge=0, le=10)
    timeout_ms: int = Field(default=30000, ge=1000, le=60000)
    cache_ttl_minutes: int = Field(default=15, ge=0, le=1440)
    readability: bool = True
    fallback: Literal["none", "firecrawl"] = "none"
    user_agent: str | None = Field(default=None, max_length=256)


class WebProviderSettings(_Strict):
    credential_ref: WebCredentialRef | None = None
    base_url: str | None = None
    cache_ttl_minutes: int = Field(default=15, ge=0, le=1440)

    @field_validator("base_url")
    @classmethod
    def _url(cls, value: str | None) -> str | None:
        return _http_url(value)


class WebXSearchSettings(_Strict):
    enabled: bool = False
    credential_ref: WebCredentialRef | None = None
    base_url: str | None = None
    model: str = Field(default="grok-4", max_length=64)
    cache_ttl_minutes: int = Field(default=15, ge=0, le=1440)

    @field_validator("base_url")
    @classmethod
    def _url(cls, value: str | None) -> str | None:
        return _http_url(value)


class WebSettings(_Strict):
    search: WebSearchSettings = Field(default_factory=WebSearchSettings)
    fetch: WebFetchSettings = Field(default_factory=WebFetchSettings)
    firecrawl: WebProviderSettings = Field(default_factory=WebProviderSettings)
    tavily: WebProviderSettings = Field(default_factory=WebProviderSettings)
    x_search: WebXSearchSettings = Field(default_factory=WebXSearchSettings)


class GeoSettings(_Strict):
    # An unset provider selects Google only when this tenant has the configured credential.
    provider: Literal["google", "osm"] | None = None
    fallback: Literal["osm", "none"] = "osm"
    credential_ref: str = Field(default="geo_google", pattern=r"^geo_[a-z0-9_]{1,58}$")
    region: str = Field(default="in", pattern=r"^[a-zA-Z]{2}$")


def _http_url(value: str | None) -> str | None:
    if value is None:
        return None
    if not value.startswith(("http://", "https://")) or "@" in value.split("/", 3)[2]:
        raise ValueError("must be an http(s) URL without credentials")
    return value.rstrip("/")


class TenantSettings(_Strict):
    eval_gate_enabled: bool = False
    # Floor for publish gates; router baseline uses 0.85 (D-048). Other agents may set higher.
    eval_min_score: float = Field(default=0.85, ge=0, le=1)
    bounds: BoundsSpec = Field(default_factory=BoundsSpec)
    max_concurrent_runs: int = Field(default=20, ge=1)
    max_queued_runs: int = Field(default=200, ge=0)
    max_runs_per_minute: int = Field(default=120, ge=1)
    max_run_duration_s: int = Field(default=900, ge=10)
    max_job_duration_s: int = Field(default=3600, ge=10)
    default_model_alias: str = "default"
    allowed_model_aliases: list[str] = Field(default_factory=lambda: ["default", "fast"])
    llm_budget: LlmBudget = Field(default_factory=LlmBudget)
    approval_mode: Literal["approver_role", "approver_role_or_self"] = "approver_role"
    approval_mode_direct: Literal["destructive", "write_and_destructive", "none"] = "destructive"
    approval_ttl_s: int = Field(default=86400, ge=60)
    tool_rate_limits: dict[str, int] = Field(default_factory=lambda: {"*": 600})
    max_concurrent_tool_calls: int = Field(default=50, ge=1)
    quota_fail_mode: Literal["closed_for_writes", "closed", "open"] = "closed_for_writes"
    guardrails_baseline: GuardrailsSpec | None = None
    max_webhooks: int = Field(default=20, ge=0)
    trace_content: Literal["none", "redacted", "full"] = "redacted"
    event_retention_days: int = Field(default=30, ge=1, le=90)
    run_retention_days: int = Field(default=180, ge=1)
    audit_retention_days: int = Field(default=365, ge=30)
    web: WebSettings = Field(default_factory=WebSettings)
    geo: GeoSettings = Field(default_factory=GeoSettings)


def pydantic_errors(exc: Any) -> list[dict[str, str]]:
    return [
        {"path": "/" + "/".join(str(p) for p in err["loc"]), "message": err["msg"]} for err in exc.errors()
    ]
