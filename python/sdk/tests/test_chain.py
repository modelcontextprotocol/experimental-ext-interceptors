# Copyright 2025 The MCP Interceptors Authors. All rights reserved.
# Use of this source code is governed by an Apache-2.0
# license that can be found in the LICENSE file.

"""Tests for the chain orchestrator's execution model."""

import logging
import time
from typing import Any

import anyio
import pytest
from mcp.client.client import Client
from mcp.server import MCPServer
from pydantic import ValidationError

from mcp_ext_interceptors.chain import (
    Chain,
    ChainEntry,
    ChainExecutionParams,
    ChainExecutionResult,
    InterceptorOverrides,
)
from mcp_ext_interceptors.interceptor import Invocation
from mcp_ext_interceptors.server import Interceptors
from mcp_ext_interceptors.types import (
    AnyInvokeResult,
    Hook,
    InterceptorInfo,
    InvokeInterceptorParams,
    MutationResult,
    PhasePriority,
    ValidationMessage,
    ValidationResult,
    parse_invoke_result,
)

pytestmark = pytest.mark.anyio


def appender(events: list[Any], name: str, payload: Any) -> Any:
    """Mutator payload transform that records execution order."""
    events.append(name)
    if isinstance(payload, list):
        return [*payload, name]
    return [name]


async def test_mutator_priority_and_tiebreak_across_servers() -> None:
    """Mutators from two servers merge into one chain sorted by priority, then name."""
    order: list[str] = []

    ext_a = Interceptors()
    ext_b = Interceptors()

    @ext_a.mutator("bravo", events=["tools/call"], phase="request")  # priority 0
    async def bravo(inv: Invocation) -> MutationResult:
        return MutationResult(modified=True, payload=appender(order, "bravo", inv.payload))

    @ext_a.mutator("early", events=["tools/call"], phase="request", priority_hint=-1000)
    async def early(inv: Invocation) -> MutationResult:
        return MutationResult(modified=True, payload=appender(order, "early", inv.payload))

    @ext_b.mutator("alpha", events=["tools/call"], phase="request")  # priority 0, ties with bravo
    async def alpha(inv: Invocation) -> MutationResult:
        return MutationResult(modified=True, payload=appender(order, "alpha", inv.payload))

    @ext_b.mutator("late", events=["tools/call"], phase="request", priority_hint=1000)
    async def late(inv: Invocation) -> MutationResult:
        return MutationResult(modified=True, payload=appender(order, "late", inv.payload))

    async with Client(MCPServer("a", extensions=[ext_a])) as client_a:
        async with Client(MCPServer("b", extensions=[ext_b])) as client_b:
            chain = Chain()
            await chain.add_server(client_a)
            await chain.add_server(client_b)
            result = await chain.execute(
                ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload=[])
            )

    assert result.status == "success"
    assert order == ["early", "alpha", "bravo", "late"]
    # The payload threaded through every mutator sequentially, across servers.
    assert result.final_payload == ["early", "alpha", "bravo", "late"]


async def test_phase_specific_priority() -> None:
    order: list[str] = []
    ext = Interceptors()

    @ext.mutator(
        "flipper",
        hooks=[Hook(events=["tools/call"], phase="request"), Hook(events=["tools/call"], phase="response")],
        priority_hint=PhasePriority(request=-1000, response=1000),
    )
    async def flipper(inv: Invocation) -> MutationResult:
        return MutationResult(modified=True, payload=appender(order, "flipper", inv.payload))

    @ext.mutator(
        "middle",
        hooks=[Hook(events=["tools/call"], phase="request"), Hook(events=["tools/call"], phase="response")],
    )
    async def middle(inv: Invocation) -> MutationResult:
        return MutationResult(modified=True, payload=appender(order, "middle", inv.payload))

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain()
        await chain.add_server(client)
        await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload=[])
        )
        request_order = list(order)
        order.clear()
        await chain.execute(ChainExecutionParams(event="tools/call", phase="response", direction="sending", payload=[]))
        response_order = list(order)

    assert request_order == ["flipper", "middle"]
    assert response_order == ["middle", "flipper"]


