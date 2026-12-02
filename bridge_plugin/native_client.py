"""Authenticated by the shared private directory, not an exposed TCP port."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path


class NativeSendUnavailable(RuntimeError):
    """Native executor send error preserving whether task was dispatched."""

    def __init__(self, message: str, *, dispatched: bool = False, error: str = "NativeSendError") -> None:
        super().__init__(message)
        self.dispatched = bool(dispatched)
        self.error = error


class NativeClient:
    def __init__(self, socket: Path):
        self.socket = socket

    async def query(self, method: str, **arguments) -> dict | list:
        if method in {"contacts", "sessions", "moments", "sns_errors"}:
            arguments.setdefault("target", "*")
        async with asyncio.timeout(15):
            reader, writer = await asyncio.open_unix_connection(str(self.socket), limit=8*1024*1024)
            try:
                writer.write(json.dumps({"method": method, **arguments}, ensure_ascii=False).encode()+b"\n")
                await writer.drain()
                response = json.loads(await reader.readline())
                if response.get("ok") is not True:
                    raise RuntimeError("NativeDataUnavailable: " + str(response.get("error", "InvalidResponse")))
                result = response["result"]
                if isinstance(result, dict) and "resolve" in result:
                    result.setdefault("display_name", result["resolve"]["display_name"])
                return result
            finally:
                writer.close()
                await writer.wait_closed()

    async def send_text(self, target: str, text: str) -> dict:
        async with asyncio.timeout(15):
            reader, writer = await asyncio.open_unix_connection(str(self.socket), limit=8*1024*1024)
            try:
                writer.write(
                    json.dumps(
                        {"method": "send_text", "target": target, "text": text},
                        ensure_ascii=False,
                    ).encode()
                    + b"\n"
                )
                await writer.drain()
                response = json.loads(await reader.readline())
                if response.get("ok") is not True:
                    error = str(response.get("error", "NativeSendUnavailable"))
                    detail = str(response.get("detail") or error)
                    raise NativeSendUnavailable(
                        f"{error}: {detail}",
                        dispatched=bool(response.get("dispatched", False)),
                        error=error,
                    )
                result = response["result"]
                if not isinstance(result, dict):
                    raise NativeSendUnavailable("无效的原生发送回执", dispatched=True)
                return result
            finally:
                writer.close()
                await writer.wait_closed()

    async def sns_errors(self, *, target: str = "*", limit: int = 100) -> dict:
        return await self.query("sns_errors", target=target, limit=limit)

    async def controls(
        self,
        *,
        window_rect: tuple[int, int, int, int],
        main_window_rect: tuple[int, int, int, int],
        application_pid: int | None = None,
    ) -> dict:
        arguments = {
            "window_rect": list(window_rect),
            "main_window_rect": list(main_window_rect),
        }
        if application_pid is not None:
            arguments["application_pid"] = application_pid
        return await self.query("controls", **arguments)

