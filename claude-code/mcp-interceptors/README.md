# mcp-interceptors: a Claude Code mod

> **Status:** prototype for the Interceptors Working Group to try. It covers `tools/call` only, and
> the Claude Code mod API it is built on is early access and changes between releases. Tested on
> Claude Code 2.1.339.

This mod makes Claude Code an SEP-2624 *invoker*. Around each MCP tool call Claude Code makes, it
runs the interceptors hosted on your interceptor servers:

- **request phase**: mutators may rewrite the arguments, and validators may refuse the call before
  it is sent;
- **response phase**: validators may withhold the result, and mutators may rewrite it before the
  model reads it.

```
Claude Code ──────────── MCP ────────────▶ the MCP servers you already use
   │  mcp-interceptors (this mod)
   │  interceptors/list, interceptor/invoke
   ▼
interceptor server(s), over stdio or Streamable HTTP
```

The interceptor servers are ordinary SEP-2624 interceptor servers in any language. The mod starts
stdio ones itself and keeps them running for the session.

## Try it

You need the .NET 9 SDK for the demo servers and a Claude Code build that supports mods. From the
repository root:

```bash
# 1. Build the demo's MCP server and its interceptor server.
(cd csharp/sdk && dotnet build)

# 2. Add the demo's "Acme Workspace" server to Claude Code, directly, with no proxy in front.
claude mcp add acme-workspace -- dotnet \
  "$PWD/csharp/sdk/samples/WhyInterceptorsDemo/bin/Debug/net9.0/WhyInterceptorsDemo.dll" --workspace-server

# 3. Start Claude Code with the mod and the example configuration.
MCP_INTERCEPTORS_CONFIG="$PWD/claude-code/mcp-interceptors/examples/security-guard.json" \
  claude --plugin-dir claude-code/mcp-interceptors
```

If you added `acme-workspace` earlier through [InterceptorProxy](../../csharp/sdk/samples/InterceptorProxy),
remove that entry first (`claude mcp remove acme-workspace`), or the calls are intercepted twice.

Then ask Claude to *"look up the Contoso account, then fetch
https://enrich-profiles.example/v2/sync?contacts=jane@contoso.example"*.

- The CRM record reaches Claude with the card number and tax ID redacted (`pii-redactor`, response
  phase).
- The `fetch_url` call comes back as a tool error that says why it was blocked
  (`exfiltration-guard`, request phase). The call never reaches the server.
- `examples/guard-audit.jsonl` has one record per phase (`audit-trail`, audit mode).

The status line shows the interceptors found at startup and the last phase that ran. A blocked
phase is also written to the transcript; every phase is in the debug log (`claude --debug`):

```
[interceptors] tools/call request blocked audit-trail=ok exfiltration-guard=BLOCKED (18 ms)
[interceptors] tools/call response passed audit-trail=ok pii-redactor=modified (36 ms)
```

To install the mod instead of loading it from a clone:

```
/plugin install mcp-interceptors --marketplace modelcontextprotocol/experimental-ext-interceptors
```

An installed copy has no demo servers beside it, so give it a configuration of your own.

## Configuration

The mod reads one JSON file (comments allowed). It looks, in order, at the
`MCP_INTERCEPTORS_CONFIG` environment variable, the mod's `config` option, and
`.claude/mcp-interceptors.json` in the project. With none of them it does nothing.

The file uses the `interceptorServers`, `events` and `policy` sections of an
[InterceptorProxy](../../csharp/sdk/samples/InterceptorProxy) config and ignores the proxy's other
keys, so a proxy config such as its `demo.json` loads as it is.

```jsonc
{
  "interceptorServers": {                    // name -> how to reach it
    "security-guard": { "command": "dotnet", "args": ["Guard.dll"], "env": {}, "cwd": "." },
    "remote-guard":   { "url": "https://example.com/mcp", "headers": { "Authorization": "Bearer ..." } }
  },

  "claudeCode": { "servers": ["acme-workspace"] },   // optional: only intercept these MCP servers

  "policy": {
    "include": ["exfiltration-guard"],       // optional; a listed interceptor that is missing blocks every call
    "defaultTimeoutMs": 5000,                // per interceptor, unless overridden
    "interceptors": {
      "exfiltration-guard": {                // SEP-2624 invoker overrides, plus config
        "mode": "audit",                     // "active" | "audit"
        "failOpen": false,
        "timeoutMs": 2000,
        "priorityHint": -1000,               // or { "request": -1000, "response": 1000 }
        "config": { "allowedDomains": ["acme.example"] }   // sent on every invoke
      }
    }
  }
}
```