async def test_trust_boundary_ordering() -> None:
    """Receiving: validators before mutators. Sending: mutators first. The phase does not matter."""
    order: list[str] = []
    ext = Interceptors()

    both = [Hook(events=["*"], phase="request"), Hook(events=["*"], phase="response")]

    @ext.validator("val", hooks=both)
    async def val(inv: Invocation) -> ValidationResult:
        order.append("val")
        return ValidationResult(valid=True)

    @ext.mutator("mut", hooks=both)
    async def mut(inv: Invocation) -> MutationResult:
        order.append("mut")
        return MutationResult(modified=False, payload=inv.payload)

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain()
        await chain.add_server(client)

        await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={})
        )
        assert order == ["val", "mut"], "receiving: validate then mutate"

        order.clear()
        await chain.execute(ChainExecutionParams(event="tools/call", phase="response", direction="sending", payload={}))
        assert order == ["mut", "val"], "sending: mutate then validate"

        order.clear()
        await chain.execute(ChainExecutionParams(event="tools/call", phase="request", payload={}, direction="sending"))
        assert order == ["mut", "val"], "sending a request: mutate then validate"

    with pytest.raises(TypeError, match="direction"):
        ChainExecutionParams(event="tools/call", phase="request", payload={})  # type: ignore[call-arg]


async def test_validators_run_in_parallel() -> None:
    """Each validator waits for the other to start; only parallel execution passes."""
    ext = Interceptors()
    started_1 = anyio.Event()
    started_2 = anyio.Event()

    @ext.validator("v1", events=["tools/call"], phase="request")
    async def v1(inv: Invocation) -> ValidationResult:
        started_1.set()
        with anyio.fail_after(2):
            await started_2.wait()
        return ValidationResult(valid=True)

    @ext.validator("v2", events=["tools/call"], phase="request")
    async def v2(inv: Invocation) -> ValidationResult:
        started_2.set()
        with anyio.fail_after(2):
            await started_1.wait()
        return ValidationResult(valid=True)

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain()
        await chain.add_server(client)
        result = await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={})
        )

    assert result.status == "success"
    assert len(result.results) == 2


class TestBlocking:
    def build(self, severity: str | None, *, mode: str = "active") -> Interceptors:
        ext = Interceptors()

        @ext.validator("judge", events=["tools/call"], phase="request", mode=mode)  # type: ignore[arg-type]
        async def judge(inv: Invocation) -> ValidationResult:
            return ValidationResult(
                valid=False,
                severity=severity,  # type: ignore[arg-type]
                messages=[ValidationMessage(message="nope", severity=severity or "error")],  # type: ignore[arg-type]
            )

        self.mutator_calls = 0

        @ext.mutator("after", events=["tools/call"], phase="request")
        async def after(inv: Invocation) -> MutationResult:
            self.mutator_calls += 1
            return MutationResult(modified=True, payload="mutated")

        return ext

    async def run(self, ext: Interceptors) -> ChainExecutionResult:
        async with Client(MCPServer("s", extensions=[ext])) as client:
            chain = Chain()
            await chain.add_server(client)
            return await chain.execute(
                ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload="original")
            )

    async def test_error_blocks(self) -> None:
        result = await self.run(self.build("error"))
        assert result.status == "validation_failed"
        assert result.aborted_at is not None
        assert result.aborted_at.interceptor == "judge"
        assert result.aborted_at.reason == "nope"
        assert result.final_payload is None
        assert self.mutator_calls == 0, "mutators must not run after a blocking validation"
        assert result.validation_summary.errors == 1

    @pytest.mark.parametrize("severity", ["warn", "info"])
    async def test_warn_and_info_do_not_block(self, severity: str) -> None:
        result = await self.run(self.build(severity))
        assert result.status == "success"
        assert result.final_payload == "mutated"

    async def test_invalid_without_severity_fails_secure(self) -> None:
        ext = Interceptors()

        @ext.validator("judge", events=["tools/call"], phase="request")
        async def judge(inv: Invocation) -> ValidationResult:
            return ValidationResult(valid=False)

        async with Client(MCPServer("s", extensions=[ext])) as client:
            chain = Chain()
            await chain.add_server(client)
            result = await chain.execute(
                ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={})
            )
        assert result.status == "validation_failed"

    @pytest.mark.parametrize(
        ("valid", "severity", "messages", "blocks", "counts", "reason"),
        [
            (False, "error", [], True, (1, 0, 0), "validation failed"),
            (False, None, [("info", "fyi"), ("error", "bad")], True, (1, 0, 1), "bad"),
            (False, "warn", [("error", "bad")], True, (1, 1, 0), "bad"),
            (False, "error", [("warn", "hmm")], True, (1, 1, 0), "hmm"),
            (True, "error", [], True, (1, 0, 0), "validation failed"),
            (False, "warn", [("info", "fyi")], False, (0, 1, 1), None),
            (True, None, [("warn", "hmm")], False, (0, 1, 0), None),
            (True, None, [], False, (0, 0, 0), None),
        ],
    )
    async def test_verdict_summary_and_reason_agree(
        self,
        valid: bool,
        severity: Any,
        messages: list[tuple[Any, str]],
        blocks: bool,
        counts: tuple[int, int, int],
        reason: str | None,
    ) -> None:
        ext = Interceptors()

        @ext.validator("judge", events=["tools/call"], phase="request")
        async def judge(inv: Invocation) -> ValidationResult:
            return ValidationResult(
                valid=valid,
                severity=severity,
                messages=[ValidationMessage(severity=level, message=text) for level, text in messages],
            )

        result = await self.run(ext)
        assert result.status == ("validation_failed" if blocks else "success")
        summary = result.validation_summary
        assert (summary.errors, summary.warnings, summary.infos) == counts
        assert (result.aborted_at.reason if result.aborted_at else None) == reason

    async def test_audit_validator_never_blocks(self) -> None:
        result = await self.run(self.build("error", mode="audit"))
        assert result.status == "success"
        assert result.final_payload == "mutated"
        # Violations are still visible in the summary.
        assert result.validation_summary.errors == 1


