# Copyright 2025 The MCP Interceptors Authors. All rights reserved.
# Use of this source code is governed by an Apache-2.0
# license that can be found in the LICENSE file.

"""Wire types and constants for MCP Interceptors (SEP-2624).

All models serialize camelCase on the wire and accept snake_case in Python,
matching the mcp-types conventions.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Annotated, Any, ClassVar, Final, Literal

import mcp.types as mcp_types
from pydantic import BaseModel, ConfigDict, Field, SerializationInfo, SerializerFunctionWrapHandler, model_serializer
from pydantic.alias_generators import to_camel

# JSON-RPC methods defined by the SEP. Note: list is plural, invoke is singular.
METHOD_LIST: Final = "interceptors/list"
METHOD_INVOKE: Final = "interceptor/invoke"

# Extension identifier used as the capability key under `capabilities.extensions`
# (SEP-2133 format).
EXTENSION_ID: Final = "io.modelcontextprotocol/interceptors"

# Interceptor types this SDK implements. The SEP also defines `sink`. The `type`
# fields below are open strings, so other types still parse.
TYPE_VALIDATION: Final = "validation"
TYPE_MUTATION: Final = "mutation"

# Lifecycle events defined by the SEP. The set is open: implementations may
# define additional `namespace/operation` events.
EVENT_TOOLS_LIST: Final = "tools/list"
EVENT_TOOLS_CALL: Final = "tools/call"
EVENT_PROMPTS_LIST: Final = "prompts/list"
EVENT_PROMPTS_GET: Final = "prompts/get"
EVENT_RESOURCES_LIST: Final = "resources/list"
EVENT_RESOURCES_READ: Final = "resources/read"
EVENT_RESOURCES_SUBSCRIBE: Final = "resources/subscribe"
EVENT_SAMPLING_CREATE_MESSAGE: Final = "sampling/createMessage"
EVENT_ELICITATION_CREATE: Final = "elicitation/create"
EVENT_ROOTS_LIST: Final = "roots/list"
EVENT_LLM_COMPLETION: Final = "llm/completion"
EVENT_WILDCARD: Final = "*"

# JSON-RPC error codes assigned by the SEP.
INTERCEPTOR_TIMEOUT: Final = -32000
INTERCEPTOR_VALIDATION_FAILED: Final = mcp_types.INVALID_PARAMS  # -32602
INTERCEPTOR_MUTATION_FAILED: Final = mcp_types.INTERNAL_ERROR  # -32603

Phase = Literal["request", "response"]
Mode = Literal["active", "audit"]
Severity = Literal["info", "warn", "error"]

# Peers may send either number form; this SDK sends whole milliseconds.
TimeoutMs = Annotated[int, Field(gt=0)] | Annotated[float, Field(gt=0, allow_inf_nan=False)]


class InterceptorModel(BaseModel):
    """Base class for all interceptor wire types: camelCase on the wire."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class _KeepNull(BaseModel):
    """Keeps a required field on the wire when its value is null.

    The MCP SDK serializes with `exclude_none`, which would drop it.
    """

    _nullable: ClassVar[str]

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler, info: SerializationInfo):  # type: ignore[no-untyped-def]
        # No return annotation: pydantic would use it as the JSON schema.
        data = handler(self)
        name = self._nullable
        wanted = name not in (info.exclude or ()) and (info.include is None or name in info.include)
        if info.exclude_none and wanted and getattr(self, name) is None:
            data[name] = None
        return data


class Hook(InterceptorModel):
    """One hook entry: a set of lifecycle events and a single phase.

    `phase` is an open string so that one unknown value does not fail a whole
    `interceptors/list` response. A hook with an unknown phase never matches.
    """

    events: list[str]
    phase: str


class PhasePriority(InterceptorModel):
    """Per-phase priority values; a missing phase falls back to the default 0."""

    request: int | None = None
    response: int | None = None


PriorityHint = int | PhasePriority


class Compat(InterceptorModel):
    """Protocol version compatibility range declared by an interceptor."""

    min_protocol: str
    max_protocol: str | None = None


class Principal(InterceptorModel):
    """Identity on whose behalf an interceptor invocation runs."""

    type: Literal["user", "service", "anonymous"]
    id: str | None = None
    claims: dict[str, Any] | None = None


class InvocationContext(InterceptorModel):
    """Optional context information passed along with an invocation."""

    principal: Principal | None = None
    trace_id: str | None = None
    span_id: str | None = None
    timestamp: str | None = None
    session_id: str | None = None


