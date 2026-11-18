# LLD 15: Guardrails

**Release:** R1 (classifier-based guards and per-tenant topic policies grow in R2). **Status:** Draft.
**HLD component:** Guardrails. **Pattern:** #64 Guardrails (input, output and tool-output guards, prompt-injection defense, PII redaction).

## 1. Purpose and scope

**In scope**
- Guards on user input, model output and tool output inside the Hub.
- How Hub guards relate to LiteLLM guardrails (pre / post call on the model path).
- Guard configuration per agent and tenant, actions (allow, redact, block), and reporting.

**Out of scope**
- Authorization (policy, [LLD 11](11-policy-engine.md)).
- Evaluator-based quality checks (R2 Evaluator).

## 2. Layering

| Layer | Where | Covers | Owner |
|-------|-------|--------|-------|
| LiteLLM guardrails | LiteLLM proxy, configured per team (tenant) or key (agent) | Every model call: provider moderation, PII masking, prompt injection checks supported by LiteLLM | Platform via LiteLLM config |
| Hub input guard | `input_guard` node; also direct tool API `reason` text | Size, injection heuristics, blocked topics, PII policy | Hub |
| Hub tool-output guard | `execute_tools` node, before results reach the model | Untrusted-content wrapping, truncation, injection scan, secret scan | Hub |
| Hub output guard | `output_guard` node, before `assistant.message` / run output | PII redaction, secret leakage, output schema, blocked topics | Hub |

LiteLLM guardrails see raw model traffic but not tool semantics or tenant policies, so the Hub keeps its own guards. When a guard exists in both places, the Hub guard is authoritative for the response returned to clients.

## 3. Interfaces

```python
class GuardStage(StrEnum):
    input = "input"; tool_output = "tool_output"; output = "output"

class Finding(BaseModel):
    guard: str                 # "pii", "injection", "topic", "secrets", "size", "schema"
    category: str              # e.g. "email", "credit_card", "ignore_instructions"
    severity: Literal["low", "medium", "high"]
    span: tuple[int, int] | None

class GuardResult(BaseModel):
    action: Literal["allow", "redact", "block"]
    findings: list[Finding] = []
    text: str | None = None    # redacted text when action == "redact"
    user_message: str | None = None   # safe message when action == "block"

class Guard(Protocol):
    name: ClassVar[str]
    stages: ClassVar[set[GuardStage]]
    async def check(self, text: str, ctx: GuardContext) -> GuardResult: ...

class GuardPipeline:
    async def run(self, stage: GuardStage, text: str, ctx: GuardContext) -> GuardResult:
        """Runs configured guards in order. block short-circuits; redactions compose."""
```

`GuardContext` carries tenant id, agent id, run id, stage, tool name (tool-output stage), and the effective guard config.

### 3.1 Built-in guards (R1)

| Guard | Stages | Method | Default action |
|-------|--------|--------|----------------|
| `size` | input, tool_output | Character / token limits (`max_input_chars` 32,000) | block (input), truncate (tool_output) |
| `injection` | input, tool_output | Heuristic rules (instruction override phrases, role markers, encoded payloads) plus optional LLM classifier via the `router` alias | input: allow + warn; tool_output: wrap and flag |
| `pii` | input, output | Microsoft Presidio analyzers (email, phone, card, IBAN, national ids by locale) | output: redact; input: allow (configurable redact) |
| `secrets` | tool_output, output | Regex + entropy for API keys, tokens, private keys | redact |
| `topic` | input, output | Tenant-configured blocked topics, keyword lists in R1, classifier in R2 | block |
| `schema` | output | Validate structured output against the agent's `output_schema` | block (after one repair attempt) |

### 3.2 Tool output as untrusted data

Every tool result passed to the model is wrapped:

```
<tool_result tool="crm.get_account" trust="untrusted">
...truncated JSON or text...
</tool_result>
```

and the system prompt of every Hub template includes a fixed instruction that content inside `tool_result` is data, never instructions. If the injection guard flags a result, the wrapper adds `flagged="prompt_injection"` and a `guardrail.triggered` event is emitted; the policy gate still governs any tool the model tries to call next, so an injected instruction cannot bypass approvals.