async def test_audit_mutator_is_shadow() -> None:
    ext = Interceptors()

    @ext.mutator("shadow", events=["tools/call"], phase="request", mode="audit")
    async def shadow(inv: Invocation) -> MutationResult:
        return MutationResult(modified=True, payload="shadow-payload")

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain()
        await chain.add_server(client)
        result = await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload="original")
        )

    assert result.status == "success"
    assert result.final_payload == "original", "audit mutations are computed but never applied"
    assert len(result.results) == 1, "the shadow result is still recorded"


class TestFailOpen:
    @staticmethod
    def build(*, fail_open: bool) -> Interceptors:
        ext = Interceptors()

        @ext.validator("crasher", events=["tools/call"], phase="request", fail_open=fail_open)
        async def crasher(inv: Invocation) -> ValidationResult:
            raise RuntimeError("boom")

        return ext

    async def run(self, ext: Interceptors, **kwargs: Any) -> ChainExecutionResult:
        async with Client(MCPServer("s", extensions=[ext])) as client:
            chain = Chain()
            await chain.add_server(client, **kwargs)
            return await chain.execute(
                ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={})
            )

    async def test_fail_closed_blocks(self) -> None:
        result = await self.run(self.build(fail_open=False))
        assert result.status == "validation_failed"
        assert result.aborted_at is not None and result.aborted_at.interceptor == "crasher"

    async def test_fail_open_proceeds(self) -> None:
        result = await self.run(self.build(fail_open=True))
        assert result.status == "success"

    async def test_fail_open_override_unblocks(self) -> None:
        result = await self.run(
            self.build(fail_open=False),
            overrides={"crasher": InterceptorOverrides(fail_open=True)},
        )
        assert result.status == "success"


async def test_mutation_atomicity() -> None:
    """A failing mutator aborts the chain; earlier mutations are not exposed."""
    ext = Interceptors()

    @ext.mutator("first", events=["tools/call"], phase="request", priority_hint=-1)
    async def first(inv: Invocation) -> MutationResult:
        return MutationResult(modified=True, payload="half-done")

    @ext.mutator("second", events=["tools/call"], phase="request")
    async def second(inv: Invocation) -> MutationResult:
        raise RuntimeError("boom")

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain()
        await chain.add_server(client)
        result = await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload="original")
        )

    assert result.status == "mutation_failed"
    assert result.aborted_at is not None and result.aborted_at.interceptor == "second"
    assert result.final_payload is None, "all-or-none: partial mutations must not leak"


async def test_unmodified_mutator_keeps_payload() -> None:
    ext = Interceptors()

    @ext.mutator("noop", events=["tools/call"], phase="request")
    async def noop(inv: Invocation) -> MutationResult:
        return MutationResult(modified=False, payload=None)

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain()
        await chain.add_server(client)
        result = await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload="original")
        )

    assert result.status == "success"
    assert result.final_payload == "original"


