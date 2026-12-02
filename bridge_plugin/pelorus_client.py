from __future__ import annotations

import asyncio
import base64
import binascii
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
WRITE_ACTIONS = frozenset({"click", "type", "key", "scroll", "drag"})
CHAT_KEYS = frozenset({
    "return", "enter", "escape", "tab", "iso_left_tab", "backspace", "delete",
    "space", "home", "end", "left", "right", "up", "down", "page_up", "page_down",
    "ctrl+a", "ctrl+c", "ctrl+v", "ctrl+x", "ctrl+f", "ctrl+return", "ctrl+enter",
    "shift+return", "shift+enter", "shift+tab", "ctrl+left", "ctrl+right",
    "shift+left", "shift+right", "shift+up", "shift+down", "ctrl+backspace",
})


class PelorusError(RuntimeError):
    """Pelorus 请求或工具执行失败。"""


class PelorusTimeout(PelorusError):
    """Pelorus 写动作超时。"""


@dataclass(frozen=True)
class PelorusCredentials:
    username: str
    password: str


def load_credentials(path: str | Path) -> PelorusCredentials:
    credential_path = Path(path)
    try:
        lines = credential_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise PelorusError(
            f"无法读取微信凭据文件 {credential_path}: {exc}"
        ) from exc

    values: dict[str, str] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key in {"CUSTOM_USER", "PASSWORD"}:
            values[key] = value.strip()

    missing = [key for key in ("CUSTOM_USER", "PASSWORD") if not values.get(key)]
    if missing:
        raise PelorusError(
            "微信凭据文件缺少非空配置项: " + ", ".join(missing)
        )
    return PelorusCredentials(values["CUSTOM_USER"], values["PASSWORD"])


def _target_name(action: str) -> tuple[str, str]:
    if action == "drag":
        return "from_ref", "from"
    return "ref", "at"


def _is_point(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and all(isinstance(part, int) and not isinstance(part, bool) for part in value)
    )


def _validate_target(
    arguments: dict[str, Any],
    *,
    ref_name: str,
    at_name: str,
) -> None:
    has_ref = ref_name in arguments and arguments[ref_name] is not None
    has_at = at_name in arguments and arguments[at_name] is not None
    if has_ref == has_at:
        raise PelorusError(
            f"必须且只能提供 `{ref_name}` 或 `{at_name}` 之一"
        )
    if has_ref:
        reference = arguments[ref_name]
        if not isinstance(reference, str):
            raise PelorusError(f"`{ref_name}` 必须是 look 返回的控件引用")
        if isinstance(reference, str) and not reference.strip():
            raise PelorusError(f"`{ref_name}` 不能为空")
    elif not _is_point(arguments[at_name]):
        raise PelorusError(f"`{at_name}` 必须是屏幕坐标 [x, y]")


def validate_action(action: str, arguments: Any) -> dict[str, Any]:
    """在本地校验 wechat_action 的唯一允许动作与参数形状。"""
    if action not in WRITE_ACTIONS:
        raise PelorusError(
            "不允许该动作；wechat_action 仅支持 "
            + ", ".join(sorted(WRITE_ACTIONS))
        )
    if not isinstance(arguments, dict):
        raise PelorusError("`arguments` 必须是对象")

    allowed_keys = {
        "click": {"ref", "at", "button", "count"},
        "type": {"text", "ref", "replace", "enter"},
        "key": {"keys"},
        "scroll": {"ref", "at", "direction", "amount"},
        "drag": {
            "from_ref",
            "from",
            "to_ref",
            "to",
        },
    }[action]
    unexpected = sorted(set(arguments) - allowed_keys)
    if unexpected:
        raise PelorusError(
            f"动作 `{action}` 不接受参数: " + ", ".join(unexpected)
        )

    if action == "click":
        _validate_target(arguments, ref_name="ref", at_name="at")
        button = arguments.get("button", "left")
        count = arguments.get("count", 1)
        if button not in {"left", "right", "middle"}:
            raise PelorusError("`button` 只能是 left、right 或 middle")
        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or not 1 <= count <= 3
        ):
            raise PelorusError("`count` 必须是 1 到 3 的整数")
        if button != "left" and count != 1:
            raise PelorusError("仅 left 按钮支持点击次数")
    elif action == "type":
        text = arguments.get("text")
        if not isinstance(text, str):
            raise PelorusError("`text` 必须是字符串")
        if "ref" in arguments or "at" in arguments:
            _validate_target(arguments, ref_name="ref", at_name="at")
        for flag in ("replace", "enter"):
            if flag in arguments and not isinstance(arguments[flag], bool):
                raise PelorusError(f"`{flag}` 必须是布尔值")
    elif action == "key":
        keys = arguments.get("keys")
        if not isinstance(keys, str) or not keys.strip():
            raise PelorusError("`keys` 必须是非空字符串")
        if keys.strip().lower() not in CHAT_KEYS:
            raise PelorusError("仅允许微信聊天常用按键，不允许系统、终端或窗口管理快捷键")
    elif action == "scroll":
        _validate_target(arguments, ref_name="ref", at_name="at")
        if arguments.get("direction") not in {"up", "down", "left", "right"}:
            raise PelorusError("`direction` 只能是 up、down、left 或 right")
        amount = arguments.get("amount", 3)
        if (
            isinstance(amount, bool)
            or not isinstance(amount, int)
            or not 1 <= amount <= 50
        ):
            raise PelorusError("`amount` 必须是 1 到 50 的整数")
    elif action == "drag":
        _validate_target(arguments, ref_name="from_ref", at_name="from")
        _validate_target(arguments, ref_name="to_ref", at_name="to")

    return arguments