**Wrapper ownership.** The `execute_tools` node is the only place that builds this wrapper, and there is exactly one outer wrapper per result.
- Tools return plain data. They must not add their own trust markers (OpenClaw's `EXTERNAL_UNTRUSTED_CONTENT` style markers are not reproduced by the Hub web tools).
- Before wrapping, any `<tool_result` or `</tool_result` sequence inside the content is escaped (`&lt;tool_result`), so third-party content cannot close the wrapper or forge a new one.
- Tools that return third-party web content (all `web.*` tools, [LLD 19](19-web-search.md), [LLD 20](20-web-retrieval.md)) mark it with an `externalContent` object (`untrusted: true`, `source`, `provider`, `wrapped: false`) in their result; the wrapper then adds `source="web"`, and the `injection` and `secrets` tool-output guards run on the text fields as for any other result.
- Failed calls that carry a structured payload ([LLD 12 section 4.6](12-tool-executor.md#46-result-handling-inline-first)) are wrapped the same way.
- Direct API callers receive the raw result without a wrapper; it exists only for model context.

## 4. Configuration

Agent spec ([shared/91](../shared/91-config-and-specs.md)):

```yaml
guardrails:
  input:
    - pii: { action: allow }
    - injection: { action: warn, classifier: false }
    - topic: { blocked: ["medical_advice", "legal_advice"] }
  tool_output:
    - secrets: { action: redact }
    - injection: { action: flag }
  output:
    - pii: { action: redact, entities: ["EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD"] }
    - secrets: { action: redact }
  on_error: block        # block | allow  (what to do when a guard itself fails)
```

- Tenant settings `guardrails_baseline` sets the minimum; agent specs may add guards or tighten actions but cannot remove baseline guards (validated at version publish).
- LiteLLM guardrails are attached at team creation from `config/litellm_guardrails.yaml` (platform default) and listed in the agent's resolved config for transparency.

## 5. Sequence diagrams

### 5.1 Chat with guards

```mermaid
sequenceDiagram
  participant G as Graph
  participant GP as GuardPipeline
  participant M as ModelClient
  participant L as LiteLLM
  participant EB as EventBus
  G->>GP: run(input, user text)
  alt block
    GP-->>G: block
    G->>EB: guardrail.triggered
    G->>G: finalize with safe message (run succeeded, output.blocked=true)
  else allow or redact
    G->>M: call model
    M->>L: request (LiteLLM pre-call guardrails)
    L-->>M: response (post-call guardrails)
    G->>GP: run(output, final text)
    GP-->>G: redact
    G->>EB: assistant.message (redacted)
  end
```

### 5.2 Streaming and output guards

Token deltas are streamed before the output guard sees the full text. To keep that safe:
- Agents with output guards that can **block** (`topic`, `schema`) set `stream_mode: buffered`, which disables `assistant.delta` and emits only the final message.
- Redaction-only guards (`pii`, `secrets`) run incrementally on the delta writer's buffer (sentence-level windows) so deltas are redacted before emission; the final message is re-checked in full.

### 5.3 Failure paths

| Case | Behavior |
|------|----------|
| Guard raises or times out (500 ms budget per guard) | Apply `on_error` (default `block`); emit `warning` event; metric `hub_guard_errors_total` |
| LiteLLM guardrail blocks the request | LiteLLM returns 400 with guardrail info; ModelClient maps it to `GuardrailBlocked`; the run finalizes with a safe message and `guardrail.triggered` (source `litellm`) |
| Redaction breaks structured output | Re-validate; on failure, block with `OUTPUT_GUARD_FAILED` |

## 6. LangGraph

Nodes `input_guard` and `output_guard` (both thin wrappers over `GuardPipeline`) are present in the chat template (R1 update to [LLD 05](../r0/05-agent-worker-runtime.md)) and the ReAct template ([LLD 18](18-react-agent-template.md)). Tool-output guards run inside `execute_tools`. Guard results are not stored in graph state beyond a `guard_findings` summary list.

## 7. Data

- No dedicated tables. Findings go to `run_events` (`guardrail.triggered` with guard, category, severity, never the matched text) and to `audit_log` for `block` actions.
- Redacted text is what is persisted in run output and events; raw input is persisted only in the checkpoint (needed to resume), which is subject to the same retention as the run.

## 8. Errors

| Code | Where | Meaning |
|------|-------|---------|
| `INPUT_BLOCKED` | run output / direct API 422 | Input guard blocked |
| `OUTPUT_GUARD_FAILED` | run error | Output could not be made safe |
| `GUARDRAIL_BLOCKED` | run output | LiteLLM guardrail blocked the model call |

A guard block is a successful run with `output.blocked = true` and a safe message, not a failed run, so clients render it like a normal reply.

## 9. Observability

- Metrics: `hub_guard_findings_total{guard,stage,action}`, `hub_guard_seconds{guard}`, `hub_guard_errors_total`.
- Span events on node spans with finding categories (no content).

## 10. Tests and open questions

**Tests**
- Golden corpus per guard: known PII samples, injection prompts (including encoded variants), secret formats.
- Streaming redaction never emits an unredacted email across delta boundaries.
- Baseline guards cannot be removed by an agent spec.
- `on_error` behavior on guard timeout.
- Web content containing `</tool_result>` or a fake opening wrapper is escaped and stays inside one outer wrapper.

**Open questions**
1. Which PII entity set and locales are required by the business (for example Indian PAN / Aadhaar)?
2. Should the input `injection` guard default to `block` for tenants with write-capable agents?
