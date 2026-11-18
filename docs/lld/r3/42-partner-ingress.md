# 42: Partner Ingress

Status: implementation contract; live acceptance remains separately tracked.

## Purpose, interfaces and execution

A separate listener accepts only Hub partner tokens, verifies hashes in constant time, applies per-partner limits, and resolves an enabled service principal. Client gateway tokens never authenticate here. Signed webhook bodies bind timestamp and event ID.

## Persistence and authorization

Use tenant-scoped repository transactions with FORCE RLS. Authentication precedes resource lookup. IDs and external input never select an unregistered implementation. Commit precedes queue publication; durable identities repair missed delivery.

## Failure and recovery

Validation and authorization failures fail closed. Retry only idempotent operations. Conditional updates and unique receipt keys arbitrate races. Cancellation, timeout and process loss cannot activate an unapproved change or leak data to another scope.

## Verification

Local tests cover scope boundaries, invalid input, duplicates, bounded execution, stale state and recovery. Integration/deployment/provider quality checks remain pending until executed. See the [execution ledger](../../implementation/r2-r4-status.md).
