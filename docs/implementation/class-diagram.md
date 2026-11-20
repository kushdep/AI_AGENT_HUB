# Agent Hub class diagram

Main classes of the `agent_hub` package on `feat/mongo-migration` (MongoDB-only store), grouped by
layer. It shows each class's key public methods and who depends on whom (`-->` uses, `..|>`
implements, `<|--` inherits, `*--` owns). Small value types, protocols and helpers are left out.
Rendered file: [class-diagram.svg](class-diagram.svg).

```mermaid
classDiagram
    direction LR

    namespace API {
        class Services {
            +authenticator
            +runs: RunManager
            +tools: DirectToolService
            +approvals: ApprovalService
            +knowledge: KnowledgeService
        }
        class Authenticator {
            +authenticate(headers, request_id) Principal
        }
    }

    namespace Runs {
        class RunManager {
            +create_run()
            +create_job()
            +claim()
            +complete()
            +cancel_run()
            +spawn_children()
            +wait_children()
            +wait_approval()
        }
        class RunQueue {
            +admit()
            +enqueue()
            +read()
            +set_cancel_flag()
        }
    }

    namespace Worker {
        class Consumer {
            +consume()
            +handle()
            +recover()
            +drain()
        }
        class RunExecutor {
            +execute(message)
        }
    }

    namespace Graphs {
        class GraphRegistry {
            +register()
            +load_plugins()
            +compiled(graph_type)
        }
        class GraphTemplate {
            <<protocol>>
            +graph_type
            +build(spec) StateGraph
            +initial_state()
            +extract_output()
        }
        class ChatTemplate
        class ReactTemplate
        class MultiTemplate
        class RouterTemplate
        class WorkflowTemplate
        class OrchestratorTemplate
        class PlanExecuteTemplate
        class RunContext {
            +tenant_id
            +run_id
            +agent_id
            +deps: GraphDeps
        }
        class GraphDeps {
            +models: ModelClient
            +events: EventPublisher
            +registry: ToolRegistry
            +policy: PolicyEngine
            +tools: ToolGateway
            +approvals: ApprovalService
        }
    }

    namespace Tools {
        class DirectToolService {
            +catalog()
            +describe()
            +invoke()
            +cancel()
        }
        class ToolRegistry {
            +get()
            +visible()
            +resolve_offered()
        }
        class ToolGateway {
            +create()
            +submit()
            +invoke()
            +wait()
        }
        class ToolQueue {
            +enqueue()
            +wait_reply()
            +publish_reply()
        }
        class ToolConsumer {
            +consume()
            +handle()
        }
        class ToolRunner {
            +handle(message)
        }
        class ToolCredentialStore {
            +put()
            +describe()
        }
    }

    namespace Governance {
        class PolicyEngine {
            +check() Decision
            +filter_catalog()
            +classify()
            +issue_grant()
        }
        class ApprovalService {
            +request_tool_approval()
            +decide()
            +expire_due()
        }
        class AuditWriter {
            +record(conn, tenant, event)
            +emit(tenant, event)
        }
    }

    namespace Tenancy_LLM {
        class TenantSettingsService {
            +get()
            +replace()
        }
        class LlmKeyService {
            +ensure_team()
            +ensure_key()
            +rotate_key()
        }
        class ModelClient {
            <<protocol>>
            +chat_model()
            +stream()
            +structured()
            +embed()
        }
        class LiteLLMModelClient
    }

    namespace Events_Webhooks {
        class RedisEventPublisher {
            +publish()
        }
        class EventReader {
            +read_range()
        }
        class EventArchiver {
            +add()
            +flush()
        }
        class WebhookOutbox {
            +enqueue_run()
            +enqueue_event()
        }
        class WebhookService {
            +create()
            +rotate_secret()
            +test()
        }
        class WebhookConsumer {
            +consume()
            +handle()
        }
    }

    namespace Knowledge_Memory {
        class KnowledgeService {
            +upload()
            +ingest()
            +search()
        }
        class MemoryService {
            +remember()
            +recall()
            +forget()
        }
    }

    namespace Store {
        class MongoDatabase {
            +tenant_session(tenant)
            +platform_session()
            +run_tx(tenant, work)
            +system()
        }
        class MongoTx {
            +tenant_id
            +coll(name) ScopedCollection
        }
        class ScopedCollection {
            +find()
            +find_one()
            +insert_one()
            +find_one_and_update()
            +vector_search()
        }
        class RunStore {
            +insert()
            +transition()
            +claim()
        }
        class RunTreeStore {
            +spawn()
            +wait()
            +cancel()
        }
        class ToolCallStore
        class ApprovalStore
        class AuditStore {
            +lock_head()
            +append()
        }
        class WebhookStore
        class KnowledgeStore {
            +replace_chunks()
            +search()
        }
        class ExtensionStore
    }

    Services --> Authenticator
    Services --> RunManager
    Services --> DirectToolService
    Services --> ApprovalService
    Services --> KnowledgeService
    Services --> WebhookService
    Services --> EventReader

    RunManager --> RunStore
    RunManager --> RunTreeStore
    RunManager --> RunQueue
    RunManager --> RedisEventPublisher
    RunManager --> WebhookOutbox

    Consumer --> RunQueue
    Consumer --> RunManager
    Consumer --> RunExecutor
    RunExecutor --> GraphRegistry
    RunExecutor --> ModelClient
    RunExecutor ..> RunContext : builds
    RunContext *-- GraphDeps

    GraphRegistry --> GraphTemplate
    GraphTemplate <|.. ChatTemplate
    GraphTemplate <|.. ReactTemplate
    GraphTemplate <|.. MultiTemplate
    MultiTemplate <|-- RouterTemplate
    MultiTemplate <|-- WorkflowTemplate
    MultiTemplate <|-- OrchestratorTemplate
    MultiTemplate <|-- PlanExecuteTemplate
    GraphDeps --> ModelClient
    GraphDeps --> ToolGateway
    GraphDeps --> PolicyEngine
    GraphDeps --> ApprovalService

    DirectToolService --> ToolRegistry
    DirectToolService --> PolicyEngine
    DirectToolService --> ToolGateway
    DirectToolService --> AuditWriter
    ToolGateway --> ToolCallStore
    ToolGateway --> ToolQueue
    ToolConsumer --> ToolQueue
    ToolConsumer --> ToolRunner
    ToolRunner --> ToolCallStore
    ToolRunner --> ToolCredentialStore

    PolicyEngine --> TenantSettingsService
    ApprovalService --> ApprovalStore
    ApprovalService --> PolicyEngine
    ApprovalService --> AuditWriter
    AuditWriter --> AuditStore

    ModelClient <|.. LiteLLMModelClient
    LiteLLMModelClient --> LlmKeyService

    RedisEventPublisher --> EventArchiver
    EventReader --> EventArchiver
    WebhookService --> WebhookStore
    WebhookService --> WebhookOutbox
    WebhookConsumer --> WebhookStore

    KnowledgeService --> KnowledgeStore
    KnowledgeService --> ModelClient
    MemoryService --> ExtensionStore

    RunStore --> MongoDatabase
    RunTreeStore --> MongoDatabase
    ToolCallStore --> MongoDatabase
    ApprovalStore --> MongoDatabase
    AuditStore --> MongoTx
    WebhookStore --> MongoDatabase
    KnowledgeStore --> MongoDatabase
    ExtensionStore --> MongoDatabase
    MongoDatabase ..> MongoTx : yields
    MongoTx ..> ScopedCollection : coll()
```

## How to read it

- **Request path:** `Services` (API) → `RunManager` saves the run with `RunStore`, then queues it in `RunQueue` (Redis). A worker's `Consumer` claims it and `RunExecutor` builds a `RunContext`. `GraphRegistry` picks the template for the agent's graph type (`chat`, `react`, or one of the four `MultiTemplate` control graphs) and runs it.
- **Tools:** graphs and the direct API both go through `PolicyEngine`, then `ToolGateway`, then `ToolQueue`. The separate tool-executor process (`ToolConsumer` → `ToolRunner`) does the actual work. Approvals pause the run through `ApprovalService`.
- **Storage:** every repository reaches MongoDB through `MongoDatabase` → `MongoTx` → `ScopedCollection`, which enforces tenant isolation on every read and write. `AuditStore` works on a `MongoTx`, so audit rows commit in the same transaction as the change they record.
- **Events:** `RedisEventPublisher` streams run events to clients through SSE and archives them with `EventArchiver`. `WebhookOutbox` writes delivery rows in the run's transaction, and `WebhookConsumer` (the dispatcher process) sends them.
