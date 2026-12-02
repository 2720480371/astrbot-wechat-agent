"""SSH-friendly stdio proxy; it never executes desktop operations itself."""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


async def main() -> None:
    secret = Path(os.environ.get("WECHAT_MCP_TOKEN_FILE", "/run/secrets/agent-mcp-token"))
    token = secret.read_text(encoding="utf-8").strip()
    async with httpx.AsyncClient(headers={"Authorization": "Bearer " + token}, timeout=180) as http:
        async with streamable_http_client("http://127.0.0.1:6190/mcp", http_client=http) as (read, write, _):
            async with ClientSession(read, write) as upstream:
                await upstream.initialize()
                server = Server("wechat-agent-ssh-proxy", version="0.6.0")

                @server.list_tools()
                async def list_tools():
                    return (await upstream.list_tools()).tools

                @server.call_tool()
                async def call_tool(name, arguments):
                    return await upstream.call_tool(name, arguments)

                async with stdio_server() as (stdin, stdout):
                    await server.run(stdin, stdout, server.create_initialization_options())


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(main())
