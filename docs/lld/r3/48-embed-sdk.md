# 48: Embed Sdk

Status: implementation contract; live acceptance remains separately tracked.

## Purpose, interfaces and execution

A TypeScript client obtains short-lived credentials through a supplied token provider, creates sessions/runs, parses SSE incrementally, reconnects with Last-Event-ID, deduplicates IDs, and exposes approval and cancellation APIs. A widget uses textContent and never stores a gateway service token.

## Persistence and authorization

Use tenant-scoped repository transactions with FORCE RLS. Authentication precedes resource lookup. IDs and external input never select an unregistered implementation. Commit precedes queue publication; durable identities repair missed delivery.

## Failure and recovery

Validation and authorization failures fail closed. Retry only idempotent operations. Conditional updates and unique receipt keys arbitrate races. Cancellation, timeout and process loss cannot activate an unapproved change or leak data to another scope.

## Verification

Local tests cover scope boundaries, invalid input, duplicates, bounded execution, stale state and recovery. Integration/deployment/provider quality checks remain pending until executed. See the [execution ledger](../../implementation/r2-r4-status.md).
