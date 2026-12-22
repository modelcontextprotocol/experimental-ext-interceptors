# Copyright 2025 The MCP Interceptors Authors. All rights reserved.
# Use of this source code is governed by an Apache-2.0
# license that can be found in the LICENSE file.

"""Chain: an invoker-side helper of this SDK.

SEP-2624 defines how an invoker orders and applies interceptors, not a chain
type. This helper discovers interceptors from one or more MCP servers and runs
them with the SEP's execution model:

- Sending:   Mutate (sequential, by priority) -> Validate (parallel) -> Send
- Receiving: Validate (parallel) -> Mutate (sequential, by priority) -> Process

Per-entry invoker policy (`InterceptorOverrides`) can adjust `failOpen`,
`priorityHint`, `mode`, `timeoutMs`, and narrow (never widen) `hooks` without
touching the server-declared descriptor.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

import anyio
from pydantic import ValidationError

from mcp_ext_interceptors.client import InvokerTarget, invoke_interceptor, list_interceptors
from mcp_ext_interceptors.types import (
    TYPE_MUTATION,
    TYPE_VALIDATION,
    AnyInvokeResult,
    Hook,
    InterceptorInfo,
    InterceptorModel,
    InvocationContext,
    InvokeInterceptorParams,
    Mode,
    MutationResult,
    Phase,
    PriorityHint,
    Severity,
    TimeoutMs,
    ValidationResult,
    is_hook_subset,
    matches_hooks,
    resolve_priority,
)

logger = logging.getLogger(__name__)

Direction = Literal["sending", "receiving"]
ChainStatus = Literal["success", "validation_failed", "mutation_failed", "timeout"]

# Extra time for a server's own timeout error to arrive before the invoker gives up.
_TIMEOUT_GRACE_S = 1.0


class InterceptorOverrides(InterceptorModel):
    """Invoker-side policy overrides for one chain entry.

    Overrides take precedence over the server-declared descriptor. `hooks` may
    only narrow the declared hooks; widening is rejected when the entry is added.
    """

    fail_open: bool | None = None
    priority_hint: PriorityHint | None = None
    mode: Mode | None = None
    timeout_ms: TimeoutMs | None = None
    hooks: list[Hook] | None = None


@dataclass(kw_only=True)
class ChainEntry:
    """One interceptor in the chain and the server connection that hosts it."""

    interceptor: InterceptorInfo
    target: InvokerTarget
    overrides: InterceptorOverrides | None = None

    def effective_mode(self) -> str:
        if self.overrides is not None and self.overrides.mode is not None:
            return self.overrides.mode
        return self.interceptor.mode

    def effective_fail_open(self) -> bool:
        if self.overrides is not None and self.overrides.fail_open is not None:
            return self.overrides.fail_open
        return self.interceptor.fail_open

    def effective_priority(self, phase: Phase) -> int:
        if self.overrides is not None and self.overrides.priority_hint is not None:
            return resolve_priority(self.overrides.priority_hint, phase)
        return resolve_priority(self.interceptor.priority_hint, phase)

    def effective_hooks(self) -> list[Hook]:
        if self.overrides is not None and self.overrides.hooks is not None:
            return self.overrides.hooks
        return self.interceptor.hooks

    def effective_timeout_ms(self) -> float | None:
        if self.overrides is not None and self.overrides.timeout_ms is not None:
            return self.overrides.timeout_ms
        return None


@dataclass(kw_only=True)
class ChainExecutionParams:
    """Parameters for one chain execution."""

    event: str
    phase: Phase
    payload: Any
    direction: Direction
    """Which side of the trust boundary the caller is on.

    The SEP orders execution by direction, and the phase does not determine it:
    a client about to send a request is "sending", the server it goes to is
    "receiving".
    """
    interceptors: list[str] | None = None
    """Names to run. A name that is not in the chain, or has an unsupported type, raises `ValueError`."""
    config: dict[str, dict[str, Any]] | None = None
    timeout_ms: float | None = None
    context: InvocationContext | None = None

    def __post_init__(self) -> None:
        if self.phase not in get_args(Phase):
            raise ValueError(f"unknown phase {self.phase!r}")
        if self.direction not in get_args(Direction):
            raise ValueError(f"unknown direction {self.direction!r}")
        if self.timeout_ms is not None and not (self.timeout_ms > 0 and math.isfinite(self.timeout_ms)):
            raise ValueError("timeout_ms must be finite and greater than zero")


class ValidationSummary(InterceptorModel):
    errors: int = 0
    warnings: int = 0
    infos: int = 0


class AbortInfo(InterceptorModel):
    """Where the chain stopped.

    On a chain timeout, `interceptor` is the first one still running, or empty
    if none was.
    """

    interceptor: str
    reason: str
    type: Literal["validation", "mutation", "timeout"]


@dataclass(kw_only=True)
class ChainExecutionResult:
    """Aggregated outcome of one chain execution.

    `final_payload` is only set when `status` is "success"; on any abort the
    caller's original payload stands (mutations are atomic, all-or-none).
    `results` contains the results actually returned by interceptors; entries
    that crashed or timed out appear in `aborted_at`/logs instead.
    """

    status: ChainStatus
    event: str
    phase: Phase
    results: list[AnyInvokeResult] = field(default_factory=list)
    final_payload: Any = None
    validation_summary: ValidationSummary = field(default_factory=ValidationSummary)
    total_duration_ms: float = 0.0
    aborted_at: AbortInfo | None = None


_Sender = Callable[["ChainEntry", InvokeInterceptorParams], Awaitable[AnyInvokeResult]]

ExecutionHandler = Callable[["ChainEntry", InvokeInterceptorParams, _Sender], Awaitable[AnyInvokeResult]]
"""Wraps every `interceptor/invoke` RPC the chain makes (logging, overrides, stubs in tests)."""


class Chain:
    """Merges interceptors from multiple servers and executes them per the SEP.

    Selection, config and abort info use the interceptor name, so names must be
    unique across the servers in one chain.
    """

    def __init__(self, *, execution_handler: ExecutionHandler | None = None) -> None:
        self.entries: list[ChainEntry] = []
        self._execution_handler = execution_handler

    async def add_server(
        self,
        target: InvokerTarget,
        *,
        overrides: Mapping[str, InterceptorOverrides] | None = None,
    ) -> list[ChainEntry]:
        """Discover interceptors on `target` via `interceptors/list` and add them.

        Adds all of them or, if one is rejected, none.
        """
        listed = await list_interceptors(target)
        missing = set(overrides or {}) - {info.name for info in listed.interceptors}
        if missing:
            raise ValueError(f"overrides for interceptors the server does not have: {', '.join(sorted(missing))}")
        added = [
            ChainEntry(
                interceptor=info,
                target=target,
                overrides=overrides.get(info.name) if overrides else None,
            )
            for info in listed.interceptors
        ]
        self._add(added)
        return added

    def add_entry(self, entry: ChainEntry) -> None:
        """Add one entry, rejecting duplicate names and hook overrides that widen."""
        self._add([entry])

    def _add(self, entries: list[ChainEntry]) -> None:
        names = {entry.interceptor.name for entry in self.entries}
        for entry in entries:
            name = entry.interceptor.name
            if name in names:
                raise ValueError(f"interceptor {name!r} is already in the chain")
            names.add(name)
            overrides = entry.overrides
            if overrides is not None and overrides.hooks is not None:
                if not is_hook_subset(overrides.hooks, entry.interceptor.hooks):
                    raise ValueError(f"hook override for {name!r} widens the declared hooks; overrides may only narrow")
        self.entries.extend(entries)

    async def execute(self, params: ChainExecutionParams) -> ChainExecutionResult:
        """Execute the chain for one event/phase, enforcing the SEP execution model."""
        missing = {*(params.interceptors or []), *(params.config or {})} - {e.interceptor.name for e in self.entries}
        if missing:
            raise ValueError(f"interceptors not in the chain: {', '.join(sorted(missing))}")
        if params.interceptors is not None:
            for entry in self.entries:
                info = entry.interceptor
                if info.name in params.interceptors and info.type not in (TYPE_VALIDATION, TYPE_MUTATION):
                    raise ValueError(f"interceptor {info.name!r} has unsupported type {info.type!r}")

        start = time.monotonic()
        result = ChainExecutionResult(status="success", event=params.event, phase=params.phase)

        selected = [
            entry
            for entry in self.entries
            if (params.interceptors is None or entry.interceptor.name in params.interceptors)
            and matches_hooks(entry.effective_hooks(), params.event, params.phase)
        ]
        validators = [e for e in selected if e.interceptor.type == TYPE_VALIDATION]
        mutators = sorted(
            (e for e in selected if e.interceptor.type == TYPE_MUTATION),
            key=lambda e: (e.effective_priority(params.phase), e.interceptor.name),
        )
        for entry in selected:
            if entry.interceptor.type not in (TYPE_VALIDATION, TYPE_MUTATION):
                logger.warning(
                    "skipping interceptor %r with unsupported type %r", entry.interceptor.name, entry.interceptor.type
                )

        state = _ExecutionState(payload=params.payload)

        async def body() -> None:
            if params.direction == "receiving":
                await self._run_validators(validators, params, state, result)
                if result.aborted_at is None:
                    await self._run_mutators(mutators, params, state, result)
            else:
                await self._run_mutators(mutators, params, state, result)
                if result.aborted_at is None:
                    await self._run_validators(validators, params, state, result)

        if params.timeout_ms is not None:
            with anyio.move_on_after(params.timeout_ms / 1000) as scope:
                await body()
            # The deadline holds even if an invocation absorbed the cancellation,
            # or blocked the event loop so that it was never delivered.
            if scope.cancel_called or anyio.current_time() >= scope.deadline:
                reason = f"chain timeout of {params.timeout_ms}ms exceeded"
                if state.in_flight:
                    reason += f" while running {', '.join(state.in_flight)}"
                result.status = "timeout"
                result.aborted_at = AbortInfo(
                    interceptor=state.in_flight[0] if state.in_flight else "", reason=reason, type="timeout"
                )
        else:
            await body()

        if result.status == "success" and result.aborted_at is None:
            result.final_payload = state.payload
        result.total_duration_ms = (time.monotonic() - start) * 1000
        return result

    # -- Stages --------------------------------------------------------------

    async def _run_validators(
        self,
        validators: list[ChainEntry],
        params: ChainExecutionParams,
        state: _ExecutionState,
        result: ChainExecutionResult,
    ) -> None:
        if not validators:
            return
        outcomes: dict[int, AnyInvokeResult | Exception] = {}
        state.in_flight = [entry.interceptor.name for entry in validators]

        async def invoke_one(index: int, entry: ChainEntry) -> None:
            try:
                outcomes[index] = await self._invoke(entry, params, state.payload)
            except Exception as exc:  # recorded per fail-open policy; cancellation propagates
                outcomes[index] = exc
            state.in_flight.remove(entry.interceptor.name)

        try:
            async with anyio.create_task_group() as tg:
                for index, entry in enumerate(validators):
                    tg.start_soon(invoke_one, index, entry)
        finally:
            # In a finally so a chain timeout keeps the verdicts that did arrive.
            # In entry order so aborts are deterministic.
            for index, entry in enumerate(validators):
                if index in outcomes:
                    self._record_validation(entry, outcomes[index], result)

    def _record_validation(
        self, entry: ChainEntry, outcome: AnyInvokeResult | Exception, result: ChainExecutionResult
    ) -> None:
        audit = entry.effective_mode() == "audit"
        if not isinstance(outcome, ValidationResult):
            failure = _describe_failure(outcome, "validation")
            if audit or entry.effective_fail_open():
                _log_tolerated(entry, failure)
            else:
                self._abort(result, entry, f"validator failed: {failure}", "validation", "validation_failed")
            return

        result.results.append(outcome)
        severities = _severities(outcome)
        result.validation_summary.errors += severities.count("error")
        result.validation_summary.warnings += severities.count("warn")
        result.validation_summary.infos += severities.count("info")
        if not audit and "error" in severities:
            self._abort(result, entry, _blocking_reason(outcome), "validation", "validation_failed")

    async def _run_mutators(
        self,
        mutators: list[ChainEntry],
        params: ChainExecutionParams,
        state: _ExecutionState,
        result: ChainExecutionResult,
    ) -> None:
        for entry in mutators:
            if result.aborted_at is not None:
                return
            audit = entry.effective_mode() == "audit"
            state.in_flight = [entry.interceptor.name]
            outcome: AnyInvokeResult | Exception
            try:
                outcome = await self._invoke(entry, params, state.payload)
            except Exception as exc:  # recorded per fail-open policy; cancellation propagates
                outcome = exc
            # Cleared here (not in a finally) so a chain-timeout cancellation
            # still sees which mutator was in flight.
            state.in_flight = []

            if not isinstance(outcome, MutationResult):
                failure = _describe_failure(outcome, "mutation")
                if audit or entry.effective_fail_open():
                    _log_tolerated(entry, failure)
                    continue
                self._abort(result, entry, f"mutator failed: {failure}", "mutation", "mutation_failed")
                return

            result.results.append(outcome)
            # Audit mutators compute but never apply (shadow mutations).
            if not audit and outcome.modified:
                state.payload = outcome.payload

    # -- Plumbing ------------------------------------------------------------

    async def _invoke(self, entry: ChainEntry, params: ChainExecutionParams, payload: Any) -> AnyInvokeResult:
        invoke_params = InvokeInterceptorParams(
            name=entry.interceptor.name,
            event=params.event,
            phase=params.phase,
            payload=payload,
            config=(params.config or {}).get(entry.interceptor.name),
            timeout_ms=entry.effective_timeout_ms(),
            context=params.context,
        )
        if self._execution_handler is not None:
            return await self._execution_handler(entry, invoke_params, self._send)
        return await self._send(entry, invoke_params)

    @staticmethod
    async def _send(entry: ChainEntry, invoke_params: InvokeInterceptorParams) -> AnyInvokeResult:
        timeout_s = None if invoke_params.timeout_ms is None else invoke_params.timeout_ms / 1000

        async def call() -> AnyInvokeResult:
            return await invoke_interceptor(
                entry.target,
                name=invoke_params.name,
                event=invoke_params.event,
                phase=invoke_params.phase,
                payload=invoke_params.payload,
                config=invoke_params.config,
                timeout_ms=invoke_params.timeout_ms,
                context=invoke_params.context,
            )

        if timeout_s is None:
            return await call()
        # The server enforces timeoutMs too; this guards against servers that don't.
        response: AnyInvokeResult | None = None
        with anyio.move_on_after(timeout_s + _TIMEOUT_GRACE_S) as scope:
            response = await call()
        if response is None or anyio.current_time() >= scope.deadline:
            raise TimeoutError(f"no response to an invoke with timeoutMs {invoke_params.timeout_ms}")
        return response

    @staticmethod
    def _abort(
        result: ChainExecutionResult,
        entry: ChainEntry,
        reason: str,
        abort_type: Literal["validation", "mutation"],
        status: ChainStatus,
    ) -> None:
        if result.aborted_at is not None:
            return
        result.aborted_at = AbortInfo(interceptor=entry.interceptor.name, reason=reason, type=abort_type)
        result.status = status


def _severities(validation: ValidationResult) -> list[Severity]:
    """The severities a result reports. The verdict and the summary both use this.

    The SEP does not say which severity decides when they disagree (#51). Here
    any "error" blocks, and an invalid result with no severity counts as one.
    """
    severities = [message.severity for message in validation.messages or []]
    if validation.severity is not None and validation.severity not in severities:
        severities.append(validation.severity)
    if not severities and not validation.valid:
        severities.append("error")
    return severities


def _blocking_reason(validation: ValidationResult) -> str:
    messages = validation.messages or []
    errors = [message for message in messages if message.severity == "error"]
    return next((message.message for message in errors or messages), "validation failed")


def _describe_failure(outcome: object, expected: str) -> str:
    if isinstance(outcome, ValidationError):
        problems = [f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in outcome.errors()]
        return f"invalid {outcome.title}: {'; '.join(problems)}"
    if isinstance(outcome, Exception):
        return str(outcome) or type(outcome).__name__
    return f"expected a {expected} result, got {getattr(outcome, 'type', type(outcome).__name__)!r}"


def _log_tolerated(entry: ChainEntry, failure: str) -> None:
    """The SEP: `failOpen` decides if an audit-mode failure is an error or a warning."""
    level = logging.WARNING if entry.effective_fail_open() else logging.ERROR
    logger.log(level, "%s interceptor %r failed: %s", entry.interceptor.type, entry.interceptor.name, failure)


@dataclass
class _ExecutionState:
    payload: Any
    in_flight: list[str] = field(default_factory=list)
