# SEP-2624 Conformance Notes — Python SDK

This maps the SEP's normative requirements to their implementation and lists differences from the sibling SDKs in this repo. The baseline is [`docs/sep.md`](../../../docs/sep.md).

## Wire protocol

| SEP clause | Implementation |
|---|---|
| Methods `interceptors/list` (plural) and `interceptor/invoke` (singular) | `types.METHOD_LIST`, `types.METHOD_INVOKE`; bound in `server.Interceptors.methods()` |
| `durationMs`, `timeoutMs` | Sent as whole milliseconds; either number form is accepted (#49) |
| Interceptor descriptor fields (`name`, `type`, `hooks`, `mode`, `failOpen`, `priorityHint`, `compat`, `configSchema`) | `types.InterceptorInfo`, camelCase on the wire via `InterceptorModel` |
| `priorityHint: number \| {request?, response?}` | `types.PriorityHint = int \| PhasePriority`; resolution in `types.resolve_priority` per the SEP's `resolvePriority` |
| Invoke result is the flat `ValidationResult` / `MutationResult` body | `server.Interceptors._handle_invoke` returns the flat model; field layout checked in `tests/test_server_extension.py::TestInvoke::test_wire_shape_is_flat` |
| Timeout error `-32000`, validation failure `-32602`, execution failure `-32603` | `types.INTERCEPTOR_TIMEOUT` / `INTERCEPTOR_VALIDATION_FAILED` / `INTERCEPTOR_MUTATION_FAILED`; raised in `_handle_invoke` |
| `timeoutMs` MUST cancel execution | `anyio.move_on_after` in `_handle_invoke` (server side; only a deadline expiry maps to `-32000`, a handler-raised `TimeoutError` is an execution failure). `chain.Chain._send` gives up one second after the deadline, for servers that don't enforce it; a result that arrives within that second is accepted. `timeoutMs` must be greater than zero |
| Capability `capabilities.extensions["io.modelcontextprotocol/interceptors"] = {supportedEvents}` | `Interceptors.settings()`; delivered by the mcp v2 extension mechanism |

## Execution model (chain)

| SEP clause | Implementation |
|---|---|
| Sending: Mutate → Validate; Receiving: Validate → Mutate | `chain.Chain.execute` orders stages by `direction`, which the caller must supply (#29) |
| Mutations sequential by priority, alphabetical tie-break | mutator sort key `(effective_priority(phase), name)` |
| Mutations atomic (all-or-none) | `final_payload` is only set on `status == "success"`; a mid-chain failure leaves the caller's original payload standing |
| Validations parallel; all complete before rejecting | `anyio.create_task_group` in `_run_validators`; outcomes recorded in entry order after the group completes |
| Only `severity: "error"` blocks; `warn`/`info` never block | `chain._severities`, used for both the verdict and the summary: an `error` in the top-level severity or in any message blocks even if `valid` is true, and an invalid result with no severity counts as an error (#51) |
| A result from an audit-mode interceptor never blocks; mutators in audit compute but don't apply | audit checks in `_record_validation` / `_run_mutators` (shadow mutations recorded in `results`, payload untouched) |
| `failOpen: true` lets a crashed/timed-out interceptor pass; default fail-closed | `effective_fail_open()` consulted on every error path |
| InterceptorOverrides checked before descriptor values; hooks may only narrow | `chain.InterceptorOverrides`, `ChainEntry.effective_*()`; widening rejected with `ValueError` in `Chain.add_entry` |

## Not implemented: sinks

The SEP defines a third type, `sink`. This SDK implements `validation` and `mutation`. The type fields are open strings, `types.parse_invoke_result` returns `UnknownInterceptorResult` for other types, and the chain logs a warning and skips those entries. Selecting one by name raises `ValueError`.

`mode` and `phase` in a descriptor are open strings too, so one unknown value does not fail the whole `interceptors/list` response. An unknown mode is treated as active, and a hook with an unknown phase never matches.

## Differences from sibling SDKs

- **Direction**: required here. Go treats a request as receiving. C# and TypeScript treat it as sending, and C# lets the caller choose (#29).
- **Blocking severity**: the SDKs do not share one rule (#51). The others only block when `valid` is false.
- **Invoke result shape**: this SDK returns the SEP's flat result body. The Go SDK nests it under `validation`/`mutation` keys in `InvokeResult` (wire.go).
- **`interceptors/list` event filter**: a `"*"`-hooked interceptor matches every event filter here; the Go SDK only matches `"*"` against a literal `"*"` filter.
- **No `"both"` phase value**: Go accepts `PhaseBoth`; here an interceptor on both phases declares two hook entries (pass `hooks=[...]` to the decorators).

## Flags for WG discussion

- **Missing fields in invoke results**: a result without `type` is rejected here. `invoke_interceptor` fills in a missing `interceptor` or `phase` from the request.
- **`-32602` overloaded for routing errors**: the SEP assigns `-32602` the specific meaning "Interceptor validation failed", with a `data.validationErrors[]` payload. This SDK never emits `-32602` for an actual validation *verdict* (a failing validator returns a normal `ValidationResult(valid=false)` body and the chain decides to abort); instead `_handle_invoke` reuses `-32602` for the routing/bad-request cases "interceptor not found" and "does not hook this event/phase", whose `data` is `{interceptor, event, phase}` — not `validationErrors`. A client that special-cases `-32602` to parse `validationErrors` would misread these. The SEP should either carve out a distinct code for not-found/hook-mismatch or acknowledge the raw JSON-RPC "invalid params" meaning alongside the interceptor-specific one.
- **`-32603` named after mutations but used generically**: the SEP labels `-32603` "Interceptor mutation failed", yet it is the natural catch-all when *any* interceptor's handler crashes or returns the wrong result type. This SDK keeps the SEP-aligned constant name (`INTERCEPTOR_MUTATION_FAILED`) and uses it for every interceptor type; the SEP could rename the assignment to "interceptor execution failed" to match how implementations use it.
- **Chain-level deadline is not communicated to servers**: `ChainExecutionParams.timeout_ms` is a deadline over the whole chain, enforced invoker-side; the per-invoke `timeoutMs` field is only sent when an `InterceptorOverrides.timeout_ms` sets it, so a server may keep executing after the invoker has already timed out. Propagating the deadline would mean sending each invoke the *remaining* budget (the full budget would overstate it for later entries), and a server-side breach of that value surfaces as that interceptor failing (routed through `failOpen` like any other error), not as the chain's `timeout` status. None of the SDKs in this repo propagate it today; the SEP could say whether `timeoutMs` is per-call only or also the vehicle for caller deadlines.
- **Error `data` keys**: the mutation-failure example uses `failedInterceptor`/`lastValidPayload`; the generic execution-failure example uses `interceptor`/`reason`. This SDK uses `interceptor`/`reason` for both. `reason` never carries exception text, which goes to the log.

## Test coverage

`uv run pytest` — wire-shape round-trips (`test_types.py`), server hosting incl. error codes, timeouts, and both protocol eras via `Client(mode=...)` parametrization (`test_server_extension.py`, `test_client.py`), and the full chain matrix — ordering, parallelism, blocking, audit, failOpen, atomicity, timeouts, overrides (`test_chain.py`).
