# Copyright 2025 The MCP Interceptors Authors. All rights reserved.
# Use of this source code is governed by an Apache-2.0
# license that can be found in the LICENSE file.

"""Server-side hosting of interceptors as an MCP extension (SEP-2624).

`Interceptors` is an mcp v2 `Extension`: pass it to `MCPServer(extensions=[...])`
and it serves `interceptors/list` and `interceptor/invoke` and advertises the
`io.modelcontextprotocol/interceptors` capability with the supported events.

Register every interceptor *before* constructing the `MCPServer`: the server
snapshots the capability settings at construction time. Interceptors added
later are still served by list/invoke but will not appear in `supportedEvents`.

On legacy-handshake connections (protocol 2025-11-25 and older), a server on
`mcp` before 2.4.0 drops the capability advertisement even though both methods keep working.
Clients should treat an absent capability as "unknown" and probe
`interceptors/list`.

A handler that raises is reported to the invoker without the exception text,
which goes to the log. Raise `MCPError` to choose what the invoker sees.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from typing import Any, get_args

import anyio
from mcp.server.context import ServerRequestContext
from mcp.server.extension import Extension, MethodBinding
from mcp.server.lowlevel.server import Server
from mcp.shared.exceptions import MCPError

from mcp_ext_interceptors.interceptor import (
    Invocation,
    Mutator,
    MutatorHandler,
    RegisteredInterceptor,
    Validator,
    ValidatorHandler,
    build_hooks,
)
from mcp_ext_interceptors.types import (
    EXTENSION_ID,
    INTERCEPTOR_MUTATION_FAILED,
    INTERCEPTOR_TIMEOUT,
    INTERCEPTOR_VALIDATION_FAILED,
    METHOD_INVOKE,
    METHOD_LIST,
    TYPE_MUTATION,
    TYPE_VALIDATION,
    Compat,
    Hook,
    InterceptorInfo,
    InvokeInterceptorParams,
    ListInterceptorsParams,
    ListInterceptorsResult,
    Mode,
    MutationResult,
    Phase,
    PriorityHint,
    ValidationResult,
    hooks_contain_event,
    matches_hooks,
)

logger = logging.getLogger(__name__)


class Interceptors(Extension):
    """Hosts registered interceptors on an MCP server.

    Usage::

        interceptors = Interceptors()

        @interceptors.validator("block-dangerous", events=["tools/call"], phase="request")
        async def check(inv: Invocation) -> ValidationResult:
            return ValidationResult(valid="rm -rf" not in str(inv.payload))

        server = MCPServer("demo", extensions=[interceptors])
    """

    identifier = EXTENSION_ID

    def __init__(self, interceptors: Sequence[RegisteredInterceptor] = ()) -> None:
        self._by_name: dict[str, RegisteredInterceptor] = {}
        for interceptor in interceptors:
            self.add(interceptor)

    def add(self, interceptor: RegisteredInterceptor) -> Interceptors:
        """Register an interceptor; returns self for chaining."""
        name = interceptor.info.name
        if name in self._by_name:
            raise ValueError(f"interceptor {name!r} is already registered")
        # These parse as open strings from a peer, but a typo here is a bug.
        if interceptor.info.mode not in get_args(Mode):
            raise ValueError(f"interceptor {name!r} has unknown mode {interceptor.info.mode!r}")
        for hook in interceptor.info.hooks:
            if hook.phase not in get_args(Phase):
                raise ValueError(f"interceptor {name!r} has unknown phase {hook.phase!r}")
        self._by_name[name] = interceptor
        return self

    def validator(
        self,
        name: str,
        *,
        events: Sequence[str] | None = None,
        phase: Phase | None = None,
        hooks: Sequence[Hook] | None = None,
        version: str | None = None,
        description: str | None = None,
        mode: Mode = "active",
        fail_open: bool = False,
        compat: Compat | None = None,
        config_schema: dict[str, Any] | None = None,
    ) -> Callable[[ValidatorHandler], ValidatorHandler]:
        """Decorator registering an async validator handler.

        Pass either `events` and `phase` (one hook entry) or explicit `hooks`.
        Validators have no `priority_hint`: the SEP ignores it for validation.
        """

        def decorator(fn: ValidatorHandler) -> ValidatorHandler:
            info = InterceptorInfo(
                name=name,
                version=version,
                description=description,
                type=TYPE_VALIDATION,
                hooks=build_hooks(events=events, phase=phase, hooks=hooks),
                mode=mode,
                fail_open=fail_open,
                compat=compat,
                config_schema=config_schema,
            )
            self.add(Validator(info=info, handler=fn))
            return fn

        return decorator

    def mutator(
        self,
        name: str,
        *,
        events: Sequence[str] | None = None,
        phase: Phase | None = None,
        hooks: Sequence[Hook] | None = None,
        version: str | None = None,
        description: str | None = None,
        mode: Mode = "active",
        fail_open: bool = False,
        priority_hint: PriorityHint | None = None,
        compat: Compat | None = None,
        config_schema: dict[str, Any] | None = None,
    ) -> Callable[[MutatorHandler], MutatorHandler]:
        """Decorator registering an async mutator handler."""

        def decorator(fn: MutatorHandler) -> MutatorHandler:
            info = InterceptorInfo(
                name=name,
                version=version,
                description=description,
                type=TYPE_MUTATION,
                hooks=build_hooks(events=events, phase=phase, hooks=hooks),
                mode=mode,
                fail_open=fail_open,
                priority_hint=priority_hint,
                compat=compat,
                config_schema=config_schema,
            )
            self.add(Mutator(info=info, handler=fn))
            return fn

        return decorator

    # -- Extension contract ------------------------------------------------

    def settings(self) -> dict[str, Any]:
        """Capability payload: the union of all hooked events."""
        events = {event for i in self._by_name.values() for hook in i.info.hooks for event in hook.events}
        return {"supportedEvents": sorted(events)}

    def methods(self) -> Sequence[MethodBinding]:
        return (
            MethodBinding(METHOD_LIST, ListInterceptorsParams, self._handle_list),
            MethodBinding(METHOD_INVOKE, InvokeInterceptorParams, self._handle_invoke),
        )

    def install_lowlevel(self, server: Server[Any]) -> None:
        """Escape hatch for lowlevel `Server` users not going through `MCPServer`."""
        for binding in self.methods():
            server.add_request_handler(binding.method, binding.params_type, binding.handler)
        server.extensions[EXTENSION_ID] = self.settings()

    # -- Method handlers ----------------------------------------------------

    async def _handle_list(
        self, ctx: ServerRequestContext[Any, Any], params: ListInterceptorsParams
    ) -> ListInterceptorsResult:
        infos = [i.info for i in self._by_name.values()]
        if params.event is not None:
            infos = [info for info in infos if hooks_contain_event(info.hooks, params.event)]
        return ListInterceptorsResult(interceptors=infos)

    async def _handle_invoke(
        self, ctx: ServerRequestContext[Any, Any], params: InvokeInterceptorParams
    ) -> ValidationResult | MutationResult:
        interceptor = self._by_name.get(params.name)
        if interceptor is None:
            raise MCPError(
                code=INTERCEPTOR_VALIDATION_FAILED,
                message=f"Interceptor {params.name!r} not found",
                data={"interceptor": params.name},
            )
        if not matches_hooks(interceptor.info.hooks, params.event, params.phase):
            raise MCPError(
                code=INTERCEPTOR_VALIDATION_FAILED,
                message=f"Interceptor {params.name!r} does not hook event {params.event!r} in phase {params.phase!r}",
                data={"interceptor": params.name, "event": params.event, "phase": params.phase},
            )

        invocation = Invocation(
            event=params.event,
            phase=params.phase,
            payload=params.payload,
            config=params.config,
            context=params.context,
        )
        start = time.monotonic()
        result: object = None
        error: Exception | None = None
        timeout_s = None if params.timeout_ms is None else params.timeout_ms / 1000
        with anyio.move_on_after(timeout_s) as scope:
            try:
                result = await interceptor.handler(invocation)
            except Exception as exc:
                error = exc
        # The deadline holds even if the handler absorbed the cancellation, or
        # blocked the event loop so that it was never delivered.
        if scope.cancel_called or anyio.current_time() >= scope.deadline:
            raise MCPError(
                code=INTERCEPTOR_TIMEOUT,
                message="Interceptor execution timeout",
                data={"interceptor": params.name, "timeoutMs": params.timeout_ms, "phase": params.phase},
            )
        if isinstance(error, MCPError):
            raise error
        if error is not None:
            # The SEP says to log detailed errors, not return them.
            logger.error("interceptor %r failed", params.name, exc_info=error)
            raise _execution_failed(params.name, "handler raised an exception")

        expected = ValidationResult if interceptor.info.type == TYPE_VALIDATION else MutationResult
        if not isinstance(result, expected):
            raise _execution_failed(params.name, f"handler returned {type(result).__name__}, not {expected.__name__}")

        duration_ms = round((time.monotonic() - start) * 1000)
        stamped = result.model_copy(
            update={"interceptor": params.name, "phase": params.phase, "duration_ms": duration_ms}
        )
        try:
            stamped.model_dump_json(by_alias=True)
        except Exception as exc:
            logger.error("interceptor %r returned a result that is not JSON", params.name, exc_info=exc)
            raise _execution_failed(params.name, "handler returned a result that is not JSON") from None
        return stamped


def _execution_failed(name: str, reason: str) -> MCPError:
    return MCPError(
        code=INTERCEPTOR_MUTATION_FAILED,
        message="Interceptor execution failed",
        data={"interceptor": name, "reason": reason},
    )
