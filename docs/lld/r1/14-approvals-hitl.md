# LLD 14: Approvals and Human-in-the-Loop

**Release:** R1. **Status:** Draft.
**HLD component:** Approvals Service. **HLD flow:** Human approval (HLD section 6.5). **Patterns:** #62 Human-in-the-Loop, #74 Bounded Autonomy.

## 1. Purpose and scope

**In scope**
- Approval records for agent tool calls and direct tool calls.
- Pausing an agent run with LangGraph `interrupt()`, releasing its worker slot, and resuming with `Command(resume=...)`.
- Approve, reject and edit decisions; who may decide; expiry; notifications (events and webhooks).

**Out of scope**
- Approval UIs (API only; consumers build their own).
- Multi-step approval chains (two approvers) and procedural-memory approvals (R2, same tables with a different `kind`).

## 2. Responsibilities and module

```
approvals/
  service.py      # ApprovalService: create, decide, expire, list
  models.py       # Approval, Decision
  resume.py       # enqueue run resume / direct tool execution after decision
  router.py       # /v1/approvals endpoints
```

## 3. Interfaces

### 3.1 Domain

```python
class ApprovalKind(StrEnum):
    agent_tool_call = "agent_tool_call"
    direct_tool_call = "direct_tool_call"

class ApprovalStatus(StrEnum):
    pending = "pending"; approved = "approved"; rejected = "rejected"
    expired = "expired"; cancelled = "cancelled"

class Approval(BaseModel):
    id: str                       # apr_...
    tenant_id: str
    kind: ApprovalKind
    status: ApprovalStatus
    run_id: str | None
    request_id: str | None        # origin request id that created the underlying tool call
    tool_call_id: str
    tool_name: str
    tool_version: int
    args: dict                    # redacted for display
    args_hash: str
    reason_code: str              # why approval was needed (from Policy Engine)
    requested_by: RequesterRef    # user_id, client_app, agent_id
    request_note: str | None      # direct-call "reason" or the model's stated intent
    approver_roles: list[str]     # default ["hub.approver"]
    decision: Literal["approve", "reject", "edit"] | None
    decided_by: str | None
    decision_note: str | None
    edited_args: dict | None
    expires_at: datetime
    created_at: datetime
    decided_at: datetime | None

class ApprovalService(Protocol):
    async def create(self, p: PrincipalLike, caller: Caller, tool: ToolSpec, args: dict,
                     *, tool_call_id: str, reason_code: str, note: str | None) -> Approval: ...
    async def decide(self, p: Principal, approval_id: str, decision: DecisionIn) -> Approval: ...
    async def expire_due(self, now: datetime, limit: int = 500) -> int: ...   # maintenance loop
    async def cancel_for_run(self, tenant_id: str, run_id: str) -> int: ...   # run cancelled
```

### 3.2 HTTP

| Method | Path | Role | Description |
|--------|------|------|-------------|
| GET | `/v1/approvals?status=pending&tool=&run_id=` | hub.approver (all) / hub.user (own requests) | List |
| GET | `/v1/approvals/{id}` | hub.approver or requester | Detail including tool schema and run context summary |
| POST | `/v1/approvals/{id}/decision` | hub.approver | Decide |

```json
POST /v1/approvals/apr_01jd.../decision
{
  "decision": "edit",
  "edited_args": { "opportunity_id": "OPP-120044", "stage": "propose", "amount": 40000 },
  "note": "Capped amount at the approved quote"
}
```

| Status | Meaning |
|--------|---------|
| 200 | Decision recorded; returns the updated approval |
| 400 `TOOL_ARGS_INVALID` | Edited args fail the schema |
| 403 `FORBIDDEN` | Not an approver, or self-approval not allowed |
| 403 `TOOL_FORBIDDEN` | Edited args fail policy (for example exceed a grant constraint) |
| 404 `APPROVAL_NOT_FOUND` | Unknown in this tenant |
| 409 `APPROVAL_ALREADY_DECIDED` | Already decided, expired or cancelled |

Decisions are idempotent with `Idempotency-Key`; a second identical decision by the same user returns 200 with the existing state.

### 3.3 Who can approve (tenant setting `approval_mode`)

| Mode | Rule |
|------|------|
| `approver_role` (default) | Principal has one of `approver_roles` and is **not** the requester |
| `approver_role_or_self` | As above, but the requester may approve their own direct calls (useful for "are you sure" flows in dashboards) |

Agent-run approvals always treat the run's user as the requester.

## 4. Data model

`approvals` table (DDL in [shared/90](../shared/90-data-model.md)): columns as in `Approval`, RLS by `tenant_id`, index `(tenant_id, status, created_at)`, partial index on `expires_at WHERE status = 'pending'`. One pending approval per `tool_call_id` (unique).

## 5. Sequence diagrams

### 5.1 Agent run: approval and resume

```mermaid
sequenceDiagram
  participant W as Worker
  participant G as ReactGraph
  participant AP as ApprovalService
  participant DB as Postgres
  participant EB as EventBus
  participant H as Approver
  participant A as HubAPI
  participant Q as RunQueue
  G->>AP: create(tool call, reason)
  AP->>DB: insert approvals + tool_calls(pending_approval)
  G->>EB: approval.required
  G->>G: interrupt(payload)
  W->>DB: run status=waiting_approval (checkpoint saved)
  W->>W: release lease and tenant slot
  W->>EB: run.waiting_approval
  H->>A: POST /v1/approvals/{id}/decision approve
  A->>AP: decide
  AP->>DB: update approval (conditional on status=pending)
  AP->>DB: run waiting_approval -> queued, kind=resume
  AP->>Q: enqueue run (kind=resume)
  AP->>EB: approval.resolved
  Q->>W: claim
  W->>G: ainvoke(Command(resume={decision, args, approval_id}))
  G->>G: execute_tools with new grant token
```

