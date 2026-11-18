# LLD 18: ReAct Agent Template

**Release:** R1. **Status:** Draft, revision 2 (tool-suite amendments).
**HLD component:** Agent Workers (graph templates). **Patterns:** #2 ReAct, #1 Tool Use, #11 Sequential Pipeline and #12 Prompt Chaining (as fixed graph shapes), #62 Human-in-the-Loop, #64 Guardrails, #74 Bounded Autonomy.

## 1. Purpose and scope

**In scope**
- The `react` graph template: a single governed agent that reasons, calls tools through policy and approvals, and answers.
- The R1 Agent Spec fields it uses, with a full example.
- Limits, parallel tool calls, error feedback to the model, streaming.

**Out of scope**
- Multi-agent routing, Plan-and-Execute, evaluators (R2).
- Memory beyond the session thread (R3).

## 2. Responsibilities and module

```
graphs/react/
  template.py     # ReactTemplate(GraphTemplate)
  state.py        # ReactState
  nodes.py        # input_guard, agent, policy_gate, approval_interrupt, execute_tools, output_guard, finalize
  prompts.py      # fixed safety preamble + tool-result wrapping
```

R1 adds three dependencies to `GraphDeps` ([LLD 05](../r0/05-agent-worker-runtime.md)): `registry: ToolRegistry`, `policy: PolicyEngine`, and `tools: ToolGateway` (execution only), plus `approvals` and `guards`.

## 3. Interfaces

### 3.1 State

```python
class PlannedCall(TypedDict):
    llm_call_id: str            # id from the model's tool call
    tool_name: str              # dotted Hub name
    args: dict
    tool_call_id: str           # tcl_..., derived deterministically (see 3.3)
    decision: Literal["allow", "deny", "require_approval"]
    reason_code: str
    grant_token: str | None
    approval_id: str | None

class ReactState(RunState, total=False):
    planned: list[PlannedCall]              # calls from the latest model step
    pending_approvals: list[dict]
    approval_decisions: dict[str, dict]
    tool_error_count: int
    tool_calls_total: int
    guard_findings: list[dict]
    blocked: bool
```

### 3.2 Graph

```mermaid
flowchart TB
  startNode([START]) --> input_guard
  input_guard -->|blocked| finalize
  input_guard --> agent
  agent -->|"tool calls"| policy_gate
  agent -->|"final answer"| output_guard
  policy_gate -->|"any require_approval"| approval_interrupt
  policy_gate -->|"all allow or deny"| execute_tools
  approval_interrupt --> execute_tools
  execute_tools --> agent
  output_guard --> finalize
  finalize --> endNode([END])
```

| Node | Behavior |
|------|----------|
| `input_guard` | Runs the input guard pipeline on the new user message; on block, sets `blocked` and a safe `final` |
| `agent` | Calls the model (alias from spec) bound to the agent version's `resolved_tools` (LLM-safe names, `.` mapped to `__`, [LLD 10](10-tool-registry.md)). Streams `assistant.delta` (unless `stream_mode: buffered`). Enforces `max_tool_calls_per_step` by truncating extra calls and appending a note |
| `policy_gate` | For each tool call: map name back, validate args against `input_schema` (invalid args become a deny with `TOOL_ARGS_INVALID`), call `PolicyEngine.check` with the run's principal snapshot and an agent `Caller`. For `require_approval`, creates the approval (idempotent by `tool_call_id`). Emits `approval.required` |
| `approval_interrupt` | Single `interrupt()` for all pending approvals of this step ([LLD 14](14-approvals-hitl.md)). On resume, approved / edited calls get a fresh policy check with the final args and a new grant token; rejected / expired ones become denies |
| `execute_tools` | Executes allowed calls in parallel (`asyncio.gather`, bounded by `max_parallel_tools`) through `ToolGateway.invoke`; emits `tool.started` / `tool.completed` / `tool.failed`; runs the tool-output guard; appends one `ToolMessage` per original model tool call (denies included) |
| `output_guard` | Output guards on the final text; redaction or block |
| `finalize` | Builds `RunOutput` (message, optional structured output validated against `output_schema`, `blocked` flag), emits `assistant.message` |

Routing after `agent`: tool calls present and `tool_calls_total < limits.max_tool_calls` goes to `policy_gate`; otherwise `output_guard`. When the tool call budget is exhausted the template makes one last model call with tools unbound and an instruction to answer with what it has.

### 3.3 Deterministic tool call ids

