from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import At, Plain
from astrbot.api.platform import AstrBotMessage, PlatformMetadata

if __package__:
    from .send_queue import PRIORITY_NORMAL, SendQueue
else:
    from send_queue import PRIORITY_NORMAL, SendQueue


_FENCE_LINE_RE = re.compile(r"^\s*```[A-Za-z0-9_+-]*\s*$")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*$")
_LIST_PREFIX_RE = re.compile(r"^(\s*)[-*]\s+(.*)$")
_MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_STAR_RE = re.compile(r"\*\*([^*\n]+?)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__([^_\n]+?)__(?!\w)")
_STARTS_WITH_EMOJI_OR_BULLET_RE = re.compile(
    r"^[\u2022\u25cf\u25aa\u25ab\u2600-\u27bf\U0001f300-\U0001faff]"
)
_STREAM_SENTENCE_END_RE = re.compile(r"[。！？!?]+[”’」』）】\]\"']*")
_STREAM_HARD_FLUSH_CHARS = 360


def _find_boundary_above_min(text: str, sep: str, min_trimmed: int) -> int | None:
    start = 0
    while True:
        idx = text.find(sep, start)
        if idx < 0:
            return None
        cut = idx + len(sep)
        if len(text[:idx].strip()) >= min_trimmed:
            return cut
        start = cut


def extract_stream_flush_chunk(buffer: str, *, first_chunk: bool) -> tuple[str, str]:
    """Extract a complete natural chunk ready to flush during LLM streaming."""
    if not buffer or not buffer.strip():
        return "", buffer
    stripped = buffer.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        return "", buffer
    if buffer.count("```") % 2 == 1 and len(buffer) < 800:
        return "", buffer

    para_min = 12 if first_chunk else 18
    line_min = 45 if first_chunk else 120
    sent_min = 60 if first_chunk else 140

    cut = _find_boundary_above_min(buffer, "\n\n", para_min)
    if cut is not None:
        return buffer[:cut], buffer[cut:]

    cut = _find_boundary_above_min(buffer, "\n", line_min)
    if cut is not None:
        return buffer[:cut], buffer[cut:]

    for match in _STREAM_SENTENCE_END_RE.finditer(buffer):
        if len(buffer[: match.end()].strip()) >= sent_min:
            cut = match.end()
            return buffer[:cut], buffer[cut:]

    if len(buffer) >= _STREAM_HARD_FLUSH_CHARS:
        window = buffer[:_STREAM_HARD_FLUSH_CHARS]
        nl = window.rfind("\n")
        if nl >= 0 and window[:nl].strip():
            return buffer[: nl + 1], buffer[nl + 1 :]
        sentence_cuts = [m.end() for m in _STREAM_SENTENCE_END_RE.finditer(window)]
        if sentence_cuts and window[: sentence_cuts[-1]].strip():
            cut = sentence_cuts[-1]
            return buffer[:cut], buffer[cut:]
        ws = max(window.rfind(" "), window.rfind("\t"))
        if ws >= 0 and window[:ws].strip():
            return buffer[: ws + 1], buffer[ws + 1 :]
        return buffer[:_STREAM_HARD_FLUSH_CHARS], buffer[_STREAM_HARD_FLUSH_CHARS:]

    return "", buffer


def _is_pure_json(text: str) -> bool:
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return False
    try:
        json.loads(stripped)
        return True
    except (ValueError, TypeError):
        return False


