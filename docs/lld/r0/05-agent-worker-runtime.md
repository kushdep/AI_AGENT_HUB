# LLD 05: Agent Worker Runtime

**Release:** R0 (R1 adds the ReAct template, see [LLD 18](../r1/18-react-agent-template.md)). **Status:** Draft.
**HLD components:** Agent Workers, Checkpointer. **Patterns:** #69 Checkpoint and Resume, #48 Short-Term Memory, #74 Bounded Autonomy.

## 1. Purpose and scope

**In scope**
- The `worker` process: consumer loop, concurrency, heartbeats, recovery and maintenance tasks, graceful shutdown.
- Graph registry and how an agent spec becomes a compiled LangGraph graph.
- Runtime context (`RunContext`) and dependency injection into nodes.
- Base `RunState`, the node wrapper, start / crash-resume / approval-resume invocation.
- Postgres checkpointer setup.
- The R0 `chat` graph.

**Out of scope**
- Queue and state machine mechanics ([LLD 03](03-run-manager-and-queue.md)).
- Model calls ([LLD 06](06-model-client.md)).
- Tools, policy and approvals (R1).

## 2. Responsibilities and module

```
worker/
  main.py          # process bootstrap, signal handling
  consumer.py      # XREADGROUP loop, semaphore of HUB_WORKER_CONCURRENCY
  executor.py      # RunExecutor: load run, build context, invoke graph, map result
  heartbeat.py     # lease / slot / XCLAIM refresh per active run
  recovery.py      # XAUTOCLAIM loop
  maintenance.py   # leader election + tasks from LLD 03 section 5.4
graphs/
  registry.py      # GraphRegistry, GraphTemplate protocol, compiled-graph cache
  state.py         # RunState base
  context.py       # RunContext, GraphDeps
  wrapper.py       # hub_node decorator
  templates/
    chat.py        # R0
    react.py       # R1
  nodes/
    model_call.py  # shared streaming model-call node
```

### Process structure

```mermaid
flowchart TB
  Main["worker main"] --> Consumer["consumer loop"]
  Main --> Recovery["recovery loop (15 s)"]
  Main --> Maint["maintenance loop (leader only)"]
  Consumer -->|"semaphore N"| Exec1["RunExecutor task"]
  Consumer --> Exec2["RunExecutor task"]
  Exec1 --> HB1["heartbeat task"]
  Exec2 --> HB2["heartbeat task"]
  Exec1 --> Graph["compiled LangGraph"]
  Graph --> Ckpt[("lg schema checkpoints")]
```

## 3. Interfaces

### 3.1 Graph registry

```python
class GraphTemplate(Protocol):
    graph_type: ClassVar[str]                 # "chat", "react", ...
    state_schema: ClassVar[type[RunState]]
    def build(self, spec: AgentSpec) -> StateGraph: ...
    def initial_state(self, run: Run, spec: AgentSpec) -> dict: ...
    def extract_output(self, state: dict) -> RunOutput: ...

class GraphRegistry:
    def register(self, template: GraphTemplate) -> None: ...
    def compiled(self, agent_id: str, version: int, spec: AgentSpec) -> CompiledStateGraph: ...
```

- Templates register at import time through the `agent_hub.graphs` entry-point group, so new graph types are plugins.
- `compiled()` caches by `(agent_id, version)` in an LRU (512 entries). Agent versions are immutable, so the cache never needs invalidation.
- Compilation: `template.build(spec).compile(checkpointer=checkpointer)`.

### 3.2 Runtime context

LangGraph runtime context (`context_schema`) carries everything that must not be checkpointed:

```python
@dataclass(frozen=True)
class RunContext:
    tenant_id: str
    run_id: str
    request_id: str                # origin request id (runs.request_id), not the current request
    session_id: str | None
    user_id: str
    roles: frozenset[str]          # snapshot taken at run creation
    client_app: str | None
    agent_id: str
    agent_version: int
    spec: AgentSpec
    deps: GraphDeps

@dataclass(frozen=True)
class GraphDeps:
    models: ModelClient            # LLD 06
    events: EventPublisher         # LLD 04
    cancel: CancelToken            # checks hub:run:{id}:cancel
    clock: Clock
    registry: ToolRegistry | None  # R1, LLD 10
    policy: PolicyEngine | None    # R1, LLD 11
    tools: ToolGateway | None      # R1, LLD 12: execution requests and replies
    approvals: ApprovalService | None   # R1, LLD 14
    guards: GuardPipeline | None   # R1
```

Nodes receive it as `runtime: Runtime[RunContext]`. Nodes never import infrastructure modules directly, which keeps graphs unit-testable with fake deps.