`tool_call_id = "tcl_" + ulid_from_hash(run_id, llm_call_id)` and the executor idempotency key is `"{run_id}:{llm_call_id}"`. Because nodes before an `interrupt()` and nodes interrupted by a crash re-run, deterministic ids make approval creation and tool execution idempotent: a re-run finds the existing `tool_calls` row and reuses its result.

### 3.4 What the model sees for each outcome

| Outcome | `ToolMessage` content |
|---------|----------------------|
| Success | `<tool_result tool="..." trust="untrusted">` + result truncated to `limits.tool_result_tokens` `</tool_result>` |
| Tool failure | `{"error": {"code": "TOOL_TIMEOUT", "message": "...", "retryable": true}}` |
| Tool failure with payload | The tool's structured payload inside the untrusted wrapper, plus `{"error": {"code": ..., "retryable": ...}}`. The web tools use this for their `error` branch (for example `missing_api_key` with setup guidance) |
| Result too large | `{"error": {"code": "TOOL_RESULT_TOO_LARGE", "message": "Result exceeded 64 KB; narrow the request"}}` |
| Stored as artifact | `{"result_ref": "art_...", "size_bytes": N, "note": "Full result stored; not shown"}`. The model never sees document-service ids or URLs |
| Cancelled | No `ToolMessage` is produced after a run cancel (the run ends). A user cancel through the direct API does not apply to agent calls |
| Policy deny | `{"error": {"code": "NOT_PERMITTED", "reason": "NO_GRANT"}}` (no grant details) |
| Rejected / expired approval | `{"error": {"code": "NOT_APPROVED", "reason": "rejected"}}`; approver notes are not passed verbatim (open question in LLD 14) |
| Invalid args | `{"error": {"code": "INVALID_ARGUMENTS", "details": [...]}}` so the model can correct itself |

`tool_error_count` counts every call that ends `failed` (including failures that carry a payload and `TOOL_RESULT_TOO_LARGE`) and invalid args; when it reaches `limits.max_tool_errors` the run ends with a best-effort answer and a `warning` event. `ToolMessage`s are appended in the order of the model's tool calls, one per call, whatever the outcome.

## 4. Agent Spec (R1)

Full JSON Schema in [shared/91](../shared/91-config-and-specs.md). Example:

```yaml
apiVersion: hub/v1
kind: Agent
metadata:
  name: crm-assistant
  title: CRM Assistant
  description: Answers questions about accounts and opportunities and updates them on request.
  tags: [crm]
spec:
  graph: react
  model:
    alias: default              # resolved by LiteLLM via config/model_aliases.yaml
    temperature: 0.2
    max_output_tokens: 1500
  prompt:
    system: |
      You are the CRM assistant for {tenant_name}. Use tools to look up facts; never guess IDs.
      Ask for confirmation in your answer before proposing destructive changes.
  tools:
    - crm.search_accounts
    - crm.get_account
    - crm.update_opportunity@4      # pinned version
    - mcp.analytics.*               # pattern, expanded at publish time
  autonomy: supervised              # read_only | supervised | autonomous_writes
  limits:
    max_steps: 16                   # graph node executions per run
    max_tool_calls: 8               # per run
    max_tool_calls_per_step: 5
    max_parallel_tools: 4
    max_tool_errors: 3
    context_tokens: 24000
    tool_result_tokens: 2000
    timeout_s: 300
  guardrails:
    input:  [ { injection: { action: warn } } ]
    output: [ { pii: { action: redact } } ]
  output_schema: null               # optional JSON Schema for structured output
  stream_mode: tokens               # tokens | buffered
  emit_steps: true
  runtime:
    durability: sync
```