The resume payload is `{"approval_id", "decision", "args", "note"}`, where `args` are the edited args when `decision == "edit"`.

### 5.2 Direct call: approval then execution

```mermaid
sequenceDiagram
  participant H as Approver
  participant A as HubAPI
  participant AP as ApprovalService
  participant PE as PolicyEngine
  participant GW as ToolGateway
  H->>A: POST decision approve
  A->>AP: decide
  AP->>PE: check(original requester, direct, tool, final args, approved=true)
  PE-->>AP: allow + grant token
  AP->>GW: enqueue_approved(tool_call_id)
  Note over GW: executes, result via GET /v1/tool-calls/{id} or webhook
```

### 5.3 Failure paths

| Case | Behavior |
|------|----------|
| Two approvers decide at once | Conditional `UPDATE ... WHERE status = 'pending'`; the loser gets 409 |
| Edited args escalate privileges | Re-run `PolicyEngine.check` for the **requester** with the edited args (approval step skipped); a deny returns 403 and the approval stays pending |
| Approval expires (default 24 h, `approval_ttl_s` tenant setting) | Maintenance leader calls `expire_due`; agent runs resume with `decision = "expired"` (the model is told the action was not approved); direct calls become `cancelled` |
| Run cancelled while waiting | `cancel_for_run` marks pending approvals `cancelled` |
| Resume enqueue fails after the decision commit | Orphan repair: maintenance finds runs `queued` but not in the stream (same path as [LLD 03](../r0/03-run-manager-and-queue.md)) |
| Tool spec changed or disabled while waiting | Agent runs use the frozen version; if the version was disabled, execution fails with `TOOL_NOT_AVAILABLE` and the model is told |

## 6. LangGraph

The ReAct template's `approval_interrupt` node ([LLD 18](18-react-agent-template.md)):

```python
async def approval_interrupt(state: ReactState, runtime: Runtime[GraphDeps]) -> dict:
    pending = state["pending_approvals"]            # list of {tool_call_id, approval_id, ...}
    decisions = interrupt({"type": "approval", "approvals": pending})
    # decisions: {approval_id: {"decision": ..., "args": ..., "note": ...}}
    return {"approval_decisions": decisions, "pending_approvals": []}
```

- All approvals needed in one model step are created before a single `interrupt()`, so one pause covers parallel tool calls. The run resumes when **all** of them are decided; `decide` enqueues the resume only when no pending approvals remain for the run (checked inside the same transaction).
- Code before `interrupt()` re-runs on resume, so approval creation is idempotent by `tool_call_id`.
- The worker distinguishes `GraphInterrupt` from errors and sets `waiting_approval` (see [LLD 05](../r0/05-agent-worker-runtime.md) invocation table).
- `max_run_duration_s` does not count time spent in `waiting_approval`.

**Request id across the pause:** the run's `request_id` (stored on `runs.request_id` at creation) stays unchanged for the whole lifetime of the run, including after an approval resume — it identifies the request that *started* the run, not the request that most recently advanced it. The approver's `POST /v1/approvals/{id}/decision` call has its own, different request id; that request id is what appears in the `api` access log and the `approval.decided` audit row for the decision itself ([LLD 16](16-audit-log.md)), and is joined to the run only through `approvals.run_id` / `approvals.tool_call_id`, never written onto the run row. When the resumed graph re-executes, its nodes, events and spans bind the run's origin `request_id` again, so a single trace never silently switches identity mid-run.

## 7. Configuration

| Setting | Where | Default |
|---------|-------|---------|
| `approval_mode` | tenant settings | `approver_role` |
| `approval_ttl_s` | tenant settings | 86400 |
| `approver_roles` | tool spec field `approver_roles` (override) | `["hub.approver"]` |

## 8. Errors, retries and idempotency

New codes: `APPROVAL_NOT_FOUND` (404), `APPROVAL_ALREADY_DECIDED` (409). Decisions and resumes are idempotent by approval id and by the conditional state update.

## 9. Observability

- Events: `approval.required`, `approval.resolved` (run stream); webhooks `approval.required`, `approval.resolved` for approver notification ([LLD 17](17-async-jobs-webhooks.md)).
- Metrics: `hub_approvals_pending{tenant}` (gauge, sampled), `hub_approval_decision_seconds` (time to decide), `hub_approvals_total{decision}`.
- Audit: `approval.requested`, `approval.decided` (with edited-args diff hash), `approval.expired`.

## 10. Tests and open questions

**Tests**
- Interrupt and resume across worker restarts (real Postgres checkpointer).
- Parallel tool calls needing two approvals: resume only after both.
- Edit that violates a grant constraint is rejected.
- Expiry resumes the run with `expired`.
- Concurrent decisions: one wins.

**Open questions**
1. Do approvers need delegation (out-of-office) or group assignment beyond roles in R1?
2. Should reject reasons be shown to the model verbatim (risk: prompt injection by approver text) or summarized as "rejected"?
