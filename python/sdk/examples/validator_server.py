# Copyright 2025 The MCP Interceptors Authors. All rights reserved.
# Use of this source code is governed by an Apache-2.0
# license that can be found in the LICENSE file.

"""An interceptor server with a validator, and a client that checks calls to a tool server with it.

The validator guards `tools/call` requests and rejects payloads containing
dangerous shell patterns. Run with: `uv run python examples/validator_server.py`
"""

from typing import Any

import anyio
from mcp.client.client import Client
from mcp.server import MCPServer

from mcp_ext_interceptors import (
    Chain,
    ChainExecutionParams,
    Interceptors,
    Invocation,
    ValidationMessage,
    ValidationResult,
    read_interceptors_capability,
)

DANGEROUS_PATTERNS = ["rm -rf", "sudo", "DROP TABLE"]

interceptors = Interceptors()


@interceptors.validator(
    "block-dangerous-input",
    events=["tools/call"],
    phase="request",
    version="1.0.0",
    description="Rejects tool calls whose arguments contain dangerous shell patterns",
)
async def block_dangerous(inv: Invocation) -> ValidationResult:
    text = str(inv.payload)
    found = [pattern for pattern in DANGEROUS_PATTERNS if pattern in text]
    if found:
        return ValidationResult(
            valid=False,
            severity="error",
            messages=[
                ValidationMessage(message=f"dangerous pattern {pattern!r} detected", severity="error")
                for pattern in found
            ],
        )
    return ValidationResult(valid=True)


def build_tool_server() -> MCPServer:
    server = MCPServer("echo-tools")

    @server.tool()
    def echo(text: str) -> str:
        """Echo the input back."""
        return text

    return server


async def demo() -> None:
    interceptor_server = MCPServer("validator-example", extensions=[interceptors])
    async with Client(interceptor_server) as guard, Client(build_tool_server()) as tools:
        capability = read_interceptors_capability(guard.server_capabilities)
        print(f"advertised capability: {capability}")

        chain = Chain()
        await chain.add_server(guard)

        async def guarded_call(arguments: dict[str, Any]) -> None:
            outcome = await chain.execute(
                ChainExecutionParams(
                    event="tools/call",
                    phase="request",
                    direction="sending",
                    payload={"name": "echo", "arguments": arguments},
                )
            )
            if outcome.status != "success":
                print(f"BLOCKED: {outcome.aborted_at}")
                return
            # Send what the chain returned: a mutator may have changed it.
            result = await tools.call_tool(outcome.final_payload["name"], outcome.final_payload["arguments"])
            print(f"allowed -> {result.content[0].text}")  # type: ignore[union-attr]

        await guarded_call({"text": "hello world"})
        await guarded_call({"text": "please run rm -rf /"})


if __name__ == "__main__":
    anyio.run(demo)