def format_wechat_plain_text(text: str) -> str:
    """Strip Markdown syntax noise from outbound WeChat text while keeping JSON intact."""
    if not isinstance(text, str):
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ""
    if _is_pure_json(normalized):
        return normalized

    cleaned_lines: list[str] = []
    for raw_line in normalized.split("\n"):
        if _FENCE_LINE_RE.match(raw_line):
            continue
        line = _MD_LINK_RE.sub(r"\1 (\2)", raw_line)
        line = _INLINE_CODE_RE.sub(r"\1", line)
        line = _BOLD_STAR_RE.sub(r"\1", line)
        line = _BOLD_UNDER_RE.sub(r"\1", line)

        heading_match = _HEADING_RE.match(line)
        if heading_match:
            title = heading_match.group(1).strip()
            if title and not _STARTS_WITH_EMOJI_OR_BULLET_RE.match(title):
                line = f"📌 {title}"
            else:
                line = title
        else:
            list_match = _LIST_PREFIX_RE.match(line)
            if list_match:
                indent, body = list_match.group(1), list_match.group(2).lstrip()
                if body and _STARTS_WITH_EMOJI_OR_BULLET_RE.match(body):
                    line = f"{indent}{body}"
                elif body:
                    line = f"{indent}• {body}"
                else:
                    line = ""
        cleaned_lines.append(line.rstrip())

    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned_lines))
    return collapsed.strip()


def extract_outbound_text(message: MessageChain | None) -> str:
    """Extract and clean outbound plain text from an AstrBot MessageChain."""
    if message is None:
        return ""
    components = getattr(message, "chain", None)
    if not isinstance(components, list):
        return ""
    parts: list[str] = []
    for comp in components:
        if isinstance(comp, Plain):
            if isinstance(comp.text, str):
                parts.append(comp.text)
        elif isinstance(comp, At):
            label = getattr(comp, "name", None) or getattr(comp, "qq", "")
            if label:
                parts.append(f"@{label} ")
        else:
            text = getattr(comp, "text", None)
            if isinstance(text, str):
                parts.append(text)
    return format_wechat_plain_text("".join(parts))


class WeChatDesktopMessageEvent(AstrMessageEvent):
    """AstrBot MessageEvent backed by WeChatDesktopAdapter and SendQueue."""

    def __init__(
        self,
        message_str: str,
        message_obj: AstrBotMessage,
        platform_meta: PlatformMetadata,
        session_id: str,
        platform: Any = None,
        *,
        send_queue: SendQueue | None = None,
        target_username: str = "",
    ) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self.platform = platform
        self._send_queue = send_queue
        self._target_username = target_username or session_id

    async def send(self, message: MessageChain | None) -> None:
        text = extract_outbound_text(message)
        if text:
            if self.platform is not None:
                await self.platform.send_by_session(self.session, message)
            elif self._send_queue is not None:
                await self._send_queue.enqueue(
                    self._target_username,
                    text,
                    priority=PRIORITY_NORMAL,
                )
            else:
                raise RuntimeError("WeChatDesktopMessageEvent 缺少 platform 或 send_queue")
        await super().send(MessageChain([]))

    async def send_streaming(self, generator: Any, use_fallback: bool = False) -> None:
        text_buf = ""
        first_chunk = True
        pending_tasks: list[asyncio.Task[Any]] = []

        def _schedule(segment: str) -> None:
            nonlocal first_chunk
            cleaned = format_wechat_plain_text(segment)
            if not cleaned:
                return
            first_chunk = False
            pending_tasks.append(
                asyncio.create_task(self.send(MessageChain([Plain(cleaned)])))
            )

        try:
            async for chunk in generator:
                if chunk is None:
                    continue
                if isinstance(chunk, str):
                    text_buf += chunk
                else:
                    components = getattr(chunk, "chain", None)
                    if isinstance(components, list):
                        for comp in components:
                            if isinstance(comp, Plain):
                                if isinstance(comp.text, str):
                                    text_buf += comp.text
                            elif isinstance(comp, At):
                                label = getattr(comp, "name", None) or getattr(comp, "qq", "")
                                if label:
                                    text_buf += f"@{label} "
                            else:
                                text = getattr(comp, "text", None)
                                if isinstance(text, str):
                                    text_buf += text

                while True:
                    ready, text_buf = extract_stream_flush_chunk(
                        text_buf, first_chunk=first_chunk
                    )
                    if not ready:
                        break
                    _schedule(ready)

            if text_buf.strip():
                _schedule(text_buf)
            if pending_tasks:
                await asyncio.gather(*pending_tasks)
        except BaseException:
            for task in pending_tasks:
                if not task.done():
                    task.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            raise
        await super().send_streaming(generator, use_fallback)
