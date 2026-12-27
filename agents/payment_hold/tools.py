"""Tools through MCP Gateway, as this agent's own identity.

The agent never talks to an MCP server directly: MCP Gateway authenticates it (Entra app-only
token of its managed identity), checks its grants and audits the call. No caller credential is
involved; only W3C trace context is passed on.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from payment_hold.analyst import CallTool, ConnectTools, ToolResult

# Tool names as MCP Gateway publishes them (<server alias>.<tool>).
GATEWAY_TOOLS = {
    "get_payment": "minibank-mcp-l2.get_payment",
    "get_hold_policy": "minibank-policy-mcp.get_hold_policy",
}

TokenProvider = Callable[[], Awaitable[str]]


def token_provider(scope: str, client_id: str | None) -> TokenProvider:
    """Tokens of the managed identity (``client_id``), or of the developer when it is None.
    azure-identity caches them; its sync client runs in a thread (no aiohttp needed)."""
    from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

    credential = (
        ManagedIdentityCredential(client_id=client_id) if client_id else DefaultAzureCredential()
    )

    async def get() -> str:
        return (await asyncio.to_thread(credential.get_token, scope)).token

    return get


def tool_caller(client: Client, names: Mapping[str, str] = GATEWAY_TOOLS) -> CallTool:
    async def call(name: str, arguments: dict[str, str]) -> ToolResult:
        args: dict[str, Any] = dict(arguments)
        try:
            result = await client.call_tool(names[name], args)
        except MCPError as exc:
            # Denied, unknown tool, upstream down: not the same as "no such payment".
            raise RuntimeError("MCP Gateway refused or failed the tool call") from exc
        data = result.structured_content
        return ToolResult(data if isinstance(data, dict) and not result.is_error else None)

    return call


# One reply of MCP Gateway: it may have to start from zero first (about 50 s in the lab).
REPLY_SECONDS = 100.0


def mcp_gateway_tools(
    url: str, token: TokenProvider, timeout: float = REPLY_SECONDS
) -> ConnectTools:
    @asynccontextmanager
    async def connect(trace_headers: dict[str, str]) -> AsyncIterator[CallTool]:
        headers = {**trace_headers, "Authorization": f"Bearer {await token()}"}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=timeout) as http,
            Client(streamable_http_client(url, http_client=http)) as client,
        ):
            yield tool_caller(client)

    return connect
