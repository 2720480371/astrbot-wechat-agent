from __future__ import annotations

import asyncio
import copy
import json
import re
from typing import Any

if __package__:
    from .branding import sanitize_wechat_text
else:
    from branding import sanitize_wechat_text


CODEX_COMPACTION_INSTRUCTION = (
    "请以延续交接摘要的形式压缩以上历史对话，帮助后续对话无缝衔接（严禁输出原始 JSON 或大段模型清单）：\n"
    "1. 【用户目标与偏好】：概括用户的核心诉求、习惯偏好及明确约束。\n"
    "2. 【关键事实与结论】：提炼已查明的状态、账号/渠道关键结论、参数变更，不保留冗长原始列表。\n"
    "3. 【已完成与进行中】：列出已执行完毕的操作及当前未完成事项。\n"
    "4. 【待确认问题】：如仍有需要继续跟进的问题或阻塞点，简洁列出。\n"
    "要求：使用简洁中文条目，总字数控制在 600 字以内，只输出摘要正文。"
)

_IMAGE_TOKEN_ESTIMATE = 765
_AUDIO_TOKEN_ESTIMATE = 500
_EMOJI_TOKEN_ESTIMATE = 2.0
_EMOJI_RE = re.compile(r"[\u200d\u2600-\u27bf\ufe00-\ufe0f\U0001f000-\U0001faff]")

_NEWAPI_KEEP_KEYS = (
    "id",
    "name",
    "type",
    "status",
    "group",
    "priority",
    "weight",
    "response_time",
    "test_time",
    "balance",
    "used_quota",
    "auto_ban",
    "tag",
    "base_url",
    "test_model",
)
_NEWAPI_DROP_LARGE_KEYS = {
    "model_mapping",
    "header_override",
    "param_override",
    "setting",
    "other_info",
}
_SUB2_DROP_OR_TRIM_LIMIT = 400


def _estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    cjk_cnt = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    emoji_cnt = len(_EMOJI_RE.findall(text))
    other_cnt = max(0, len(text) - cjk_cnt - emoji_cnt)
    return int(cjk_cnt * 0.6 + emoji_cnt * _EMOJI_TOKEN_ESTIMATE + other_cnt * 0.3)


def _extract_part_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text") or item.get("think") or item.get("content") or ""
                if isinstance(t, str) and t:
                    parts.append(t)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def estimate_message_tokens(msg: dict[str, Any]) -> int:
    total = 0
    content = msg.get("content")
    if isinstance(content, str):
        total += _estimate_text_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                total += _estimate_text_tokens(part)
            elif isinstance(part, dict):
                ptype = str(part.get("type") or "").lower()
                if ptype in {"image", "image_url"} or "image_url" in part:
                    total += _IMAGE_TOKEN_ESTIMATE
                elif ptype in {"audio", "audio_url"} or "audio_url" in part:
                    total += _AUDIO_TOKEN_ESTIMATE
                else:
                    text = part.get("text") or part.get("think") or part.get("content") or ""
                    if isinstance(text, str):
                        total += _estimate_text_tokens(text)
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        total += _estimate_text_tokens(json.dumps(tool_calls, ensure_ascii=False))
    return total


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_message_tokens(m) for m in messages if isinstance(m, dict))


def split_message_rounds(
    messages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]]]:
    """Split history into leading system messages and complete user-initiated rounds.

    Keeping assistant(tool_calls) together with its subsequent role='tool' responses
    inside a single round prevents orphaned tool_call_id errors after compaction.
    """
    system_msgs: list[dict[str, Any]] = []
    idx = 0
    while idx < len(messages):
        msg = messages[idx]
        if isinstance(msg, dict) and msg.get("role") == "system":
            system_msgs.append(msg)
            idx += 1
        else:
            break

    rounds: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for msg in messages[idx:]:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "user" and current:
            rounds.append(current)
            current = [msg]
        else:
            current.append(msg)
    if current:
        rounds.append(current)
    return system_msgs, rounds


