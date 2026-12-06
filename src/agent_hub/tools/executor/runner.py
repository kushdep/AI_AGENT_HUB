"""One tool-call message, end to end (LLD 12 section 4)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from agent_hub.audit.models import FORBIDDEN_DETAIL_KEYS, AuditActor, AuditEmitter, AuditEvent
from agent_hub.common.specs import TenantSettings
from agent_hub.common.time import now_ms, utcnow
from agent_hub.common.tool_specs import ExecContext, SideEffect, ToolSource, ToolSpec, args_hash
from agent_hub.observability.logging import get_logger
from agent_hub.policy.grant_token import GrantClaims, GrantInvalid, GrantSigner
from agent_hub.store.records import CredentialMeta, ToolCallRecord
from agent_hub.tools.context import ArtifactStore, InternalService, ToolExecContext
from agent_hub.tools.errors import TRANSIENT, ToolError, ToolFailure
from agent_hub.tools.executor.adapters import ToolAdapter
from agent_hub.tools.executor.breaker import CircuitBreaker, UpstreamBreaker, tool_key
from agent_hub.tools.executor.cache import CacheStore, CallCache
from agent_hub.tools.executor.cancel import CallCancelHandle, CancelRegistry
from agent_hub.tools.executor.credentials import CallCredentials, CiphertextSource
from agent_hub.tools.executor.egress import EgressFactory
from agent_hub.tools.executor.limits import ToolLimits
from agent_hub.tools.executor.results import bounded_payload, store_result, validate_output
from agent_hub.tools.queue import ToolMessage, ToolQueue

log = get_logger(__name__)

TerminalHook = Callable[[Any, ToolCallRecord], Awaitable[None]]


class CallRows(Protocol):
    async def get(self, tenant_id: str, tool_call_id: str) -> ToolCallRecord | None: ...
    async def transition(
        self,
        tenant_id: str,
        tool_call_id: str,
        *,
        to: str,
        allowed_from: list[str],
        values: dict[str, Any] | None = None,
        attempt: int | None = None,
        hook: Any = None,
    ) -> ToolCallRecord | None: ...
    async def start_attempt(
        self, tenant_id: str, tool_call_id: str, expected_attempt: int
    ) -> ToolCallRecord | None: ...


class SpecLookup(Protocol):
    async def get(self, tenant_id: str, name: str, version: int | None = None) -> ToolSpec | None: ...


class VersionedSettings(Protocol):
    async def get_versioned(self, tenant_id: str) -> tuple[TenantSettings, int]: ...


class CredentialRows(CiphertextSource, Protocol):
    async def describe(self, tenant_id: str, names: Any = None) -> dict[str, CredentialMeta]: ...
    async def describe_prefix(self, tenant_id: str, prefix: str) -> dict[str, CredentialMeta]: ...


@dataclass
class RunnerConfig:
    executor_id: str
    inline_max_bytes: int = 65536
    artifact_max_bytes: int = 8 * 1024 * 1024
    cancel_grace_s: float = 2.0
    retry_backoff_s: tuple[float, ...] = (0.25, 1.0)
    retry_min_remaining_s: float = 1.0
    defer_ms: int = 500
    lease_slack_s: int = 30


@dataclass
class RunnerDeps:
    calls: CallRows
    specs: SpecLookup
    settings: VersionedSettings
    credentials: CredentialRows
    queue: ToolQueue
    signer: GrantSigner
    breaker: CircuitBreaker
    limits: ToolLimits
    cancels: CancelRegistry
    cache: CacheStore
    adapters: Mapping[ToolSource, ToolAdapter]
    keyring: Any
    audit: AuditEmitter
    classify: Callable[[ToolSpec, dict[str, Any]], SideEffect] = field(
        default=lambda spec, _args: spec.side_effect
    )
    egress: EgressFactory | None = None
    artifacts: Callable[[ToolCallRecord], ArtifactStore] | None = None
    terminal_hook: TerminalHook | None = None
    knowledge: Any | None = None
    extensions: Any | None = None
    files: Any | None = None
    format_profiles: Any | None = None
    service_history: Any | None = None
    services: Mapping[str, InternalService] = field(default_factory=dict)


class _Abandon(Exception):
    """Shutdown: leave the message unacknowledged, write nothing."""


class _Cancelled(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _error(code: str, message: str, **details: Any) -> dict[str, Any]:
    return ToolError(code=code, message=message, details=details).model_dump()


def _safe_details(details: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in details.items() if k not in FORBIDDEN_DETAIL_KEYS}


class ToolRunner:
    def __init__(self, deps: RunnerDeps, config: RunnerConfig) -> None:
        self.deps = deps
        self.config = config

    # --- entry point ----------------------------------------------------------------------
    async def handle(self, msg: ToolMessage) -> bool:
        """Process one message; ``True`` means acknowledge it."""
        d = self.deps
        try:
            claims = d.signer.verify(msg.grant_token)
        except GrantInvalid as exc:
            return await self._grant_invalid(msg, None, exc.reason)
        if claims.tenant_id != msg.tenant_id or claims.tool_call_id != msg.tool_call_id:
            return await self._grant_invalid(msg, None, "binding")
        row = await d.calls.get(msg.tenant_id, msg.tool_call_id)
        if row is None:
            log.warning("tool_call_missing", tool_call_id=msg.tool_call_id)
            return True
        if row.terminal:
            await self._reply(row)
            return True
        if row.status == "pending_approval":
            return True
        if not self._claims_match(claims, row):
            return await self._grant_invalid(msg, row, "mismatch")
        if row.status == "running" and await d.queue.lease_exists(row.id):
            return True
        spec = await d.specs.get(row.tenant_id, row.tool_name, row.tool_version)
        if row.status == "running" and spec is not None and not spec.idempotent:
            await self._finish_early(
                row,
                "failed",
                _error("TOOL_OUTCOME_UNKNOWN", "The executor stopped while this call was running."),
            )
            return True
        if row.deadline_at is not None and row.deadline_at <= utcnow():
            await self._finish_early(
                row, "failed", _error("TOOL_TIMEOUT", "Deadline passed before execution.", phase="queued")
            )
            return True
        reason = await d.cancels.check_flag(row.id)
        if reason is not None:
            await self._finish_early(
                row,
                "cancelled",
                _error("TOOL_CANCELLED", "Tool call was cancelled.", reason=reason),
                cancel_reason=reason,
            )
            return True
        if spec is None:
            await self._finish_early(
                row, "failed", _error("TOOL_UNAVAILABLE", "Tool version is not available.")
            )
            return True
        args = await d.queue.load_args(row.id)
        if args is None and not spec.redact_paths:
            args = row.args
        if args is None:
            await self._finish_early(row, "failed", _error("TOOL_ARGS_INVALID", "Call arguments expired."))
            return True
        if args_hash(args) != row.args_hash:
            return await self._grant_invalid(msg, row, "args_hash")
        if spec.effect_classifier:
            try:
                effect = d.classify(spec, args).value
            except ValueError:
                effect = None
            if effect != claims.effect:
                return await self._grant_invalid(msg, row, "effect")
        settings, settings_version = await d.settings.get_versioned(row.tenant_id)
        return await self._run_limited(msg, row, spec, args, settings, settings_version)

    @staticmethod
    def _claims_match(claims: GrantClaims, row: ToolCallRecord) -> bool:
        return (
            claims.tool == row.tool_name
            and claims.version == row.tool_version
            and claims.args_hash == row.args_hash
            and claims.exec_context_hash == row.exec_context_hash
            and claims.effect == row.effect_class
        )

    # --- limits, breaker, attempt -----------------------------------------------------------
    async def _run_limited(
        self,
        msg: ToolMessage,
        row: ToolCallRecord,
        spec: ToolSpec,
        args: dict[str, Any],
        settings: TenantSettings,
        settings_version: int,
    ) -> bool:
        d, cfg = self.deps, self.config
        remaining_s = self._remaining_s(row)
        acquired = await d.limits.acquire(
            row.tenant_id,
            spec.name,
            row.id,
            tool_limit=spec.max_concurrency,
            tenant_limit=settings.max_concurrent_tool_calls,
            ttl_ms=int((remaining_s + cfg.lease_slack_s) * 1000),
        )
        if not acquired:
            await d.queue.defer(msg, now_ms() + cfg.defer_ms)
            return True
        try:
            if not await d.breaker.allow(tool_key(spec.name)):
                await self._finish_early(
                    row, "failed", _error("TOOL_CIRCUIT_OPEN", f"{spec.name} is temporarily unavailable.")
                )
                return True
            started = await d.calls.start_attempt(row.tenant_id, row.id, row.attempt)
            if started is None:
                return True
            await d.queue.acquire_lease(row.id, cfg.executor_id, int(remaining_s) + cfg.lease_slack_s)
            try:
                return await self._execute(started, spec, args, settings, settings_version)
            finally:
                await d.queue.release_lease(row.id, cfg.executor_id)
        finally:
            await d.limits.release(row.tenant_id, spec.name, row.id)

    @staticmethod
    def _remaining_s(row: ToolCallRecord) -> float:
        if row.deadline_at is None:
            return 0.0
        return max((row.deadline_at - utcnow()).total_seconds(), 0.0)

    async def _context(
        self,
        row: ToolCallRecord,
        spec: ToolSpec,
        settings: TenantSettings,
        settings_version: int,
        cancel: CallCancelHandle,
    ) -> tuple[ToolExecContext, CallCache]:
        d = self.deps
        exact = [r for r in spec.credential_refs if not r.endswith("*")]
        described: dict[str, CredentialMeta] = (
            await d.credentials.describe(row.tenant_id, exact) if exact else {}
        )
        for pattern in (r for r in spec.credential_refs if r.endswith("*")):
            described.update(await d.credentials.describe_prefix(row.tenant_id, pattern[:-1]))
        credentials = CallCredentials(
            d.credentials, d.keyring, tenant_id=row.tenant_id, spec=spec, described=described
        )
        cache = CallCache(
            d.cache,
            tool=spec.name,
            version=spec.version,
            tenant_id=row.tenant_id,
            user_id=row.user_id,
            settings_version=settings_version,
            credentials=credentials.described,
            bypass=(row.exec_context or {}).get("cache") == "bypass",
        )
        http = (
            d.egress.with_defaults(
                default_max_bytes=spec.effective_max_response_bytes, request_id=row.request_id
            )
            if d.egress is not None
            else None
        )
        ctx = ToolExecContext(
            tenant_id=row.tenant_id,
            user_id=row.user_id,
            tool_call_id=row.id,
            run_id=row.run_id,
            agent_id=row.agent_id,
            knowledge=d.knowledge,
            extensions=d.extensions,
            files=d.files,
            format_profiles=d.format_profiles,
            service_history=d.service_history,
            request_id=row.request_id,
            attempt=row.attempt,
            deadline=asyncio.get_running_loop().time() + self._remaining_s(row),
            exec_context=ExecContext.model_validate(row.exec_context or {}),
            http=http,
            credentials=credentials,
            cache=cache,
            cancel=cancel,
            artifacts=d.artifacts(row) if d.artifacts is not None else None,
            tenant_settings=settings,
            upstream=UpstreamBreaker(d.breaker),
            services=d.services,
        )
        return ctx, cache

    async def _execute(
        self,
        row: ToolCallRecord,
        spec: ToolSpec,
        args: dict[str, Any],
        settings: TenantSettings,
        settings_version: int,
    ) -> bool:
        d, cfg = self.deps, self.config
        cancel = d.cancels.register(row.id)
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            ctx, cache = await self._context(row, spec, settings, settings_version, cancel)
            await d.cancels.check_flag(row.id)
            status, values = "succeeded", {}
            try:
                value = await self._attempts(spec, args, ctx, cancel)
                validate_output(spec, value)
                stored = await store_result(
                    value,
                    inline_max=cfg.inline_max_bytes,
                    artifacts=ctx.artifacts,
                    artifact_max=cfg.artifact_max_bytes,
                )
                values = {"result": stored.result, "result_ref": stored.result_ref, "error": None}
            except _Abandon:
                log.info("tool_call_abandoned", tool_call_id=row.id)
                return False
            except _Cancelled as exc:
                status = "cancelled"
                values = {
                    "error": _error("TOOL_CANCELLED", "Tool call was cancelled.", reason=exc.reason),
                    "cancel_reason": exc.reason,
                }
            except ToolFailure as exc:
                status = "failed"
                values = {
                    "error": exc.to_error().model_dump(),
                    "result": bounded_payload(exc.payload, cfg.inline_max_bytes),
                }
                if exc.code == "TOOL_TIMEOUT" and ctx.remaining() <= 0:
                    values["cancel_reason"] = "deadline"
            except Exception as exc:
                log.exception("tool_unhandled_error", tool=spec.name, tool_call_id=row.id)
                status = "failed"
                values = {"error": _error("TOOL_REMOTE_ERROR", f"Tool raised {type(exc).__name__}.")}
            duration_ms = int((loop.time() - started) * 1000)
            values.update({"duration_ms": duration_ms, "finished_at": utcnow()})
            final = await d.calls.transition(
                row.tenant_id,
                row.id,
                to=status,
                allowed_from=["running"],
                values=values,
                attempt=row.attempt,
                hook=d.terminal_hook,
            )
            if final is None:
                final = await d.calls.get(row.tenant_id, row.id) or row
            else:
                await self._record_breaker(spec, final)
                await self._audit_executed(final, spec, ctx.audit_details, cache.statuses)
            await self._reply(final)
            return True
        finally:
            d.cancels.unregister(row.id)

    async def _attempts(
        self, spec: ToolSpec, args: dict[str, Any], ctx: ToolExecContext, cancel: CallCancelHandle
    ) -> Any:
        cfg = self.config
        adapter = self.deps.adapters.get(spec.source)
        if adapter is None:
            raise ToolFailure("TOOL_UNAVAILABLE", f"No adapter for {spec.source} tools.")
        retries = 0
        while True:
            try:
                return await self._attempt(adapter, spec, args, ctx, cancel)
            except ToolFailure as exc:
                can_retry = (
                    spec.retry_owner == "executor"
                    and spec.idempotent
                    and exc.retryable
                    and exc.code in TRANSIENT
                    and retries < len(cfg.retry_backoff_s)
                    and ctx.remaining() - cfg.retry_backoff_s[retries] >= cfg.retry_min_remaining_s
                )
                if not can_retry:
                    raise
                await asyncio.sleep(cfg.retry_backoff_s[retries])
                retries += 1
                ctx.attempt += 1
                await self.deps.cancels.check_flag(ctx.tool_call_id)
                if cancel.reason == "shutdown":
                    raise _Abandon from exc
                if cancel.is_set() and spec.interruptible:
                    raise _Cancelled(cancel.reason or "user") from exc

    async def _attempt(
        self,
        adapter: ToolAdapter,
        spec: ToolSpec,
        args: dict[str, Any],
        ctx: ToolExecContext,
        cancel: CallCancelHandle,
    ) -> Any:
        remaining = ctx.remaining()
        if remaining <= 0:
            raise ToolFailure("TOOL_TIMEOUT", "Deadline reached.", details={"phase": "running"})
        task = asyncio.create_task(adapter.run(spec, args, ctx))
        watcher = asyncio.create_task(cancel.wait() if spec.interruptible else cancel.wait_shutdown())
        try:
            async with asyncio.timeout(remaining):
                done, _ = await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    return task.result()
                reason = watcher.result()
                if reason == "shutdown":
                    raise _Abandon
                await asyncio.wait({task}, timeout=self.config.cancel_grace_s)
                raise _Cancelled(reason)
        except TimeoutError as exc:
            raise ToolFailure(
                "TOOL_TIMEOUT", "Tool call timed out.", retryable=True, details={"phase": "running"}
            ) from exc
        finally:
            watcher.cancel()
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    # --- terminal paths --------------------------------------------------------------------
    async def _finish_early(
        self, row: ToolCallRecord, status: str, error: dict[str, Any], *, cancel_reason: str | None = None
    ) -> None:
        values: dict[str, Any] = {"error": error, "finished_at": utcnow()}
        if cancel_reason is not None:
            values["cancel_reason"] = cancel_reason
        final = await self.deps.calls.transition(
            row.tenant_id,
            row.id,
            to=status,
            allowed_from=["queued", "running"],
            values=values,
            attempt=row.attempt,
            hook=self.deps.terminal_hook,
        )
        if final is None:
            final = await self.deps.calls.get(row.tenant_id, row.id) or row
        else:
            await self._audit_executed(final, None, {}, [])
        await self._reply(final)

    async def _grant_invalid(self, msg: ToolMessage, row: ToolCallRecord | None, reason: str) -> bool:
        d = self.deps
        await d.audit.emit(
            msg.tenant_id or None,
            AuditEvent(
                action="tool.grant_invalid",
                actor=AuditActor(type="system", id="tool-executor"),
                target_type="tool_call",
                target_id=msg.tool_call_id,
                outcome="denied",
                reason_code="TOOL_GRANT_INVALID",
                request_id=msg.request_id or None,
                details={"reason": reason},
            ),
        )
        if row is None and msg.tenant_id:
            row = await d.calls.get(msg.tenant_id, msg.tool_call_id)
        if row is not None and not row.terminal and row.status != "pending_approval":
            await self._finish_early(
                row, "failed", _error("TOOL_GRANT_INVALID", "Execution grant is invalid.", reason=reason)
            )
        return True

    async def _record_breaker(self, spec: ToolSpec, row: ToolCallRecord) -> None:
        if row.status == "succeeded":
            await self.deps.breaker.record(tool_key(spec.name), ok=True)
        elif row.status == "failed" and row.error:
            error = ToolError.model_validate(row.error)
            await self.deps.breaker.record(tool_key(spec.name), ok=False, transient=error.code in TRANSIENT)

    async def _audit_executed(
        self, row: ToolCallRecord, spec: ToolSpec | None, extra: Mapping[str, Any], cache: list[str]
    ) -> None:
        details: dict[str, Any] = {
            "tool": row.tool_name,
            "version": row.tool_version,
            "args_hash": row.args_hash,
            "caller": row.caller_kind,
            "attempt": row.attempt,
            "status": row.status,
            "duration_ms": row.duration_ms,
        }
        if row.error:
            details["error_code"] = row.error.get("code")
        if cache:
            details["cache"] = cache[-1]
        if row.result_ref:
            details["result_ref"] = row.result_ref
        details.update(_safe_details(extra))
        await self.deps.audit.emit(
            row.tenant_id,
            AuditEvent(
                action="tool.executed",
                actor=AuditActor(type="agent" if row.caller_kind == "agent" else "user", id=row.user_id),
                target_type="tool_call",
                target_id=row.id,
                outcome="success" if row.status == "succeeded" else "failure",
                reason_code=(row.error or {}).get("code"),
                request_id=row.request_id,
                run_id=row.run_id,
                details=details,
            ),
        )

    async def _reply(self, row: ToolCallRecord) -> None:
        await self.deps.queue.publish_reply(row.id, {"tool_call_id": row.id, "status": row.status})