The R1 web tools ship with a platform agent `config/agents/research-assistant.yaml` (`graph: react`, `autonomy: read_only`, tools `web.search`, `web.fetch`, `web.firecrawl_search`, `web.firecrawl_scrape`, `web.tavily_search`, `web.tavily_extract`, `limits.tool_result_tokens: 4000`). Tools that are offered but not configured for a tenant fail at call time with `TOOL_UNAVAILABLE` ([LLD 10 section 3.9](10-tool-registry.md#39-availability-at-call-time)).

**Publishing** (`POST /v1/agents/{id}/versions`, [LLD 10](10-tool-registry.md)): validates the spec, expands tool patterns, checks every tool exists and is visible, freezes `resolved_tools` (name, version, LLM name, schema hash), checks the tenant allows the model alias, and checks guardrail baselines. Versions are immutable.

Note that `max_steps` counts nodes, so one tool round trip is about four steps (`agent`, `policy_gate`, `execute_tools`, back to `agent`). The publish validator warns when `max_steps < 4 * max_tool_calls / max_tool_calls_per_step + 4`.

## 5. Sequence diagrams

### 5.1 Read-only tool loop

```mermaid
sequenceDiagram
  participant G as ReactGraph
  participant M as ModelClient
  participant PE as PolicyEngine
  participant GW as ToolGateway
  participant EB as EventBus
  G->>M: agent step (tools bound)
  M-->>G: tool_calls [crm.get_account]
  G->>PE: check
  PE-->>G: allow + grant
  G->>EB: tool.started
  G->>GW: invoke
  GW-->>G: result
  G->>EB: tool.completed
  G->>M: agent step with ToolMessage
  M-->>G: final answer (streamed)
  G->>EB: assistant.message
```

### 5.2 Mixed decisions in one step

The model requests `crm.get_account` (allow), `crm.update_opportunity` (require approval) and `crm.delete_account` (deny, not offered). The graph creates one approval and interrupts; on approval it executes both allowed calls in parallel and returns three `ToolMessage`s (one success, one success after approval, one `NOT_PERMITTED`) in the original order.

### 5.3 Failure paths

| Case | Behavior |
|------|----------|
| Worker crash during `execute_tools` | Resume re-runs the node; finished calls are returned from `tool_calls`; idempotent tools re-execute; non-idempotent ones return `TOOL_OUTCOME_UNKNOWN` to the model |
| Model returns malformed tool call JSON | Treated as invalid args; counted in `tool_error_count` |
| Model calls an unknown tool name | `INVALID_ARGUMENTS` with "unknown tool"; never reaches policy |
| Cancel during tool execution | `execute_tools` watches the run cancel flag while waiting. On cancel it calls `ToolGateway.cancel(reason="run")` for running calls of interruptible tools (they end `cancelled`), stops waiting, and the run ends at the node boundary. Non-interruptible calls finish in the executor and are recorded, but their results are not fed back. No late `ToolMessage` is written to the checkpoint after the cancel |

## 6. LangGraph details

- `context_schema=RunContext`; state schema `ReactState`; checkpointer per [LLD 05](../r0/05-agent-worker-runtime.md).
- Conditional edges are pure functions of state (no I/O), so replays are deterministic.
- Model binding: `chat_model.bind_tools(tool_defs, parallel_tool_calls=True)`; `tool_choice` stays `auto`.
- `messages` keeps the full tool round trips; the `prepare` trimming from the chat template runs inside `agent` before each model call and never splits an AI message from its tool results.

## 7. Configuration

All behavior comes from the agent spec and tenant settings; there are no template-specific env vars. Defaults: `max_steps 16`, `max_tool_calls 8`, `max_tool_calls_per_step 5`, `max_parallel_tools 4`, `max_tool_errors 3`, `tool_result_tokens 2000`.

## 8. Errors

Run-level errors reuse [LLD 05](../r0/05-agent-worker-runtime.md) codes (`MAX_STEPS_EXCEEDED`, `RUN_TIMEOUT`, model errors). Tool-level problems never fail the run by themselves; they are fed back to the model as described above.

## 9. Observability

- Spans: `hub.graph.node` per node; `hub.tool.call` per planned call (child of `execute_tools`) linked to the executor span.
- Metrics: `hub_react_tool_calls_per_run` (histogram), `hub_react_loop_iterations` (histogram), `hub_react_budget_exhausted_total`.
- Langfuse: one trace per run with generations and tool spans (content per `trace_content` setting, [LLD 07](../r0/07-observability.md)).

## 10. Tests and open questions

**Tests**
- Scripted fake model (deterministic tool call sequences) covering each node and routing branch.
- Interrupt / resume with mixed decisions, and crash at every node boundary (kill and resume on a second worker).
- Idempotency of approval creation and tool execution across re-runs.
- Token budget: trimming never orphans a `ToolMessage`.
- Prompt injection corpus in tool results never results in an unapproved write.
- One `ToolMessage` per model tool call in order, for mixed success, failure-with-payload, deny and too-large outcomes.
- Run cancel while a web tool is running: the call ends `cancelled` and no `ToolMessage` follows.

**Open questions**
1. Should `max_steps` count model calls instead of graph nodes for easier reasoning by agent authors?
2. Do we need per-tool `max_calls_per_run` in the spec (for example at most one `crm.send_email`)?