def select_wechat_window(desktop: dict[str, Any]) -> dict[str, Any]:
    windows = desktop.get("windows")
    if not isinstance(windows, list):
        raise PelorusError("Pelorus 桌面响应缺少 windows 列表")

    candidates: list[dict[str, Any]] = []
    for window in windows:
        if not isinstance(window, dict):
            continue
        window_id = window.get("id")
        title = str(window.get("title") or "")
        app_id = str(window.get("app_id") or "")
        if (
            isinstance(window_id, int)
            and not isinstance(window_id, bool)
            and ("wechat" in app_id.lower() or "微信" in title)
        ):
            candidates.append(window)

    if not candidates:
        raise PelorusError("Pelorus 桌面中没有找到微信窗口")
    focused = next((window for window in candidates if window.get("focused")), None)
    # Pelorus 的 windows 按从底到顶排列；没有焦点时选择最上层微信窗口。
    return focused or candidates[-1]


def format_desktop(desktop: dict[str, Any]) -> str:
    if not desktop.get("wm"):
        return "桌面：窗口管理器不可用"

    lines = ["桌面窗口（从底到顶）："]
    focus = desktop.get("focus")
    outputs = desktop.get("outputs")
    if isinstance(outputs, list):
        for output in outputs:
            if not isinstance(output, dict):
                continue
            name = output.get("name") or output.get("id") or "?"
            rect = output.get("rect")
            lines.append(f"显示器 {name}: rect={rect}")

    windows = desktop.get("windows")
    if not isinstance(windows, list):
        lines.append("窗口列表：缺失")
        return "\n".join(lines)
    for window in windows:
        if not isinstance(window, dict):
            continue
        window_id = window.get("id", "?")
        title = str(window.get("title") or "")
        app_id = str(window.get("app_id") or "")
        flags = []
        if window.get("focused") or window_id == focus:
            flags.append("焦点")
        if window.get("minimized"):
            flags.append("最小化")
        if window.get("other_desktop"):
            flags.append("其他桌面")
        suffix = f" [{'/'.join(flags)}]" if flags else ""
        lines.append(
            f"#{window_id} {title or '(无标题)'} | app_id={app_id or '?'} "
            f"| rect={window.get('rect')}{suffix}"
        )
    return "\n".join(lines)