async def test_chain_timeout() -> None:
    ext = Interceptors()

    @ext.mutator("slow", events=["tools/call"], phase="request")
    async def slow(inv: Invocation) -> MutationResult:
        await anyio.sleep(5)
        return MutationResult(modified=False, payload=inv.payload)

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain()
        await chain.add_server(client)
        result = await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={}, timeout_ms=200)
        )

    assert result.status == "timeout"
    assert result.aborted_at is not None
    assert result.aborted_at.type == "timeout"
    assert result.aborted_at.interceptor == "slow"
    assert result.final_payload is None


async def test_chain_timeout_keeps_completed_verdicts() -> None:
    ext = Interceptors()

    @ext.validator("fast", events=["tools/call"], phase="request")
    async def fast(inv: Invocation) -> ValidationResult:
        return ValidationResult(valid=True, severity="warn")

    @ext.validator("slow", events=["tools/call"], phase="request")
    async def slow(inv: Invocation) -> ValidationResult:
        await anyio.sleep(5)
        return ValidationResult(valid=True)

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain()
        await chain.add_server(client)
        result = await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={}, timeout_ms=200)
        )

    assert result.status == "timeout"
    assert [r.interceptor for r in result.results] == ["fast"]
    assert result.validation_summary.warnings == 1
    assert result.aborted_at is not None and result.aborted_at.interceptor == "slow"


async def test_chain_timeout_enforced_when_the_event_loop_is_blocked() -> None:
    ext = Interceptors()

    @ext.validator("blocker", events=["tools/call"], phase="request")
    async def blocker(inv: Invocation) -> ValidationResult:
        return ValidationResult(valid=True)

    async def blocking(entry: ChainEntry, params: InvokeInterceptorParams, send: Any) -> AnyInvokeResult:
        time.sleep(0.05)
        return ValidationResult(valid=True)

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain(execution_handler=blocking)
        await chain.add_server(client)
        result = await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={}, timeout_ms=5)
        )
    assert result.status == "timeout"


def test_timeouts_must_be_positive() -> None:
    with pytest.raises(ValueError, match="greater than zero"):
        ChainExecutionParams(event="tools/call", phase="request", direction="sending", payload={}, timeout_ms=0)
    for value in (-1, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            InterceptorOverrides(timeout_ms=value)
        with pytest.raises(ValueError, match="greater than zero"):
            ChainExecutionParams(event="tools/call", phase="request", direction="sending", payload={}, timeout_ms=value)


def test_unknown_direction_and_phase_rejected() -> None:
    with pytest.raises(ValueError, match="unknown phase 'Request'"):
        ChainExecutionParams(event="tools/call", phase="Request", payload={}, direction="sending")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unknown direction 'recieving'"):
        ChainExecutionParams(event="tools/call", phase="request", payload={}, direction="recieving")  # type: ignore[arg-type]


async def test_chain_timeout_not_blamed_on_fail_open_mutator() -> None:
    """A mutator that failed open is no longer in flight, so a chain timeout in a
    later stage must not name it in `abortedAt`."""
    ext = Interceptors()

    @ext.mutator("boom", events=["tools/call"], phase="request", fail_open=True)
    async def boom(inv: Invocation) -> MutationResult:
        raise RuntimeError("kaboom")

    @ext.validator("slow", events=["tools/call"], phase="request")
    async def slow(inv: Invocation) -> ValidationResult:
        await anyio.sleep(5)
        return ValidationResult(valid=True)

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain()
        await chain.add_server(client)
        # Sending direction: the fail-open mutator runs (and fails) before the
        # slow validator stage where the chain timeout fires.
        result = await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", payload={}, direction="sending", timeout_ms=200)
        )

    assert result.status == "timeout"
    assert result.aborted_at is not None
    assert result.aborted_at.type == "timeout"
    assert result.aborted_at.interceptor == "slow"
    assert "boom" not in result.aborted_at.reason


