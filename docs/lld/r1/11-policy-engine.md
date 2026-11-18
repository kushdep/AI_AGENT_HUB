# LLD 11: Policy Engine

**Release:** R1. **Status:** Draft, revision 2 (tool-suite amendments).
**HLD component:** Policy Engine. **Patterns:** #65 Least-Privilege Tool Access, #74 Bounded Autonomy, #62 Human-in-the-Loop (decision input).

## 1. Purpose and scope

**In scope**
- One decision function for every tool call, whether made by an agent or directly by a client.
- Grants (allow / deny rules), scopes, agent autonomy levels, side-effect rules, argument constraints, per-tool quotas.
- Execution grant tokens that the tool executor verifies (defense in depth).
- Catalog filtering (which tools a principal may discover).

**Out of scope**
- Route-level authorization (role checks in [LLD 01](../r0/01-identity-and-tenancy.md)).
- Content safety (guardrails, [LLD 15](15-guardrails.md)).
- An external policy language. The engine is custom in R1 with a rule structure that maps cleanly to OPA / Rego later.

## 2. Responsibilities and module

```
policy/
  engine.py        # PolicyEngine.check / filter_catalog
  grants.py        # grant matching, constraint evaluation
  autonomy.py      # autonomy level rules
  quotas.py        # Redis counters per tenant / tool
  grant_token.py   # sign / verify execution grants
```

## 3. Interfaces

```python
class Caller(BaseModel):
    kind: Literal["agent", "direct"]
    run_id: str | None = None
    agent_id: str | None = None
    agent_version: int | None = None
    autonomy: AutonomyLevel | None = None       # from the agent spec
    offered: frozenset[str] | None = None       # resolved tool names for the agent version

class Decision(BaseModel):
    effect: Literal["allow", "deny", "require_approval"]
    reason_code: str                  # e.g. "NO_GRANT", "AUTONOMY_SUPERVISED", "DESTRUCTIVE_TOOL"
    message: str
    matched_grant_id: str | None
    grant_token: str | None           # present when effect == "allow"
    approval_policy: ApprovalPolicy | None   # present when effect == "require_approval"

class PolicyEngine(Protocol):
    async def check(self, p: PrincipalLike, caller: Caller, tool: ToolSpec, args: dict,
                    *, tool_call_id: str, confirmed: bool = False) -> Decision: ...
    async def filter_catalog(self, p: PrincipalLike, tools: list[ToolSpec]) -> list[ToolSpec]: ...
    def issue_grant(self, tenant_id: str, tool_call_id: str, tool: ToolSpec, args_hash: str,
                    exec_context_hash: str, effect: SideEffect) -> str: ...
```