def _compact_newapi_channel_item(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in _NEWAPI_KEEP_KEYS:
        if k in item and item[k] not in (None, ""):
            out[k] = item[k]

    scm = item.get("status_code_mapping")
    if scm not in (None, "", {}):
        scm_str = scm if isinstance(scm, str) else json.dumps(scm, ensure_ascii=False)
        if len(scm_str) <= 300:
            out["status_code_mapping"] = scm

    raw_models = item.get("models")
    if isinstance(raw_models, str):
        model_list = [m.strip() for m in raw_models.split(",") if m.strip()]
    elif isinstance(raw_models, list):
        model_list = [str(m).strip() for m in raw_models if str(m).strip()]
    else:
        model_list = []

    if len(model_list) > 8:
        out["models_count"] = len(model_list)
        out["models_sample"] = model_list[:8]
    elif model_list:
        out["models"] = ",".join(model_list) if isinstance(raw_models, str) else model_list

    for k, v in item.items():
        if k in out or k in _NEWAPI_DROP_LARGE_KEYS or k in {"models", "status_code_mapping"}:
            continue
        if v in (None, "", [], {}):
            continue
        if isinstance(v, str) and len(v) > 300:
            continue
        if isinstance(v, (dict, list)) and len(json.dumps(v, ensure_ascii=False)) > 300:
            continue
        out[k] = v
    return out


def compact_newapi_channels_payload(payload: Any) -> Any:
    """Shrink oversized New API channel payloads (CSV models lists & override blobs) for LLM tool results."""
    if not isinstance(payload, (dict, list)):
        return payload
    cloned = copy.deepcopy(payload)
    if isinstance(cloned, list):
        return [_compact_newapi_channel_item(x) if isinstance(x, dict) else x for x in cloned]
    data = cloned.get("data")
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        data["items"] = [
            _compact_newapi_channel_item(x) if isinstance(x, dict) else x
            for x in data["items"]
        ]
    elif isinstance(data, list):
        cloned["data"] = [
            _compact_newapi_channel_item(x) if isinstance(x, dict) else x
            for x in data
        ]
    elif isinstance(cloned.get("items"), list):
        cloned["items"] = [
            _compact_newapi_channel_item(x) if isinstance(x, dict) else x
            for x in cloned["items"]
        ]
    return cloned


def _compact_sub2_account_item(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in item.items():
        if isinstance(v, str) and len(v) > _SUB2_DROP_OR_TRIM_LIMIT:
            out[k] = v[:_SUB2_DROP_OR_TRIM_LIMIT] + "...[truncated]"
        elif isinstance(v, (dict, list)):
            s = json.dumps(v, ensure_ascii=False)
            if len(s) > 1200 and k not in {"groups", "group_ids"}:
                out[k] = s[:_SUB2_DROP_OR_TRIM_LIMIT] + "...[truncated]"
            else:
                out[k] = v
        else:
            out[k] = v
    return out


def compact_sub2_accounts_payload(payload: Any) -> Any:
    """Truncate oversized string/blob fields on Sub2API account records before LLM tool serialization."""
    if not isinstance(payload, (dict, list)):
        return payload
    cloned = copy.deepcopy(payload)
    if isinstance(cloned, list):
        return [_compact_sub2_account_item(x) if isinstance(x, dict) else x for x in cloned]
    data = cloned.get("data")
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        data["items"] = [
            _compact_sub2_account_item(x) if isinstance(x, dict) else x
            for x in data["items"]
        ]
    elif isinstance(data, list):
        cloned["data"] = [
            _compact_sub2_account_item(x) if isinstance(x, dict) else x
            for x in data
        ]
    elif isinstance(cloned.get("items"), list):
        cloned["items"] = [
            _compact_sub2_account_item(x) if isinstance(x, dict) else x
            for x in cloned["items"]
        ]
    return cloned


def format_rounds_for_summary(
    rounds: list[list[dict[str, Any]]],
    *,
    max_tool_chars: int = 900,
    max_total_chars: int = 18000,
) -> str:
    """Format older rounds into a bounded transcript for fast LLM summarization."""
    chunks: list[str] = []
    used_chars = 0
    for r_idx, rnd in enumerate(rounds, start=1):
        lines = [f"--- 第 {r_idx} 轮 ---"]
        for msg in rnd:
            role = str(msg.get("role") or "unknown")
            text = _extract_part_text(msg.get("content")).strip()
            if role == "assistant" and not text and msg.get("tool_calls"):
                names = [
                    str((tc.get("function") or {}).get("name") or tc.get("name") or "tool")
                    for tc in (msg.get("tool_calls") or [])
                    if isinstance(tc, dict)
                ]
                text = f"[调用工具: {', '.join(names)}]"
            elif role == "tool":
                if len(text) > max_tool_chars:
                    text = text[:max_tool_chars] + f"...(工具返回已截断，原长 {len(text)} 字符)"
            elif len(text) > 1500:
                text = text[:1500] + "...(已截断)"
            if text:
                lines.append(f"[{role}] {text}")
        block = "\n".join(lines)
        if used_chars + len(block) > max_total_chars:
            if not chunks:
                chunks.append(block[:max_total_chars] + "\n...(更早内容已略)")
            else:
                chunks.append("...(更早轮次内容因长度上限略过)")
            break
        chunks.append(block)
        used_chars += len(block)
    return "\n\n".join(chunks)


def build_fallback_summary(old_rounds: list[list[dict[str, Any]]]) -> str:
    """Deterministic extractive summary when the summarizer LLM is unavailable or times out."""
    user_snippets: list[str] = []
    assistant_snippets: list[str] = []
    tool_count = 0
    for rnd in old_rounds:
        for msg in rnd:
            role = msg.get("role")
            text = _extract_part_text(msg.get("content")).strip()
            if role == "user" and text:
                clean = text.split("<system_reminder>")[0].strip().replace("\n", " ")
                if clean:
                    user_snippets.append(clean[:80])
            elif role == "assistant":
                if isinstance(msg.get("tool_calls"), list):
                    tool_count += len(msg["tool_calls"])
                if text:
                    clean = text.replace("\n", " ")
                    assistant_snippets.append(clean[:120])
            elif role == "tool":
                tool_count = max(tool_count, 1)

    lines = [f"1. 【历史概览】：共压缩 {len(old_rounds)} 轮历史对话（含工具调用约 {tool_count} 次）。"]
    if user_snippets:
        lines.append("2. 【近期用户请求】：")
        for s in user_snippets[-4:]:
            lines.append(f"• {sanitize_wechat_text(s)}")
    if assistant_snippets:
        lines.append("3. 【近期回复结论】：")
        for s in assistant_snippets[-4:]:
            lines.append(f"• {sanitize_wechat_text(s)}")
    return "\n".join(lines)[:600]


def _shrink_single_round_tool_outputs(
    round_msgs: list[dict[str, Any]],
    *,
    max_tool_chars: int = 800,
) -> tuple[list[dict[str, Any]], int]:
    shrunk: list[dict[str, Any]] = []
    changed = 0
    for msg in round_msgs:
        if msg.get("role") == "tool":
            txt = _extract_part_text(msg.get("content"))
            if len(txt) > max_tool_chars:
                cp = dict(msg)
                cp["content"] = txt[:max_tool_chars] + f"\n...[已压缩，原长 {len(txt)} 字符]"
                shrunk.append(cp)
                changed += 1
                continue
        shrunk.append(msg)
    return shrunk, changed


async def _summarize_with_provider(
    provider: Any,
    transcript: str,
    *,
    timeout_seconds: float,
) -> str:
    if provider is None or not transcript.strip():
        return ""
    prompt = (
        "以下是需要压缩的早期对话记录：\n"
        f"<conversation_history>\n{transcript}\n</conversation_history>\n\n"
        "请按照系统要求提炼简洁的延续摘要："
    )
    coro = provider.text_chat(
        prompt=prompt,
        system_prompt=CODEX_COMPACTION_INSTRUCTION,
    )
    resp = await asyncio.wait_for(coro, timeout=timeout_seconds)
    raw = str(getattr(resp, "completion_text", "") or "").strip()
    return sanitize_wechat_text(raw)


def _parse_history_messages(raw_history: Any) -> list[dict[str, Any]]:
    if isinstance(raw_history, list):
        return [m for m in raw_history if isinstance(m, dict)]
    if isinstance(raw_history, str) and raw_history.strip():
        try:
            loaded = json.loads(raw_history)
            if isinstance(loaded, list):
                return [m for m in loaded if isinstance(m, dict)]
        except Exception:
            return []
    return []


async def compact_conversation(
    context: Any,
    umo: str,
    *,
    keep_recent_turns: int = 2,
    force: bool = False,
    llm_timeout: float = 25.0,
) -> str:
    """Compact an AstrBot conversation in place while keeping recent whole rounds intact."""
    conv_mgr = getattr(context, "conversation_manager", None)
    if conv_mgr is None or not str(umo or "").strip():
        return "当前暂无可压缩的对话历史。"

    cid = await conv_mgr.get_curr_conversation_id(umo)
    if not cid:
        return "当前暂无可压缩的对话历史。"
    conv = await conv_mgr.get_conversation(umo, cid)
    if conv is None:
        return "当前暂无可压缩的对话历史。"

    messages = _parse_history_messages(getattr(conv, "history", None))
    if not messages:
        return "当前暂无可压缩的对话历史。"

    before_count = len(messages)
    before_est = estimate_messages_tokens(messages)
    before_tokens = max(before_est, int(getattr(conv, "token_usage", 0) or 0))
    system_msgs, rounds = split_message_rounds(messages)

    if len(rounds) <= 1:
        if before_est < 3000 and not force:
            return f"当前对话上下文较短（共 {before_count} 条，约 {before_tokens} tokens），暂无需压缩。"
        if len(rounds) == 1:
            shrunk_round, changed = _shrink_single_round_tool_outputs(rounds[0])
            if changed == 0 and not force:
                return f"当前对话只有 1 轮且未发现超长工具返回（共 {before_count} 条，约 {before_tokens} tokens），暂无需压缩。"
            compacted = [*system_msgs, *shrunk_round]
            after_tokens = estimate_messages_tokens(compacted)
            await conv_mgr.update_conversation(
                unified_msg_origin=umo,
                conversation_id=cid,
                history=compacted,
                token_usage=after_tokens,
            )
            saved_pct = int(round((1.0 - after_tokens / max(1, before_tokens)) * 100))
            return (
                "🗜️ 对话历史压缩完成\n"
                f"消息条数：{before_count} → {len(compacted)} 条\n"
                f"估算体积：约 {before_tokens} → {after_tokens} tokens（减少 {max(0, saved_pct)}%）\n"
                f"已压缩单轮内 {changed} 条超长工具输出。"
            )
        return f"当前对话上下文较短（共 {before_count} 条，约 {before_tokens} tokens），暂无需压缩。"

    keep_n = min(max(1, int(keep_recent_turns)), max(1, len(rounds) - 1))
    old_rounds = rounds[:-keep_n]
    recent_rounds = rounds[-keep_n:]
    if not old_rounds:
        return f"当前对话上下文较短（共 {before_count} 条，约 {before_tokens} tokens），暂无需压缩。"

    # Also trim giant legacy tool blobs even in kept recent rounds if any exceed 2400 chars
    cleaned_recent_rounds: list[list[dict[str, Any]]] = []
    for rnd in recent_rounds:
        shrunk_r, _ = _shrink_single_round_tool_outputs(rnd, max_tool_chars=2400)
        cleaned_recent_rounds.append(shrunk_r)

    provider = None
    get_prov = getattr(context, "get_using_provider", None)
    if callable(get_prov):
        try:
            provider = get_prov(umo)
        except Exception:
            provider = None

    transcript = format_rounds_for_summary(old_rounds)
    summary_text = ""
    if provider is not None:
        try:
            summary_text = await _summarize_with_provider(
                provider,
                transcript,
                timeout_seconds=llm_timeout,
            )
        except Exception:
            summary_text = ""

    if not summary_text:
        summary_text = build_fallback_summary(old_rounds)

    flattened_recent = [msg for rnd in cleaned_recent_rounds for msg in rnd]
    compacted: list[dict[str, Any]] = [
        *system_msgs,
        {"role": "user", "content": f"【历史对话压缩摘要】\n{summary_text}"},
        {"role": "assistant", "content": "已收到历史对话压缩摘要，我将基于以上要点继续无缝协作。"},
        *flattened_recent,
    ]
    after_tokens = estimate_messages_tokens(compacted)
    await conv_mgr.update_conversation(
        unified_msg_origin=umo,
        conversation_id=cid,
        history=compacted,
        token_usage=after_tokens,
    )
    saved_pct = int(round((1.0 - after_tokens / max(1, before_tokens)) * 100))
    return (
        "🗜️ 对话历史压缩完成\n"
        f"消息条数：{before_count} → {len(compacted)} 条\n"
        f"估算体积：约 {before_tokens} → {after_tokens} tokens（减少 {max(0, saved_pct)}%）\n"
        f"保留最近 {len(cleaned_recent_rounds)} 轮完整上下文，早期记录已提炼为延续摘要。"
    )