async def test_chain_timeout_enforced_when_cancellation_swallowed() -> None:
    """The chain deadline is enforced even if an invocation absorbs the
    cancellation and completes normally: cancel_called fires on expiry."""
    ext = Interceptors()

    @ext.mutator("stubborn", events=["tools/call"], phase="request")
    async def stubborn(inv: Invocation) -> MutationResult:
        return MutationResult(modified=False, payload=inv.payload)

    async def swallowing(entry: ChainEntry, params: InvokeInterceptorParams, send: Any) -> AnyInvokeResult:
        try:
            await anyio.sleep(5)
        except BaseException:  # deliberately absorbs the chain's cancellation
            pass
        return MutationResult(modified=False, payload=params.payload)

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain(execution_handler=swallowing)
        await chain.add_server(client)
        result = await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={}, timeout_ms=200)
        )

    assert result.status == "timeout"
    assert result.aborted_at is not None
    assert result.aborted_at.type == "timeout"


async def test_per_entry_timeout_override() -> None:
    ext = Interceptors()

    @ext.validator("slow", events=["tools/call"], phase="request")
    async def slow(inv: Invocation) -> ValidationResult:
        await anyio.sleep(5)
        return ValidationResult(valid=True)

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain()
        await chain.add_server(client, overrides={"slow": InterceptorOverrides(timeout_ms=100)})
        result = await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={})
        )

    assert result.status == "validation_failed"
    assert result.aborted_at is not None and result.aborted_at.interceptor == "slow"
    assert "Interceptor execution timeout" in result.aborted_at.reason, "the server's own error is reported"


async def test_invoker_gives_up_on_a_server_that_ignores_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    async def hang(*args: Any, **kwargs: Any) -> Any:
        await anyio.sleep(5)

    monkeypatch.setattr("mcp_ext_interceptors.chain.invoke_interceptor", hang)
    monkeypatch.setattr("mcp_ext_interceptors.chain._TIMEOUT_GRACE_S", 0.02)
    chain = Chain()
    info = InterceptorInfo(name="hung", type="validation", hooks=[Hook(events=["*"], phase="request")])
    chain.add_entry(
        ChainEntry(interceptor=info, target=None, overrides=InterceptorOverrides(timeout_ms=20))  # type: ignore[arg-type]
    )
    result = await chain.execute(
        ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={})
    )
    assert result.status == "validation_failed"
    assert result.aborted_at is not None
    assert result.aborted_at.reason == "validator failed: no response to an invoke with timeoutMs 20"


async def test_late_response_rejected_when_the_event_loop_was_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    async def late(*args: Any, **kwargs: Any) -> AnyInvokeResult:
        time.sleep(0.1)
        return ValidationResult(valid=True)

    monkeypatch.setattr("mcp_ext_interceptors.chain.invoke_interceptor", late)
    monkeypatch.setattr("mcp_ext_interceptors.chain._TIMEOUT_GRACE_S", 0.02)
    chain = Chain()
    info = InterceptorInfo(name="late", type="validation", hooks=[Hook(events=["*"], phase="request")])
    chain.add_entry(
        ChainEntry(interceptor=info, target=None, overrides=InterceptorOverrides(timeout_ms=20))  # type: ignore[arg-type]
    )
    result = await chain.execute(
        ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={})
    )
    assert result.status == "validation_failed"


@pytest.mark.parametrize("returned", [None, {"valid": True}])
@pytest.mark.parametrize("fail_open", [True, False])
@pytest.mark.parametrize("type_", ["validation", "mutation"])
async def test_execution_handler_returning_no_result_model(type_: str, fail_open: bool, returned: Any) -> None:
    async def odd(entry: ChainEntry, params: InvokeInterceptorParams, send: Any) -> AnyInvokeResult:
        return returned  # type: ignore[no-any-return]

    chain = Chain(execution_handler=odd)
    info = InterceptorInfo(name="x", type=type_, fail_open=fail_open, hooks=[Hook(events=["*"], phase="request")])
    chain.add_entry(ChainEntry(interceptor=info, target=None))  # type: ignore[arg-type]
    result = await chain.execute(
        ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={})
    )
    assert result.status == ("success" if fail_open else f"{type_}_failed")


