from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

import aiohttp
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from agent_mcp_server import AgentMcpServer


class AgentMcpServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.token = "correct-token-6190"
        self.secret_file = Path(self.temp.name) / "mcp-token"
        self.secret_file.write_text(self.token + "\n", encoding="utf-8")
        self.calls: list[tuple[str, dict]] = []

        async def dispatcher(name: str, arguments: dict) -> object:
            self.calls.append((name, arguments))
            if name == "echo":
                return {"echo": arguments["value"]}
            if name == "text":
                return "plain text"
            return f"dispatched {name}"

        self.server = AgentMcpServer(
            ("127.0.0.1", 6190),
            self.secret_file,
            dispatcher,
            [
                {
                    "name": "echo",
                    "description": "Echo one value.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                        "required": ["value"],
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "text",
                    "description": "Return text.",
                    "inputSchema": {"type": "object", "properties": {}},
                },
            ],
        )
        await self.server.start()

    async def asyncTearDown(self) -> None:
        await self.server.stop()

    async def test_official_sdk_initialize_list_and_call(self) -> None:
        headers = {"Authorization": f"Bearer {self.token}"}
        async with httpx.AsyncClient(headers=headers, timeout=5) as http_client:
            async with streamable_http_client(
                self.server.url,
                http_client=http_client,
            ) as (read_stream, write_stream, _):
                async with ClientSession(read_stream, write_stream) as session:
                    initialized = await asyncio.wait_for(session.initialize(), timeout=5)
                    self.assertEqual(initialized.serverInfo.name, "astrbot-wechat-agent")

                    listed = await asyncio.wait_for(session.list_tools(), timeout=5)
                    self.assertEqual([tool.name for tool in listed.tools], ["echo", "text"])
                    self.assertEqual(
                        listed.tools[0].inputSchema["required"],
                        ["value"],
                    )

                    result = await asyncio.wait_for(
                        session.call_tool("echo", {"value": "你好"}),
                        timeout=5,
                    )
                    self.assertFalse(result.isError)
                    self.assertEqual(result.structuredContent, {"echo": "你好"})
                    self.assertEqual(self.calls[-1], ("echo", {"value": "你好"}))

                    text_result = await asyncio.wait_for(
                        session.call_tool("text", {}),
                        timeout=5,
                    )
                    self.assertEqual(text_result.content[0].text, "plain text")

                    unlisted = await asyncio.wait_for(
                        session.call_tool("unlisted", {}),
                        timeout=5,
                    )
                    self.assertEqual(unlisted.content[0].text, "dispatched unlisted")

    async def test_authentication_transport_security_and_sdk_methods(self) -> None:
        calls_before = len(self.calls)
        async with aiohttp.ClientSession() as client:
            missing = await client.post(
                self.server.url,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            self.assertEqual(missing.status, 401)
            self.assertNotIn(self.token, await missing.text())

            wrong = await client.post(
                self.server.url,
                headers={"Authorization": "Bearer wrong-token"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            self.assertEqual(wrong.status, 401)
            self.assertNotIn(self.token, await wrong.text())

            bad_origin = await client.post(
                self.server.url,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Origin": "https://example.com",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            self.assertEqual(bad_origin.status, 403)
            self.assertEqual(len(self.calls), calls_before)

            auth_headers = {
                "Authorization": f"Bearer {self.token}",
                "Accept": "text/event-stream",
            }
            get_response = await client.get(self.server.url, headers=auth_headers)
            self.assertEqual(get_response.status, 400)
            delete_response = await client.delete(
                self.server.url,
                headers={"Authorization": f"Bearer {self.token}"},
            )
            self.assertEqual(delete_response.status, 400)

        reader, writer = await asyncio.open_connection("127.0.0.1", 6190)
        request = (
            "POST /mcp HTTP/1.1\r\n"
            "Host: attacker.example:6190\r\n"
            f"Authorization: Bearer {self.token}\r\n"
            "Content-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\n"
            "Content-Length: 2\r\n"
            "Connection: close\r\n\r\n"
            "{}"
        ).encode("ascii")
        writer.write(request)
        await writer.drain()
        status_line = (await reader.readline()).decode("ascii")
        await reader.read()
        writer.close()
        await writer.wait_closed()
        self.assertIn(" 421 ", status_line)

        # Malformed Authorization headers must be rejected with 401.
        async with aiohttp.ClientSession() as client:
            for bad_auth in (
                f"Bearer {self.token} extra",
                f"Basic {self.token}",
                "Bearer ",
                "Bearer",
                f"Bearer\t{self.token}",
            ):
                resp = await client.post(
                    self.server.url,
                    headers={"Authorization": bad_auth},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                self.assertEqual(resp.status, 401, msg=f"header={bad_auth!r}")
                await resp.release()

        # Missing Host header on HTTP/1.1 is rejected with 400; empty Host reaches handler -> 421.
        reader2, writer2 = await asyncio.open_connection("127.0.0.1", 6190)
        no_host_req = (
            "POST /mcp HTTP/1.1\r\n"
            f"Authorization: Bearer {self.token}\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 2\r\n"
            "Connection: close\r\n\r\n"
            "{}"
        ).encode("ascii")
        writer2.write(no_host_req)
        await writer2.drain()
        status_line2 = (await reader2.readline()).decode("ascii")
        await reader2.read()
        writer2.close()
        await writer2.wait_closed()
        self.assertIn(" 400 ", status_line2)

        reader3, writer3 = await asyncio.open_connection("127.0.0.1", 6190)
        empty_host_req = (
            "POST /mcp HTTP/1.1\r\n"
            "Host: \r\n"
            f"Authorization: Bearer {self.token}\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 2\r\n"
            "Connection: close\r\n\r\n"
            "{}"
        ).encode("ascii")
        writer3.write(empty_host_req)
        await writer3.drain()
        status_line3 = (await reader3.readline()).decode("ascii")
        await reader3.read()
        writer3.close()
        await writer3.wait_closed()
        self.assertIn(" 421 ", status_line3)

    def test_lifecycle_and_reject_non_loopback_bind(self) -> None:
        self.assertTrue(self.server.running)
        with self.assertRaisesRegex(ValueError, "localhost"):
            AgentMcpServer(
                ("0.0.0.0", 6190),
                self.secret_file,
                lambda name, arguments: None,
                [],
            )


if __name__ == "__main__":
    unittest.main()