class PelorusClient:
    def __init__(
        self,
        api_url: str,
        credentials_file: str | Path,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_url = api_url.strip().rstrip("/")
        if not self._api_url:
            raise PelorusError("WECHAT_API_URL 不能为空")
        self._credentials = load_credentials(credentials_file)
        self._timeout = timeout
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> PelorusClient:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(trust_env=False)
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def _url(self, path: str) -> str:
        return f"{self._api_url}/{path.lstrip('/')}"

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
        write: bool = False,
    ) -> dict[str, Any]:
        request_timeout = self._timeout if timeout is None else timeout
        client_timeout = aiohttp.ClientTimeout(total=request_timeout)
        authorization = "Basic " + base64.b64encode(
            (
                f"{self._credentials.username}:"
                f"{self._credentials.password}"
            ).encode("utf-8")
        ).decode("ascii")
        headers = {
            "Authorization": authorization,
            "Accept": "application/json",
            "User-Agent": "AstrBot-WeChat-Desktop/0.1",
        }
        try:
            if self._session is not None and not self._session.closed:
                async with self._session.request(
                    method,
                    self._url(path),
                    json=payload,
                    headers=headers,
                    timeout=client_timeout,
                ) as response:
                    body = await response.text(errors="replace")
                    if not 200 <= response.status < 300:
                        detail = body.strip()[:1000] or "(空响应)"
                        raise PelorusError(
                            f"Pelorus HTTP {response.status}: {detail}"
                        )
            else:
                async with aiohttp.ClientSession(
                    trust_env=False,
                    timeout=client_timeout,
                ) as session:
                    async with session.request(
                        method,
                        self._url(path),
                        json=payload,
                        headers=headers,
                    ) as response:
                        body = await response.text(errors="replace")
                        if not 200 <= response.status < 300:
                            detail = body.strip()[:1000] or "(空响应)"
                            raise PelorusError(
                                f"Pelorus HTTP {response.status}: {detail}"
                            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            if write:
                raise PelorusTimeout(
                    "Pelorus 写动作超时；未自动重试。"
                    "请先调用 wechat_observe 观察当前界面，再决定下一步。"
                ) from exc
            raise PelorusError(
                f"Pelorus 请求超时（{request_timeout:g} 秒）"
            ) from exc
        except aiohttp.ClientError as exc:
            raise PelorusError(f"无法连接 Pelorus: {exc}") from exc

        try:
            parsed = json.loads(body)
        except (ValueError, TypeError) as exc:
            raise PelorusError("Pelorus 返回了无效 JSON") from exc
        if not isinstance(parsed, dict):
            raise PelorusError("Pelorus JSON 顶层必须是对象")
        return parsed

    async def desktop(self, *, timeout: float | None = None) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/pelorus/desktop",
            timeout=timeout,
        )

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout: float | None = None,
        write: bool = False,
    ) -> dict[str, Any]:
        result = await self._request_json(
            "POST",
            "/api/pelorus/tool",
            payload={"name": name, "arguments": arguments},
            timeout=timeout,
            write=write,
        )
        if result.get("failed") is True:
            detail = str(result.get("text") or "Pelorus 未返回错误详情")
            raise PelorusError(f"Pelorus 工具 `{name}` 失败: {detail}")
        return result

    async def observe(self) -> str:
        desktop = await self.desktop()
        window = select_wechat_window(desktop)
        window_id = window["id"]
        look = await self.call_tool("look", {"window": window_id})
        look_text = look.get("text")
        if not isinstance(look_text, str) or not look_text.strip():
            raise PelorusError("Pelorus look 未返回微信窗口控件文本")
        return (
            f"{format_desktop(desktop)}\n\n"
            f"当前微信窗口 #{window_id}（已显式指定窗口）：\n"
            f"{look_text.strip()}"
        )

    async def act(
        self,
        action: str,
        arguments: dict[str, Any],
        *,
        skip_desktop_check: bool = False,
    ) -> dict[str, Any]:
        checked = validate_action(action, arguments)
        has_coords = any(field in checked for field in ("at", "from", "to"))
        if not skip_desktop_check or has_coords:
            desktop = await self.desktop()
            window = select_wechat_window(desktop)
            if desktop.get("focus") != window["id"]:
                raise PelorusError("当前焦点不在微信窗口；请先观察，禁止向其他软件输入")
            rect = window.get("rect")
            for field in ("at", "from", "to"):
                if field not in checked:
                    continue
                if not isinstance(rect, list) or len(rect) != 4:
                    raise PelorusError("无法确认微信窗口边界，拒绝坐标动作")
                x, y = checked[field]
                left, top, width, height = rect
                if not (left <= x < left + width and top <= y < top + height):
                    raise PelorusError("坐标位于微信窗口之外；请重新截图定位")
        return await self.call_tool(action, checked, write=True)

    async def screenshot_current_wechat(self) -> tuple[int, bytes]:
        desktop = await self.desktop()
        window = select_wechat_window(desktop)
        window_id = window["id"]
        # Full-screen coordinates match click.at; cropped window images do not.
        result = await self.call_tool("screenshot", {})
        encoded = result.get("image")
        if not isinstance(encoded, str) or not encoded:
            raise PelorusError("Pelorus 截图响应没有 image 数据")
        try:
            image = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise PelorusError("Pelorus 截图 image 不是有效 base64") from exc
        if not image.startswith(PNG_SIGNATURE):
            raise PelorusError("Pelorus 截图不是有效 PNG")
        return window_id, image