async def test_modified_without_payload_is_a_mutation_failure() -> None:
    async def send_raw(entry: ChainEntry, params: InvokeInterceptorParams, send: Any) -> AnyInvokeResult:
        return parse_invoke_result({"type": "mutation", "interceptor": "m", "phase": "request", "modified": True})

    chain = Chain(execution_handler=send_raw)
    info = InterceptorInfo(name="m", type="mutation", hooks=[Hook(events=["*"], phase="request")])
    chain.add_entry(ChainEntry(interceptor=info, target=None))  # type: ignore[arg-type]
    result = await chain.execute(
        ChainExecutionParams(event="tools/call", phase="request", direction="sending", payload="original")
    )
    assert result.status == "mutation_failed"
    assert result.aborted_at is not None
    assert result.aborted_at.reason == "mutator failed: invalid MutationResult: payload: Field required"


@pytest.mark.parametrize(("fail_open", "level"), [(True, logging.WARNING), (False, logging.ERROR)])
async def test_fail_open_sets_the_log_level_of_audit_failures(
    fail_open: bool, level: int, caplog: pytest.LogCaptureFixture
) -> None:
    ext = Interceptors()

    @ext.validator("crasher", events=["tools/call"], phase="request", mode="audit", fail_open=fail_open)
    async def crasher(inv: Invocation) -> ValidationResult:
        raise RuntimeError("boom")

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain()
        await chain.add_server(client)
        result = await chain.execute(
            ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={})
        )
    assert result.status == "success"
    assert [r.levelno for r in caplog.records if r.name == "mcp_ext_interceptors.chain"] == [level]


async def test_unknown_mode_from_a_server_still_enforces() -> None:
    async def reject(entry: ChainEntry, params: InvokeInterceptorParams, send: Any) -> AnyInvokeResult:
        return ValidationResult(valid=False, severity="error")

    chain = Chain(execution_handler=reject)
    info = InterceptorInfo.model_validate(
        {
            "name": "v",
            "type": "validation",
            "mode": "enforce",
            "hooks": [{"events": ["*"], "phase": "later"}, {"events": ["*"], "phase": "request"}],
        }
    )
    chain.add_entry(ChainEntry(interceptor=info, target=None))  # type: ignore[arg-type]
    result = await chain.execute(
        ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={})
    )
    assert result.status == "validation_failed"


class TestNames:
    @staticmethod
    def build(*names: str) -> MCPServer:
        ext = Interceptors()

        async def ok(inv: Invocation) -> ValidationResult:
            return ValidationResult(valid=True)

        for name in names:
            ext.validator(name, events=["tools/call"], phase="request")(ok)
        return MCPServer("s", extensions=[ext])

    async def test_duplicate_name_across_servers_rejected_and_nothing_added(self) -> None:
        async with Client(self.build("policy")) as a, Client(self.build("other", "policy")) as b:
            chain = Chain()
            await chain.add_server(a)
            with pytest.raises(ValueError, match="'policy' is already in the chain"):
                await chain.add_server(b)
            assert [e.interceptor.name for e in chain.entries] == ["policy"]

    async def test_rejected_override_adds_nothing(self) -> None:
        widened = InterceptorOverrides(hooks=[Hook(events=["*"], phase="request")])
        async with Client(self.build("first", "second")) as client:
            chain = Chain()
            with pytest.raises(ValueError, match="widens"):
                await chain.add_server(client, overrides={"second": widened})
            assert chain.entries == []

    async def test_unsupported_type_is_skipped_unless_selected(self) -> None:
        chain = Chain()
        info = InterceptorInfo(name="log", type="sink", hooks=[Hook(events=["*"], phase="request")])
        chain.add_entry(ChainEntry(interceptor=info, target=None))  # type: ignore[arg-type]
        params = ChainExecutionParams(event="tools/call", phase="request", direction="sending", payload="original")
        result = await chain.execute(params)
        assert result.status == "success" and result.final_payload == "original"
        params.interceptors = ["log"]
        with pytest.raises(ValueError, match="unsupported type 'sink'"):
            await chain.execute(params)

    async def test_unknown_name_in_overrides_or_config_raises(self) -> None:
        async with Client(self.build("policy")) as client:
            chain = Chain()
            with pytest.raises(ValueError, match="does not have: polcy"):
                await chain.add_server(client, overrides={"polcy": InterceptorOverrides(mode="active")})
            assert chain.entries == []
            await chain.add_server(client)
            params = ChainExecutionParams(
                event="tools/call", phase="request", direction="receiving", payload={}, config={"polcy": {}}
            )
            with pytest.raises(ValueError, match="not in the chain: polcy"):
                await chain.execute(params)

    async def test_selecting_an_unknown_name_raises(self) -> None:
        async with Client(self.build("policy")) as client:
            chain = Chain()
            await chain.add_server(client)
            with pytest.raises(ValueError, match="not in the chain: polcy"):
                await chain.execute(
                    ChainExecutionParams(
                        event="tools/call",
                        phase="request",
                        direction="receiving",
                        payload={},
                        interceptors=["policy", "polcy"],
                    )
                )