class InterceptorInfo(InterceptorModel):
    """The interceptor descriptor, as listed by `interceptors/list`.

    `mode` is an open string for the same reason as `Hook.phase`. Anything other
    than "audit" is treated as active, so an unknown mode still enforces.
    """

    name: str
    version: str | None = None
    description: str | None = None
    type: str
    hooks: list[Hook]
    mode: str = "active"
    fail_open: bool = False
    priority_hint: PriorityHint | None = None
    compat: Compat | None = None
    config_schema: dict[str, Any] | None = None


class ValidationMessage(InterceptorModel):
    message: str
    severity: Severity
    path: str | None = None


class ValidationSuggestion(_KeepNull, InterceptorModel):
    _nullable = "value"

    path: str
    value: Any


class _ResultCommon(InterceptorModel):
    # `interceptor` and `phase` are optional so handler authors can construct
    # results from the type-specific fields alone. The serving side stamps them,
    # and `invoke_interceptor` fills them in if a server leaves them out.
    interceptor: str | None = None
    phase: Phase | None = None
    duration_ms: int | float | None = None
    info: dict[str, Any] | None = None


class ValidationResult(_ResultCommon):
    """Result of a validation interceptor. Validators never modify the payload."""

    type: Literal["validation"] = "validation"
    valid: bool
    severity: Severity | None = None
    messages: list[ValidationMessage] | None = None
    suggestions: list[ValidationSuggestion] | None = None


class MutationResult(_KeepNull, _ResultCommon):
    """Result of a mutation interceptor: the (possibly) transformed payload."""

    _nullable = "payload"

    type: Literal["mutation"] = "mutation"
    modified: bool
    payload: Any


class UnknownInterceptorResult(_ResultCommon):
    """Fallback for invoke results whose `type` this SDK version does not know.

    Keeps the result union open: a server speaking a newer SEP revision with an
    additional interceptor type degrades to this instead of a validation error.
    """

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="allow")

    type: str


AnyInvokeResult = ValidationResult | MutationResult | UnknownInterceptorResult


def parse_invoke_result(raw: Mapping[str, Any]) -> AnyInvokeResult:
    """Parse a raw `interceptor/invoke` result body, tolerating unknown types.

    A mutation result must carry a `payload` when `modified` is true.
    """
    result_type = raw.get("type")
    if result_type == TYPE_VALIDATION:
        return ValidationResult.model_validate(raw)
    if result_type == TYPE_MUTATION:
        if raw.get("modified") is False:
            raw = {"payload": None, **raw}
        return MutationResult.model_validate(raw)
    return UnknownInterceptorResult.model_validate(raw)


class InterceptorsCapability(InterceptorModel):
    """Value advertised at `capabilities.extensions["io.modelcontextprotocol/interceptors"]`."""

    supported_events: list[str]


class ListInterceptorsParams(mcp_types.RequestParams):
    """Params for `interceptors/list`."""

    event: str | None = None


class ListInterceptorsResult(mcp_types.Result):
    """Result of `interceptors/list`."""

    interceptors: list[InterceptorInfo]


class InvokeInterceptorParams(_KeepNull, mcp_types.RequestParams):
    """Params for `interceptor/invoke`."""

    _nullable = "payload"

    name: str
    event: str
    phase: Phase
    payload: Any
    config: dict[str, Any] | None = None
    timeout_ms: TimeoutMs | None = None
    context: InvocationContext | None = None


def resolve_priority(hint: PriorityHint | None, phase: Phase) -> int:
    """Resolve the effective priority for a phase, per the SEP's resolvePriority."""
    if hint is None:
        return 0
    if isinstance(hint, int):
        return hint
    value = hint.request if phase == "request" else hint.response
    return 0 if value is None else value


def matches_hooks(hooks: Sequence[Hook], event: str, phase: str) -> bool:
    """Whether any hook entry covers the given event and phase.

    An event is covered by a literal match or by the `"*"` wildcard.
    """
    return any(hook.phase == phase and (event in hook.events or EVENT_WILDCARD in hook.events) for hook in hooks)


def hooks_contain_event(hooks: Sequence[Hook], event: str) -> bool:
    """Whether any hook entry (in either phase) covers the given event.

    Used for the `interceptors/list` event filter. Wildcard-hooked
    interceptors match every event filter.
    """
    return any(event in hook.events or EVENT_WILDCARD in hook.events for hook in hooks)


def is_hook_subset(narrow: Sequence[Hook], declared: Sequence[Hook]) -> bool:
    """Whether every event/phase pair in `narrow` is covered by `declared`.

    Chain-entry hook overrides may only narrow the declared hooks, never widen
    them. A wildcard in `narrow` is only covered by a wildcard in `declared`.
    """
    return all(matches_hooks(declared, event, hook.phase) for hook in narrow for event in hook.events)