**Effect class per call.** Every rule below that mentions `side_effect` uses the call's effect class: `classify(tool, args)` returns the tool's `effect_classifier(args)` when the tool has one, otherwise `tool.side_effect`. A classifier can only return classes up to the declared `side_effect`. All R1 web tools are `read`; the hook exists for multi-action tools such as the deferred `web.browser` ([LLD 12 section 3.5](12-tool-executor.md#35-trusted-descriptor-capabilities)).

`PrincipalLike` is the live `Principal` for API calls, or the run's principal snapshot for agent calls (see [LLD 05](../r0/05-agent-worker-runtime.md)).

### 3.1 Autonomy levels (agent spec)

| Level | read | write | destructive |
|-------|------|-------|-------------|
| `read_only` | allow | deny | deny |
| `supervised` (default) | allow | require approval | require approval |
| `autonomous_writes` | allow | allow | require approval |

Direct calls have no autonomy level; `destructive` tools need `confirm: true` in the request plus whatever the tenant approval policy says.

### 3.2 Grants

```python
class ToolGrant(BaseModel):
    id: str                                   # grt_...
    tenant_id: str
    subject_type: Literal["role", "user", "agent", "client_app"]
    subject: str                              # "hub.tool_invoker", "u-4821", "agt_...", "crm"
    tool_pattern: str                         # "crm.get_account", "crm.*", "*"
    effect: Literal["allow", "deny"]
    callers: list[Literal["agent", "direct"]] = ["agent", "direct"]
    constraints: list[ArgConstraint] = []     # all must hold
    approval: Literal["inherit", "always", "never"] = "inherit"
    expires_at: datetime | None = None

class ArgConstraint(BaseModel):
    path: str                                 # JSON pointer into args, e.g. "/amount"
    op: Literal["eq", "neq", "in", "not_in", "lte", "gte", "regex", "max_len"]
    value: Any
```

Example: sales ops may update opportunities only below 50,000, and never close them as lost without approval.

```json
[
  { "subject_type": "role", "subject": "hub.tool_invoker", "tool_pattern": "crm.update_opportunity",
    "effect": "allow", "constraints": [ { "path": "/amount", "op": "lte", "value": 50000 } ] },
  { "subject_type": "role", "subject": "hub.tool_invoker", "tool_pattern": "crm.update_opportunity",
    "effect": "allow", "approval": "always",
    "constraints": [ { "path": "/stage", "op": "eq", "value": "closed_lost" } ] }
]
```

`approval: "never"` cannot override `destructive` tools or `requires_approval: "always"`.

## 4. Decision algorithm

Evaluated in order; the first terminal result wins.

```mermaid
flowchart TB
  S([check]) --> A{"tool active and visible?"}
  A -->|no| D1[deny TOOL_NOT_AVAILABLE]
  A -->|yes| B{"agent caller: tool in offered set?"}
  B -->|no| D2[deny NOT_OFFERED]
  B -->|yes| C{"principal has tool.scopes?"}
  C -->|no| D3[deny MISSING_SCOPE]
  C -->|yes| E{"matching grants"}
  E -->|"any deny"| D4[deny GRANT_DENY]
  E -->|"no allow"| D5[deny NO_GRANT]
  E -->|"allow, constraints hold"| F{"quota ok?"}
  F -->|no| D6[deny RATE_LIMITED]
  F -->|yes| G{"approval needed?"}
  G -->|yes| R[require_approval]
  G -->|no| OK[allow + grant token]
```

1. **Availability:** tool exists, `status` is `active` (or `deprecated` and frozen in the agent version), visible to the tenant.
2. **Offered (agent only):** `tool.name` is in `caller.offered`.
3. **Scopes:** `tool.scopes` is a subset of the principal's scopes (derived from roles, [LLD 01](../r0/01-identity-and-tenancy.md)).
4. **Grants:** collect non-expired grants whose subject matches the principal (roles, user id, client app) or the agent, whose `tool_pattern` matches, and whose `callers` include the caller kind. Any matching `deny` wins. Among `allow` grants, keep those whose constraints all hold; none left means `NO_GRANT` (or `CONSTRAINT_VIOLATED` if an allow matched only by pattern).
5. **Quota:** `INCR hub:tenant:{tenant_id}:toolrate:{tool}:{epoch_minute}` against the tool's tenant limit (tenant settings `tool_rate_limits`, default 600 per minute per tool).
6. **Approval** is required when any of these hold:
   - `tool.requires_approval == "always"`, or a matching allow grant has `approval: "always"`;
   - agent caller and the autonomy table says so;
   - direct caller, `tool.side_effect == destructive`, and tenant `approval_mode_direct` is `destructive` (default) or `write_and_destructive`;
   - and no applicable grant has `approval: "never"` (ignored for destructive tools).
7. **Direct destructive without confirm:** returns deny with `CONFIRMATION_REQUIRED` before approval evaluation, so clients must make the intent explicit.

Grants are cached per tenant (TTL 30 s, invalidated on change). The check performs no network I/O except the quota `INCR`; target p99 under 2 ms.

### 4.1 Execution grant token

When the decision is `allow` (or later, when an approval is granted), the engine issues a compact token that the executor verifies before running anything:

```
v1.<base64url(payload)>.<base64url(hmac_sha256(HUB_GRANT_SIGNING_KEY, payload))>
payload = {"tid": tenant_id, "tcl": tool_call_id, "tool": name, "ver": version,
           "ah": sha256(canonical_json(args)),
           "xh": sha256(canonical_json(exec_context)),   # server-authored options, LLD 12 section 3.1
           "fx": effect_class,                            # "read" | "write" | "destructive"
           "exp": now + timeout + 60s}
```

The executor rejects tokens with a bad signature, expired `exp`, an args hash or exec context hash that does not match the stored tool call, or an `fx` that differs from its own classification. This prevents a compromised api or worker code path from executing tools without a policy decision, prevents argument or provider swapping after approval, and prevents a multi-action tool from running a more severe action than the one that was approved.

**After an approval edit** ([LLD 14](14-approvals-hitl.md)) the final args are classified again and go through `check` again; the new token carries the new `ah` and `fx`. If the edit raises the effect class, the approval rules for the new class apply before execution.

### 4.2 Web tool scopes

| Scope | Tools | Why separate |
|-------|-------|--------------|
| `web:search` | `web.search`, `web.firecrawl_search`, `web.tavily_search` | Queries go to a configured search provider; results are third-party snippets |
| `web:fetch` | `web.fetch`, `web.firecrawl_scrape`, `web.tavily_extract` | Reads arbitrary public URLs chosen by the model or client |

A tenant can allow searching without allowing fetching. Both scopes still need matching grants; with no grants the tools are offered but not callable (`NO_GRANT`). The scope-to-role mapping is in [shared/91](../shared/91-config-and-specs.md#62-configrole_mappingyaml).

## 5. Sequence diagrams

### 5.1 Agent tool call

```mermaid
sequenceDiagram
  participant G as policy_gate node
  participant PE as PolicyEngine
  participant R as Redis
  G->>PE: check(principal snapshot, agent caller, tool, args)
  PE->>PE: availability, offered, scopes, grants
  PE->>R: INCR tool quota
  alt allow
    PE-->>G: allow + grant token
  else approval
    PE-->>G: require_approval (reason)
  else deny
    PE-->>G: deny (reason) -> ToolMessage "not permitted"
  end
```

### 5.2 Failure paths

- Redis unavailable during the quota step: fail closed for `write` / `destructive` tools (`DEPENDENCY_UNAVAILABLE`), fail open for `read` tools with a `warning` event. Configurable per tenant (`quota_fail_mode`).
- Grant cache load failure: fail closed (deny `POLICY_UNAVAILABLE`).

## 6. LangGraph

Called by the `policy_gate` node of the ReAct template ([LLD 18](18-react-agent-template.md)). Denials are returned to the model as tool results so it can explain or choose another path, not as run failures.

## 7. Configuration

| Setting | Where | Default |
|---------|-------|---------|
| `HUB_GRANT_SIGNING_KEY` | env | required (32+ bytes, rotation via `kid:key,kid:key`) |
| `approval_mode_direct` | tenant settings | `destructive` |
| `tool_rate_limits` | tenant settings | `{ "*": 600 }` per minute |
| `quota_fail_mode` | tenant settings | `closed_for_writes` |

Grant management endpoints (role `hub.admin`): `GET/POST /v1/tool-grants`, `DELETE /v1/tool-grants/{id}`. Every change is audited.

## 8. Errors, retries and idempotency

| Reason code | HTTP (direct calls) | Meaning |
|-------------|---------------------|---------|
| `TOOL_NOT_AVAILABLE` | 404 `TOOL_NOT_FOUND` | Unknown, disabled or invisible |
| `NOT_OFFERED` | n/a (agent only) | Tool not in the agent version |
| `MISSING_SCOPE` | 403 `TOOL_FORBIDDEN` | Principal lacks scope |
| `GRANT_DENY`, `NO_GRANT`, `CONSTRAINT_VIOLATED` | 403 `TOOL_FORBIDDEN` | Grant rules |
| `CONFIRMATION_REQUIRED` | 409 `CONFIRMATION_REQUIRED` | Destructive direct call without `confirm` |
| `RATE_LIMITED` | 429 `RATE_LIMITED` | Tool quota |

`check` is side-effect free except the quota counter; a retried check may consume quota twice, which is accepted.

## 9. Observability

- Metric `hub_policy_decisions_total{decision,reason}`; histogram `hub_policy_check_seconds`.
- Every `deny` and `require_approval` for write / destructive tools is audited with the reason code and matched grant id.
- Span event `policy.decision` on the tool call span.

## 10. Tests and open questions

**Tests**
- Table-driven tests covering each step, deny-overrides-allow, constraint operators, expired grants.
- Autonomy matrix per side-effect class.
- Grant token: tampered args hash, tampered exec context hash, `fx` mismatch, expired token, wrong tenant.
- Effect classifier: a classifier result above the declared `side_effect` is rejected; an approval edit that raises the class triggers the stricter rule.
- Property test: no combination of grants makes a destructive tool callable by an agent without approval.

**Open questions**
1. Should grants support time windows (business hours only) in R1, or defer?
2. Default posture for new tenants: no grants (deny all tools until configured) or a starter grant set for read tools?