The principal snapshot (`roles`, `client_app`) and the origin `request_id` are stored on the run row at creation (`runs.principal`, `runs.request_id`), because approvals can resume a run hours later when no request context exists. Every node, event and span emitted for a run binds the origin `request_id`, even when the run was advanced by a worker-internal step or an approval decision made under a different request ([LLD 00 section 9a](../00-overview.md#9a-request-id-lifecycle)).

### 3.3 Base state

```python
class RunState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]   # short-term memory (#48)
    run_id: str            # run that last wrote this thread
    step: int              # nodes executed in the current run
    usage: Annotated[Usage, merge_usage]                  # tokens / cost for the current run
    final: RunOutput | None
```

- `messages` persists across runs in the same session thread; other fields are reset by `initial_state()` at the start of each run.
- Templates extend `RunState` with their own fields.

### 3.4 Node wrapper

```python
def hub_node(name: str):
    """Wraps a node: cancel check, step limit, step events, span, error mapping."""
```

Behavior on every node entry:
1. `await ctx.deps.cancel.raise_if_cancelled()` raises `RunCancelled`.
2. If `state["step"] >= spec.limits.max_steps`, raise `MaxStepsExceeded`.
3. Emit `step.started` when `spec.emit_steps` is true.
4. Open span `hub.graph.node` with `hub.node = name`.
5. Run the node; return `{"step": state["step"] + 1, ...}` merged with the node's update.
6. Emit `step.completed`.

### 3.5 Invocation

```python
config = {
    "configurable": {"thread_id": thread_id},   # "{tenant_id}:{session_id or run_id}"
    "recursion_limit": spec.limits.max_steps * 2 + 5,
    "run_name": f"{spec.metadata.name}@{version}",
    "tags": [f"tenant:{tenant_id}", f"run:{run_id}"],
}
```

| Case | How the executor decides | Call |
|------|--------------------------|------|
| New run | `msg.kind == "start"` and the thread's last state has `run_id != this run` (or no state) | `graph.ainvoke(template.initial_state(run, spec), config, context=ctx, durability="sync")` |
| Crash resume | `msg.kind == "start"`, `attempt > 1`, thread state has `run_id == this run` and `state.next` is not empty | `graph.ainvoke(None, config, context=ctx, durability="sync")` |
| Crash after finish | thread state has `run_id == this run` and `state.next` is empty | no invocation; extract output and complete the run |
| Approval resume (R1) | `msg.kind == "resume"` | `graph.ainvoke(Command(resume=decision), config, context=ctx, durability="sync")` |

- `durability="sync"` writes each checkpoint before the next step starts, so a crash never loses a completed step. This trades some latency for correctness; templates without side effects may opt into `"async"` via `spec.runtime.durability`.
- The executor wraps the call in `asyncio.timeout(min(tenant.max_run_duration_s, spec.limits.timeout_s))`.
- After `ainvoke` returns, if the result contains `__interrupt__` (R1) the executor calls `RunManager.wait_for_approval`; otherwise it calls `template.extract_output(state)` and `RunManager.complete`.

### 3.6 Result and error mapping

| Exception | RunError code | Class |
|-----------|---------------|-------|
| `RunCancelled` | - | cancelled |
| `MaxStepsExceeded` | `MAX_STEPS_EXCEEDED` | non-retryable |
| `TimeoutError` (run timeout) | `RUN_TIMEOUT` | non-retryable |
| `BudgetExceeded` (LLD 06) | `TENANT_BUDGET_EXCEEDED` | non-retryable |
| `ModelContentFiltered` | `MODEL_CONTENT_FILTERED` | non-retryable |
| `ModelUnavailable` | `MODEL_UNAVAILABLE` | retryable |
| Postgres / Redis connection errors | `DEPENDENCY_UNAVAILABLE` | retryable |
| any other exception | `INTERNAL_ERROR` | non-retryable (logged with stack trace) |

## 4. Data model

- Reads `runs`, `agent_versions`, `sessions`; writes `runs` via the Run Manager.
- Checkpoints: schema `lg`, tables created by `AsyncPostgresSaver.setup()` during `agent-hub migrate`, owned by role `hub_lg` (see [LLD 01 section 5.2](01-identity-and-tenancy.md)).
- Checkpointer pool: separate asyncpg pool (`HUB_LG_DATABASE_URL`, `search_path=lg`), size `HUB_LG_POOL_SIZE` (default 20 per worker).

## 5. Sequence diagrams

### 5.1 Execute a new run

```mermaid
sequenceDiagram
  participant C as Consumer
  participant RM as RunManager
  participant X as RunExecutor
  participant G as Graph
  participant CK as Checkpointer
  participant EV as Events
  C->>RM: claim(msg)
  RM-->>C: Claimed(run)
  C->>X: execute(run)
  X->>X: load spec, build RunContext, compiled graph
  X->>CK: aget_state(thread)
  X->>G: ainvoke(initial_state, config, context)
  G->>EV: step / delta / message events
  G->>CK: checkpoint per step
  G-->>X: final state
  X->>RM: complete(output, usage)
  RM->>EV: run.completed
```

### 5.2 Crash and resume on another worker

```mermaid
sequenceDiagram
  participant W1 as Worker1
  participant CK as Checkpointer
  participant R as Redis
  participant W2 as Worker2
  W1->>CK: checkpoint after node prepare
  W1--xW1: process killed during call_model
  R->>R: lease expires (30 s), message idle 60 s
  W2->>R: XAUTOCLAIM
  W2->>W2: run running, attempt 1 of 3, no lease
  W2->>W2: transition to queued attempt 2, emit run.recovered, claim
  W2->>CK: aget_state(thread): run_id matches, next = call_model
  W2->>W2: ainvoke(None) resumes at call_model
```

A model call interrupted mid-stream is repeated from the start, so clients may see a second `assistant.message` with a new `message_id` after `run.recovered`.

## 6. LangGraph: R0 `chat` template

```mermaid
flowchart LR
  startNode([START]) --> prepare
  prepare --> call_model
  call_model --> finalize
  finalize --> endNode([END])
```

| Node | Reads | Writes | Behavior |
|------|-------|--------|----------|
| `prepare` | `messages`, spec | `messages` (trim marker only) | Selects the history window that fits `spec.limits.context_tokens` (count with `tiktoken` approximation): system prompt + newest messages first. Full compaction is R2 (Context Engine). |
| `call_model` | `messages`, spec | `messages` (+ AIMessage), `usage` | Calls `models.stream(...)` with the agent's alias; forwards tokens through a `DeltaWriter`; publishes `assistant.message` and `usage` when done |
| `finalize` | last AIMessage | `final` | Builds `RunOutput(message=text)` |

`ChatState = RunState` (no extra fields). `initial_state()` returns `{"messages": [HumanMessage(run.input.message, id=run.id)], "run_id": run.id, "step": 0, "usage": Usage(), "final": None}`. Using the run id as the message id makes the append idempotent under `add_messages` if the start is replayed.

System prompt: from `spec.prompt.system`, rendered with `{tenant_name}`, `{user_id}`, `{client_app}`, `{session_metadata}` (Jinja2 sandboxed environment, no attribute access).

## 7. Configuration

| Env var | Default | Purpose |
|---------|---------|---------|
| `HUB_WORKER_CONCURRENCY` | 20 | Concurrent runs per process |
| `HUB_LG_DATABASE_URL` | - | Checkpointer connection (role `hub_lg`) |
| `HUB_LG_POOL_SIZE` | 20 | Checkpointer pool size |
| `HUB_GRAPH_CACHE_SIZE` | 512 | Compiled graph LRU |
| `HUB_WORKER_SHUTDOWN_GRACE_S` | 30 | Graceful shutdown wait |

Agent spec fields used here (`graph`, `prompt`, `limits.max_steps`, `limits.timeout_s`, `limits.context_tokens`, `emit_steps`, `runtime.durability`) are defined in [shared/91](../shared/91-config-and-specs.md).

## 8. Errors, retries and idempotency

- **Graceful shutdown (SIGTERM):** stop reading new messages, wait up to the grace period for active runs, then exit without acknowledging the remaining messages. Their leases expire and other workers resume them from checkpoints.
- **Idempotent start:** the human message id equals the run id; a replayed start does not duplicate the message.
- **Side effects inside nodes** (tool calls, R1) must use idempotency keys derived from `run_id` and the LLM tool call id, because a node can re-run after a crash.

## 9. Observability

- **Spans:** `hub.run.execute` (root in worker, linked to the API trace) > `hub.graph.node` per node > `hub.llm.call` / `hub.tool.call`.
- **Metrics:** `hub_worker_active_runs` (gauge), `hub_worker_slots_free` (gauge), `hub_graph_node_duration_seconds{graph,node}`, `hub_graph_compile_total`, `hub_checkpoint_write_seconds`.
- **Langfuse:** the LangChain callback handler is attached to the graph config with `session_id = session or run`, `user_id = hashed user`, tags tenant and agent (see [LLD 07](07-observability.md)).

## 10. Tests and open questions

**Tests**
- Chat template unit test with a fake `ModelClient` and in-memory checkpointer.
- Resume decision table: each row of section 3.5 covered with real Postgres checkpointer.
- Graceful shutdown: SIGTERM during a run, resume elsewhere.
- Concurrency: 20 parallel runs per worker without cross-talk in `RunContext`.

**Open questions**
1. Is `durability="sync"` latency acceptable for chat (one checkpoint write per node), or should `chat` default to `"async"` since it has no side effects?
2. Do we need a per-session lock beyond "one active run per session" when two api replicas race on run creation? (Current design relies on a partial unique index on active runs per session; see [shared/90](../shared/90-data-model.md).)