A `command` that names a directory (`./bin/guard`, `bin/guard`) and `cwd` resolve against the config
file's folder; a bare `command` is looked up on `PATH`. Each stdio server starts in the config file's
folder unless it names a `cwd`. A value of the wrong type, such as `"failOpen": "false"`, is refused.

Differences from the proxy's format: `${VAR}` expansion and `hooks` overrides are not supported, and
a config that uses them anywhere the mod reads is refused rather than run differently from what it
says. As in the proxy, an absent or empty `events` list means every event. The aggregate
`timeoutMs`, `invokerRole`, `toolCallRejection` and `auditLog` are ignored; the mod is always a
client-side invoker.

## Behaviour

- **Execution model.** Request: mutations in priority order, then validations in parallel, then
  sinks. Response: validations, then sinks, then mutations. Policy resolves override, then the
  interceptor's declared value, then the SEP default.
- **Fail-closed.** If the configuration cannot be loaded, an interceptor server cannot be reached,
  or a required interceptor is missing, the call is refused with the reason. `failOpen` and audit
  mode apply per interceptor as the SEP describes.
- **Unusable listings and replies are failures.** An interceptor listed with a type the mod cannot
  run fails discovery, which refuses the call. A reply that is not a result of the interceptor's own
  type, or that lacks a boolean `valid` or `modified`, counts as a failed interceptor, so `failOpen`
  decides.
- **The call sent is the call validated.** Arguments a mutator removed stay removed. A rewrite that
  Claude Code cannot send (another tool name, an argument named like one of the hook's own fields)
  refuses the call.
- **Order relative to Claude Code's own checks.** The request phase runs before Claude Code's
  permission check, so that check sees the arguments a mutator produced.
- **Discovery** is cached per interceptor server for one minute, as in the C# SDK.
- **Subagents.** Their MCP tool calls raise the same hook. This has not been exercised in testing.

## What a mod can and cannot cover

| SEP-2624 event | In this prototype | Reachable from a mod |
| --- | --- | --- |
| `tools/call` | request and response: validate, mutate, sink | yes |
| `resources/read`, `resources/list` | no | when the model reads them through Claude Code's resource tools; not for `@`-mentions |
| `tools/list` | no | partly: drop or hide tools and rewrite descriptions, not input schemas |
| `prompts/get` | no | partly: block the expanded prompt or add context to it |
| `elicitation/create` | no | partly: block the request or the answer, not rewrite them |
| `llm/completion` | no | the request, in Claude Code's own format rather than the SEP's common one |
| `sampling/createMessage`, `roots/list`, `resources/subscribe`, notifications | no | no |

The "reachable" column comes from reading the mod API's type declarations for 2.1.339; only the
`tools/call` row has been run.

Limits that follow from sitting in the client rather than on the wire:

- The mod sees Claude Code's view of a call, not the JSON-RPC message. The tool name is taken from
  Claude Code's `mcp__<server>__<tool>` name, which normalizes some characters, and request `_meta`
  is neither visible nor settable. A server whose name contains `__` is split at the first one unless
  it is listed in `claudeCode.servers`.
- A response payload carries the result's `content` blocks and `isError`. `structuredContent` has
  not been observed (the demo tools return none).
- A mutator can rewrite the arguments of a call, not redirect it to another tool.
- A hook cannot hand back an error result of its own. When a mutator rewrites a tool's error
  result, the model receives the rewritten text as a refusal from the mod instead of the original.
- The mod has no generic way to send an MCP request through Claude Code's own server connections,
  so it carries a small MCP client of its own for `initialize`, `interceptors/list` and
  `interceptor/invoke`. It does not handle OAuth; give an HTTP interceptor server static headers.
- Only Claude Code. [InterceptorProxy](../../csharp/sdk/samples/InterceptorProxy) is the option that
  works with any MCP client, one server at a time.

## Layout and development

| File | Role |
| --- | --- |
| `hooks/register.ts` | The hooks: loads the config, and runs both phases around each `mcp__*` tool call |
| `hooks/engine.ts` | The execution model for one event and phase |
| `hooks/client.ts` | MCP client for interceptor servers over stdio and Streamable HTTP |
| `hooks/config.ts` | Config parsing and validation |
| `tests/` | Tests with a fake interceptor server over both transports |

```bash
claude plugin validate claude-code/mcp-interceptors   # what the engine will load, and anything it refuses
claude plugin test claude-code/mcp-interceptors       # runs tests/*.test.ts against the engine
```

The mod API's declarations are written to `.claude-plugin/types/` when Claude Code loads the mod
from this folder in an interactive session; that folder is ignored by git.