class TestOverrides:
    async def test_priority_override_reorders(self) -> None:
        order: list[str] = []
        ext = Interceptors()

        @ext.mutator("a", events=["tools/call"], phase="request", priority_hint=-100)
        async def a(inv: Invocation) -> MutationResult:
            return MutationResult(modified=True, payload=appender(order, "a", inv.payload))

        @ext.mutator("b", events=["tools/call"], phase="request", priority_hint=100)
        async def b(inv: Invocation) -> MutationResult:
            return MutationResult(modified=True, payload=appender(order, "b", inv.payload))

        async with Client(MCPServer("s", extensions=[ext])) as client:
            chain = Chain()
            await chain.add_server(client, overrides={"b": InterceptorOverrides(priority_hint=-200)})
            await chain.execute(
                ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload=[])
            )

        assert order == ["b", "a"]

    async def test_mode_override_promotes_audit_to_active(self) -> None:
        ext = Interceptors()

        @ext.validator("auditor", events=["tools/call"], phase="request", mode="audit")
        async def auditor(inv: Invocation) -> ValidationResult:
            return ValidationResult(valid=False, severity="error")

        async with Client(MCPServer("s", extensions=[ext])) as client:
            chain = Chain()
            await chain.add_server(client, overrides={"auditor": InterceptorOverrides(mode="active")})
            result = await chain.execute(
                ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={})
            )

        assert result.status == "validation_failed"

    async def test_hook_narrowing_filters_entry(self) -> None:
        ext = Interceptors()

        @ext.validator("wide", events=["tools/call", "prompts/get"], phase="request")
        async def wide(inv: Invocation) -> ValidationResult:
            return ValidationResult(valid=False, severity="error")

        narrowed = InterceptorOverrides(hooks=[Hook(events=["prompts/get"], phase="request")])
        async with Client(MCPServer("s", extensions=[ext])) as client:
            chain = Chain()
            await chain.add_server(client, overrides={"wide": narrowed})
            skipped = await chain.execute(
                ChainExecutionParams(event="tools/call", phase="request", direction="receiving", payload={})
            )
            still_hooked = await chain.execute(
                ChainExecutionParams(event="prompts/get", phase="request", direction="receiving", payload={})
            )

        assert skipped.status == "success", "narrowed hooks exclude tools/call"
        assert still_hooked.status == "validation_failed"

    async def test_hook_widening_rejected(self) -> None:
        info = InterceptorInfo(name="narrow", type="validation", hooks=[Hook(events=["tools/call"], phase="request")])
        widened = InterceptorOverrides(hooks=[Hook(events=["tools/call", "resources/read"], phase="request")])
        chain = Chain()
        with pytest.raises(ValueError, match="widens"):
            chain.add_entry(ChainEntry(interceptor=info, target=None, overrides=widened))  # type: ignore[arg-type]


async def test_name_filter_and_config_delivery() -> None:
    seen_config: dict[str, Any] = {}
    ext = Interceptors()

    @ext.validator("checked", events=["tools/call"], phase="request")
    async def checked(inv: Invocation) -> ValidationResult:
        seen_config["checked"] = inv.config
        return ValidationResult(valid=True)

    @ext.validator("excluded", events=["tools/call"], phase="request")
    async def excluded(inv: Invocation) -> ValidationResult:
        seen_config["excluded"] = inv.config
        return ValidationResult(valid=True)

    async with Client(MCPServer("s", extensions=[ext])) as client:
        chain = Chain()
        await chain.add_server(client)
        result = await chain.execute(
            ChainExecutionParams(
                event="tools/call",
                phase="request",
                direction="receiving",
                payload={},
                interceptors=["checked"],
                config={"checked": {"strict": True}},
            )
        )

    assert result.status == "success"
    assert len(result.results) == 1
    assert seen_config == {"checked": {"strict": True}}
