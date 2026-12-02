"""Host-side persistent Frida RPC sender for Linux WeChat 4.1.13.29."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable
import uuid

try:
    from .key_discovery import ELF_SHA256, locate_account
    from .message_store import NativeDataError
except ImportError:
    from key_discovery import ELF_SHA256, locate_account
    from message_store import NativeDataError


PROBE_SO_SHA256 = "e1bb9a54f155f2cb034d4f2cc6bf21ea11cbcd1e33cec02f7986a9838e74c0b8"
PROBE_CONTAINER_NAME = "libpelorus-executor-probe-e1bb9a54.so"
DEFAULT_FRIDA_PATH = Path("/opt/astrbot-wechat/tools/frida-17.29.0")
DEFAULT_PROBE_SO_PATH = Path(
    "/opt/astrbot-wechat/evidence/pelorus-executor-qualification/libpelorus-executor-probe.so"
)
AGENT_SCRIPT_PATH = Path(__file__).resolve().parent / "native_send_agent.js"
DEFAULT_CONTAINER = os.getenv("WECHAT_CONTAINER", "wechat-selkies").strip()
if not DEFAULT_CONTAINER:
    raise ValueError("WECHAT_CONTAINER 不能为空")

MAX_TARGET_BYTES = 256
MAX_TEXT_LENGTH = 10_000
NOOP_WAIT_SECONDS = 3.0
DEFAULT_SEND_TIMEOUT_SECONDS = 10.0
POLL_INTERVAL_SECONDS = 0.015
DESTROY_GRACE_SECONDS = 0.25


class NativeSendError(NativeDataError):
    """Native executor send failure carrying explicit dispatch ambiguity status."""

    error = "NativeSendError"
    detail = "原生发信失败"

    def __init__(
        self,
        detail: str | None = None,
        *,
        dispatched: bool = False,
        error_code: str | None = None,
    ) -> None:
        super().__init__(detail or self.detail)
        self.dispatched = bool(dispatched)
        if error_code:
            self.error = error_code


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _proc_start_ticks(proc_root: Path, pid: int) -> str:
    stat_text = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    _, _, tail = stat_text.rpartition(")")
    fields = tail.split()
    if len(fields) < 20:
        raise RuntimeError("InvalidProcStat")
    return fields[19]


def _load_frida_module(frida_path: Path) -> Any:
    resolved = str(frida_path)
    if resolved and resolved not in sys.path and frida_path.exists():
        sys.path.insert(0, resolved)
    import frida  # type: ignore[import-not-found]

    return frida


def _is_definite_pre_send_error(error_text: str) -> bool:
    lowered = error_text.strip().lower()
    return (
        lowered.startswith("contact not found")
        or lowered.startswith("parameter ")
        or lowered.startswith("invalid arguments json")
        or lowered.startswith("send_text_message_failed")
    )


class NativeSender:
    """Thread-safe host RPC bridge into pinned WeChat 4.1.13.29 send_text_message."""

    def __init__(
        self,
        *,
        container: str = DEFAULT_CONTAINER,
        frida_path: Path | None = None,
        probe_so_path: Path | None = None,
        agent_path: Path | None = None,
        proc_root: Path = Path("/proc"),
        locate_fn: Callable[[str], tuple[int, Path, str]] = locate_account,
        frida_loader: Callable[[Path], Any] = _load_frida_module,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.container = container
        self.frida_path = Path(
            frida_path
            if frida_path is not None
            else os.getenv("WECHAT_FRIDA_PATH", str(DEFAULT_FRIDA_PATH))
        )
        self.probe_so_path = Path(
            probe_so_path
            if probe_so_path is not None
            else os.getenv("WECHAT_EXECUTOR_PROBE_SO", str(DEFAULT_PROBE_SO_PATH))
        )
        self.agent_path = Path(agent_path) if agent_path is not None else AGENT_SCRIPT_PATH
        self.proc_root = Path(proc_root)
        self._locate = locate_fn
        self._load_frida = frida_loader
        self._clock = clock
        self._sleep = sleeper

        self._lock = threading.Lock()
        self._pid: int | None = None
        self._start_ticks: str | None = None
        self._self_username: str | None = None
        self._session: Any = None
        self._script: Any = None
        self._executor_tid: int = 0

    def _teardown_locked(self) -> None:
        script = self._script
        session = self._session
        self._script = None
        self._session = None
        self._pid = None
        self._start_ticks = None
        self._self_username = None
        self._executor_tid = 0
        if script is not None:
            try:
                health = script.exports_sync.health()
                if isinstance(health, dict) and health.get("idle", False):
                    script.unload()
            except Exception:
                pass
        if session is not None:
            try:
                session.detach()
            except Exception:
                pass

    def _stage_probe_so(self, pid: int) -> str:
        if not self.probe_so_path.is_file():
            raise NativeSendError(f"缺少执行器探针共享库: {self.probe_so_path}", dispatched=False)
        probe_bytes = self.probe_so_path.read_bytes()
        probe_digest = hashlib.sha256(probe_bytes).hexdigest()
        if probe_digest != PROBE_SO_SHA256:
            raise NativeSendError("执行器探针共享库 SHA-256 不匹配", dispatched=False)

        destination = self.proc_root / str(pid) / "root" / "tmp" / PROBE_CONTAINER_NAME
        if destination.exists():
            existing_digest = hashlib.sha256(destination.read_bytes()).hexdigest()
            if existing_digest != PROBE_SO_SHA256:
                raise NativeSendError("容器内现有探针共享库 SHA-256 异常", dispatched=False)
        else:
            destination.write_bytes(probe_bytes)
            destination.chmod(0o755)
        return f"/tmp/{PROBE_CONTAINER_NAME}"

    def _ensure_connected_locked(self) -> str:
        try:
            pid, _root, self_username = self._locate(self.container)
        except Exception as exc:
            self._teardown_locked()
            raise NativeSendError(f"无法定位微信进程或当前账号: {exc}", dispatched=False) from exc

        exe_path = self.proc_root / str(pid) / "exe"
        try:
            exe_sha = _file_sha256(exe_path)
            start_ticks = _proc_start_ticks(self.proc_root, pid)
        except OSError as exc:
            self._teardown_locked()
            raise NativeSendError(f"无法读取微信进程身份: {exc}", dispatched=False) from exc

        if exe_sha != ELF_SHA256:
            self._teardown_locked()
            raise NativeSendError(
                "微信二进制 SHA-256 与已验证构建不一致，拒绝原生注入",
                dispatched=False,
                error_code="UnsupportedWeChatBinary",
            )

        if (
            self._script is not None
            and self._session is not None
            and self._pid == pid
            and self._start_ticks == start_ticks
            and self._self_username == self_username
        ):
            try:
                health = self._script.exports_sync.health()
                if (
                    isinstance(health, dict)
                    and health.get("initialized") is True
                    and int(health.get("executorTid") or 0) > 0
                ):
                    return self_username
            except Exception:
                pass

        self._teardown_locked()
        container_probe_path = self._stage_probe_so(pid)
        if not self.agent_path.is_file():
            raise NativeSendError(f"缺少原生发送脚本: {self.agent_path}", dispatched=False)
        agent_source = self.agent_path.read_text(encoding="utf-8")

        try:
            frida = self._load_frida(self.frida_path)
            session = frida.get_local_device().attach(pid)
        except Exception as exc:
            raise NativeSendError(f"Frida 附加微信进程失败: {exc}", dispatched=False) from exc

        script = None
        try:
            script = session.create_script(agent_source)
            script.load()
            script.exports_sync.setup(container_probe_path)

            deadline = self._clock() + NOOP_WAIT_SECONDS
            status: dict[str, Any] = {}
            while True:
                status = script.exports_sync.noop_status()
                if (
                    isinstance(status, dict)
                    and status.get("idle") is True
                    and status.get("noopRan") is True
                    and int(status.get("executorTid") or 0) > 0
                ):
                    break
                if self._clock() >= deadline:
                    raise NativeSendError("等待微信执行器线程标定超时", dispatched=False)
                self._sleep(POLL_INTERVAL_SECONDS)

            if status.get("noopError"):
                raise NativeSendError(
                    f"执行器线程标定失败: {status['noopError']}",
                    dispatched=False,
                )

            self._pid = pid
            self._start_ticks = start_ticks
            self._self_username = self_username
            self._session = session
            self._script = script
            self._executor_tid = int(status["executorTid"])
            return self_username
        except Exception as exc:
            if script is not None:
                try:
                    script.unload()
                except Exception:
                    pass
            try:
                session.detach()
            except Exception:
                pass
            if isinstance(exc, NativeSendError):
                raise
            raise NativeSendError(f"初始化原生发信代理失败: {exc}", dispatched=False) from exc

    def health(self) -> dict[str, Any]:
        with self._lock:
            self_username = self._ensure_connected_locked()
            status = self._script.exports_sync.health()
            return {
                "pid": self._pid,
                "self_username": self_username,
                "elf_sha256": ELF_SHA256,
                **status,
            }

    def send_text(
        self,
        chat_id: str,
        text: str,
        *,
        expected_self_username: str | None = None,
        timeout: float = DEFAULT_SEND_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        if not isinstance(chat_id, str) or not chat_id.strip() or len(chat_id) > MAX_TARGET_BYTES or "\x00" in chat_id:
            raise NativeSendError("目标 chat_id 无效", dispatched=False, error_code="InvalidRequest")
        if chat_id != chat_id.strip():
            raise NativeSendError("chat_id 不能包含首尾空白", dispatched=False, error_code="InvalidRequest")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_LENGTH or "\x00" in text:
            raise NativeSendError("无效的消息正文", dispatched=False, error_code="InvalidRequest")
        if timeout <= 0:
            raise ValueError("timeout 必须大于 0")

        payload = json.dumps({"chat_id": chat_id, "content": text}, ensure_ascii=True, separators=(",", ":"))
        call_id = uuid.uuid4().hex

        with self._lock:
            started = self._clock()
            self_username = self._ensure_connected_locked()
            if expected_self_username and self_username != expected_self_username:
                raise NativeSendError(
                    f"当前微信账号与预期不一致 ({self_username} != {expected_self_username})",
                    dispatched=False,
                    error_code="SelfUsernameMismatch",
                )

            try:
                start_res = self._script.exports_sync.start_send(call_id, payload)
            except Exception as exc:
                self._teardown_locked()
                raise NativeSendError(f"提交原生发送任务失败: {exc}", dispatched=False) from exc

            if not isinstance(start_res, dict) or not start_res.get("dispatched"):
                rc = start_res.get("rc") if isinstance(start_res, dict) else None
                raise NativeSendError(
                    f"原生执行器拒绝任务 (rc={rc})",
                    dispatched=False,
                )

            deadline = started + float(timeout)
            last_status: dict[str, Any] = {}
            completed_at: float | None = None
            while True:
                try:
                    last_status = self._script.exports_sync.poll_send(call_id)
                except Exception as exc:
                    self._teardown_locked()
                    raise NativeSendError(
                        f"轮询原生发送回执失败（可能已发出，禁止重发）: {exc}",
                        dispatched=True,
                    ) from exc

                if not isinstance(last_status, dict) or not last_status.get("found"):
                    raise NativeSendError(
                        "原生发送回执状态丢失",
                        dispatched=True,
                    )

                if last_status.get("completed") or last_status.get("adapterError"):
                    if completed_at is None:
                        completed_at = self._clock()
                    if (last_status.get("destroyed") and last_status.get("idle")) or (
                        self._clock() - completed_at >= DESTROY_GRACE_SECONDS
                    ):
                        break
                elif self._clock() >= deadline:
                    raise NativeSendError(
                        f"等待原生发送完成超时（>{timeout:g}s，任务已投递，禁止重发）",
                        dispatched=True,
                        error_code="NativeSendTimeout",
                    )

                self._sleep(POLL_INTERVAL_SECONDS)

            adapter_error = str(last_status.get("adapterError") or "").strip()
            error_text = str(last_status.get("error") or "").strip()
            output_raw = last_status.get("output")

            if adapter_error:
                raise NativeSendError(
                    f"原生发送适配器异常: {adapter_error}",
                    dispatched=bool(last_status.get("invoked", True)),
                )

            if error_text:
                definite_pre_send = _is_definite_pre_send_error(error_text)
                raise NativeSendError(
                    error_text,
                    dispatched=not definite_pre_send,
                    error_code="ContactNotFound"
                    if error_text.lower().startswith("contact not found")
                    else "NativeSendRejected"
                    if definite_pre_send
                    else "NativeSendError",
                )

            parsed_output: Any = output_raw
            if isinstance(output_raw, str) and output_raw.strip():
                try:
                    parsed_output = json.loads(output_raw)
                except ValueError:
                    parsed_output = output_raw

            if isinstance(parsed_output, dict) and parsed_output.get("success") is False:
                err_msg = str(
                    parsed_output.get("error_message")
                    or parsed_output.get("error")
                    or "原生发送适配器返回 success=false"
                ).strip()
                definite_pre_send = _is_definite_pre_send_error(err_msg)
                raise NativeSendError(
                    err_msg,
                    dispatched=not definite_pre_send,
                    error_code="ContactNotFound"
                    if err_msg.lower().startswith("contact not found")
                    else "NativeSendRejected"
                    if definite_pre_send
                    else "NativeSendError",
                )

            elapsed_ms = round((self._clock() - started) * 1000.0, 1)
            return {
                "ok": True,
                "dispatched": True,
                "transport": "native_executor",
                "chat_id": chat_id,
                "self_username": self_username,
                "executor_tid": self._executor_tid,
                "output": parsed_output,
                "elapsed_ms": elapsed_ms,
            }

    def close(self) -> None:
        with self._lock:
            self._teardown_locked()
