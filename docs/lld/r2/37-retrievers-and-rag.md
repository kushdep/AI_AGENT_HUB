# Retrievers And Rag

## Purpose and scope
R2 contract. Implementation evidence is tracked in [execution status](../../implementation/r2-r4-status.md).

## Responsibilities and module
`agent_hub.knowledge` owns this behavior and uses repositories for persistence.

## Interfaces
kb.search is a read tool through policy/audit. Citation records include collection/document/chunk IDs and source labels. SQL requires a separate read-only role, table allowlist, single SELECT statement, timeout and row cap; no arbitrary connection strings from agents. CRM uses existing governed OpenAPI tools.

## Data model
Tenant-scoped rows use FORCE RLS and explicit tenant predicates. Shared schema changes are migration `0003_r2`; existing versions and checkpoints remain readable.

## Sequence and failure handling
```mermaid
sequenceDiagram
    participant C as Caller
    participant S as Service
    participant D as Tenant repository
    C->>S: Authenticated request
    S->>S: Validate bounds and authority
    S->>D: Commit conditional change
    D-->>S: Durable result
    S-->>C: Result or bounded error
```
Commit precedes Redis publication. Retries use persisted identities; maintenance repairs missed delivery. Dependency errors do not bypass authorization.

## Graph state and configuration
State is JSON/checkpoint serializable; runtime dependencies are injected. Optional hub/v1 sections retain legacy behavior when absent. No secrets or unrestricted external URLs in checkpoint state.

## Observability
Record run, root, parent, tenant, agent/version and graph node. Parent SSE reports child lifecycle and summaries; child tokens remain on child streams.

## Verification and open questions
Exercise invalid inputs, duplicate delivery, cancellation, partial failure and cross-tenant access. Real-service evidence and remaining product choices are listed in execution status.
