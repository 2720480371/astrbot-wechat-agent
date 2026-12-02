"""Host-side Linux WeChat native-data feed and read-only Unix socket."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any

try:
    from .cipher_snapshot import KeyDataError, load_keys
    from .key_discovery import locate_account
    from .message_store import (
        MAX_MESSAGE_LIMIT,
        MessageStore,
        NativeDataError,
        SelfUsernameMismatch,
        account_username,
    )
    from .native_sender import NativeSender, NativeSendError
except ImportError:
    from cipher_snapshot import KeyDataError, load_keys
    try:
        from key_discovery import locate_account
    except ImportError:
        locate_account = None
    from message_store import (
        MAX_MESSAGE_LIMIT,
        MessageStore,
        NativeDataError,
        SelfUsernameMismatch,
        account_username,
    )
    from native_sender import NativeSender, NativeSendError


MAX_REQUEST_BYTES = 64 * 1024
SOCKET_READ_TIMEOUT_SECONDS = 15.0
DEFAULT_INTERVAL_SECONDS = 0.5
DEFAULT_CONTAINER = os.getenv("WECHAT_CONTAINER", "wechat-selkies").strip()
if not DEFAULT_CONTAINER:
    raise ValueError("WECHAT_CONTAINER 不能为空")
DEFAULT_TARGET = os.getenv("WECHAT_TARGET", "示例联系人").strip()
if not DEFAULT_TARGET:
    raise ValueError("WECHAT_TARGET 不能为空")
SUPPORTED_METHODS = {
    "messages",
    "contacts",
    "sessions",
    "moments",
    "sns_errors",
    "payment_messages",
    "controls",
    "send_text",
}
CONTROL_PROBE_SOURCE_PATH = (
    Path(__file__).resolve().parent.parent / "linux_accessibility" / "control_probe.py"
)
CONTROL_PROBE_TIMEOUT_SECONDS = 10.0
MAX_CONTROL_PROBE_OUTPUT_BYTES = 512 * 1024 + 1
MAX_RECT_COORDINATE = 1_000_000
MAX_RECT_DIMENSION = 1_000_000
MAX_APPLICATION_PID = 2**31 - 1


class RelayProtocolError(NativeDataError):
    error = "InvalidRequest"
    detail = "请求格式无效"


class RequestTooLarge(RelayProtocolError):
    error = "RequestTooLarge"
    detail = "请求超过 64 KiB"


class ReadTimeout(RelayProtocolError):
    error = "ReadTimeout"
    detail = "读取请求超时"


class UnsupportedMethod(RelayProtocolError):
    error = "UnsupportedMethod"
    detail = "不支持该读取方法"


class ControlProbeUnavailable(NativeDataError):
    error = "ControlProbeUnavailable"
    detail = "无法执行控件树读取"


class ControlProbeTimeout(NativeDataError):
    error = "ControlProbeTimeout"
    detail = "控件树读取超时"


class ControlProbeOutputTooLarge(NativeDataError):
    error = "ControlProbeOutputTooLarge"
    detail = "控件树读取输出超过大小限制"


class ControlProbeInvalidOutput(NativeDataError):
    error = "ControlProbeInvalidOutput"
    detail = "控件树读取返回了无效数据"


class ControlProbeFailed(NativeDataError):
    error = "ControlProbeFailed"
    detail = "控件树读取失败"


class DatabaseRootNotFound(NativeDataError):
    error = "DatabaseRootNotFound"
    detail = "未找到唯一的微信 db_storage 目录"


class DatabaseRootAmbiguous(NativeDataError):
    error = "DatabaseRootAmbiguous"
    detail = "检测到多个微信登录账号"


class SocketSetupError(NativeDataError):
    error = "SocketSetupError"
    detail = "无法启动本地 Unix socket"


def _error_payload(error: BaseException) -> tuple[str, str]:
    if isinstance(error, NativeDataError):
        return error.error, error.public_detail
    if isinstance(error, KeyDataError):
        detail = str(error)
        if all(ord(character) < 128 for character in detail):
            return "KeyInvalid", "数据库密钥文件无效"
        return "KeyInvalid", detail
    return "InternalError", "原生数据读取失败"


def _control_rectangle(value: Any, field: str) -> list[int]:
    if not isinstance(value, list) or len(value) != 4:
        raise RelayProtocolError(f"{field} 必须是 4 个整数")
    if any(isinstance(part, bool) or not isinstance(part, int) for part in value):
        raise RelayProtocolError(f"{field} 必须是 4 个整数")
    x, y, width, height = value
    if abs(x) > MAX_RECT_COORDINATE or abs(y) > MAX_RECT_COORDINATE:
        raise RelayProtocolError(f"{field} 坐标超出范围")
    if not 1 <= width <= MAX_RECT_DIMENSION or not 1 <= height <= MAX_RECT_DIMENSION:
        raise RelayProtocolError(f"{field} 尺寸超出范围")
    return value


def _validate_application_pid(value: Any) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= MAX_APPLICATION_PID
    ):
        raise RelayProtocolError("application_pid 必须是正整数")
    return value


def _container_pid_from_host(host_pid: int) -> int:
    host_pid = _validate_application_pid(host_pid)
    try:
        status = Path(f"/proc/{host_pid}/status").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ControlProbeUnavailable("无法将微信主进程 PID 转换到容器命名空间") from None
    for line in status.splitlines():
        if not line.startswith("NSpid:"):
            continue
        values = line.partition(":")[2].split()
        if values:
            try:
                return _validate_application_pid(int(values[-1]))
            except (RelayProtocolError, ValueError):
                break
    raise ControlProbeUnavailable("无法将微信主进程 PID 转换到容器命名空间")


def _resolve_application_pid(value: Any) -> int:
    if value is not None:
        return _validate_application_pid(value)
    if locate_account is None:
        raise ControlProbeUnavailable("无法定位微信主进程")
    try:
        host_pid = _validate_application_pid(locate_account(DEFAULT_CONTAINER)[0])
    except RelayProtocolError:
        raise ControlProbeUnavailable("无法定位微信主进程") from None
    except Exception:
        raise ControlProbeUnavailable("无法定位微信主进程") from None
    return _container_pid_from_host(host_pid)


def _read_control_probe_source() -> bytes:
    try:
        return CONTROL_PROBE_SOURCE_PATH.read_bytes()
    except OSError:
        raise ControlProbeUnavailable("无法读取控件探针源码") from None


def _decode_control_probe_output(stdout: bytes, returncode: int) -> dict[str, Any]:
    if len(stdout) > MAX_CONTROL_PROBE_OUTPUT_BYTES:
        raise ControlProbeOutputTooLarge
    try:
        payload = json.loads(stdout)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ControlProbeInvalidOutput from None
    if not isinstance(payload, dict) or payload.get("schema") != 1:
        raise ControlProbeInvalidOutput
    if returncode != 0:
        category = payload.get("error")
        if isinstance(category, str) and category.isidentifier():
            raise ControlProbeFailed(f"控件树读取失败: {category}")
        raise ControlProbeFailed
    if not isinstance(payload.get("tree"), dict):
        raise ControlProbeInvalidOutput
    return payload


def run_control_probe(
    *,
    window_rect: list[int],
    main_window_rect: list[int],
    application_pid: int | None,
) -> dict[str, Any]:
    pid = _resolve_application_pid(application_pid)
    source = _read_control_probe_source()
    command = [
        "docker",
        "exec",
        "-i",
        "--user",
        "1000",
        DEFAULT_CONTAINER,
        "/usr/bin/python3",
        "-",
        "--window-rect",
        json.dumps(window_rect, separators=(",", ":")),
        "--main-window-rect",
        json.dumps(main_window_rect, separators=(",", ":")),
        "--application-pid",
        str(pid),
    ]
    try:
        completed = subprocess.run(
            command,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=CONTROL_PROBE_TIMEOUT_SECONDS,
            input=source,
        )
    except subprocess.TimeoutExpired:
        raise ControlProbeTimeout from None
    except OSError:
        raise ControlProbeUnavailable from None
    return _decode_control_probe_output(completed.stdout, completed.returncode)


def dispatch_request(
    store: MessageStore,
    request: Any,
    *,
    sender: Any = None,
) -> dict[str, Any]:
    """Execute one validated request and return the documented response."""

    if not isinstance(request, dict):
        raise RelayProtocolError
    method = request.get("method")
    if not isinstance(method, str) or method not in SUPPORTED_METHODS:
        raise UnsupportedMethod
    if method == "send_text":
        allowed = {"method", "target", "text"}
        if not set(request).issubset(allowed):
            raise RelayProtocolError("请求包含未知字段")
        target = request.get("target")
        if (
            not isinstance(target, str)
            or not target
            or target != target.strip()
            or len(target) > 256
            or "\x00" in target
        ):
            raise RelayProtocolError("target 必须是非空字符串")
        text = request.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 10000 or "\x00" in text:
            raise RelayProtocolError("无效的消息正文")
        if sender is None:
            return {
                "ok": False,
                "error": "NativeSendUnavailable",
                "detail": "原生发信通道未启用",
                "dispatched": False,
            }
        try:
            resolved = store.resolve(target)
            chat_id = (
                resolved["username"]
                if isinstance(resolved, Mapping)
                and isinstance(resolved.get("username"), str)
                and resolved["username"]
                else target
            )
            self_username = getattr(store, "self_username", None)
            result = sender.send_text(
                chat_id,
                text,
                expected_self_username=(
                    self_username
                    if isinstance(self_username, str) and self_username
                    else None
                ),
            )
        except NativeSendError as error:
            return {
                "ok": False,
                "error": error.error,
                "detail": error.public_detail,
                "dispatched": error.dispatched,
            }
        except Exception as error:
            error_type, detail = _error_payload(error)
            return {
                "ok": False,
                "error": error_type,
                "detail": detail,
                "dispatched": False,
            }
        return {"ok": True, "result": result}
    if method == "controls":
        allowed = {"method", "window_rect", "main_window_rect", "application_pid"}
        if not set(request).issubset(allowed):
            raise RelayProtocolError("请求包含未知字段")
        if "window_rect" not in request or "main_window_rect" not in request:
            raise RelayProtocolError("controls 必须提供窗口和主窗口矩形")
        window_rect = _control_rectangle(request["window_rect"], "window_rect")
        main_window_rect = _control_rectangle(
            request["main_window_rect"],
            "main_window_rect",
        )
        application_pid = (
            _validate_application_pid(request["application_pid"])
            if "application_pid" in request
            else None
        )
        try:
            result = run_control_probe(
                window_rect=window_rect,
                main_window_rect=main_window_rect,
                application_pid=application_pid,
            )
        except Exception as error:
            error_type, detail = _error_payload(error)
            return {"ok": False, "error": error_type, "detail": detail}
        return {"ok": True, "result": result}
    if method == "payment_messages":
        allowed = {"method", "cursors", "limit"}
        if not set(request).issubset(allowed):
            raise RelayProtocolError("请求包含未知字段")
        try:
            result = store.payment_messages(
                request.get("cursors"),
                request.get("limit", MAX_MESSAGE_LIMIT),
            )
        except NativeDataError as error:
            error_type, detail = _error_payload(error)
            return {"ok": False, "error": error_type, "detail": detail}
        return {"ok": True, "result": result}
    allowed = {"method", "target", "limit"}
    if not set(request).issubset(allowed):
        raise RelayProtocolError("请求包含未知字段")
    target = request.get("target")
    if not isinstance(target, str) or not target or target != target.strip():
        raise RelayProtocolError("target 必须是非空字符串")
    limit = request.get("limit", MAX_MESSAGE_LIMIT)
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_MESSAGE_LIMIT
    ):
        raise RelayProtocolError(f"limit 必须为 1 到 {MAX_MESSAGE_LIMIT}")
    try:
        result = getattr(store, method)(target, limit)
    except Exception as error:
        error_type, detail = _error_payload(error)
        return {"ok": False, "error": error_type, "detail": detail}
    return {"ok": True, "result": result}


def request_response(
    store: MessageStore,
    raw: bytes,
    *,
    sender: Any = None,
) -> dict[str, Any]:
    if len(raw) > MAX_REQUEST_BYTES:
        raise RequestTooLarge
    try:
        request = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RelayProtocolError("请求必须是 UTF-8 JSON") from None
    try:
        return dispatch_request(store, request, sender=sender)
    except NativeDataError as error:
        return {"ok": False, "error": error.error, "detail": error.public_detail}
    except Exception:
        return {
            "ok": False,
            "error": "InternalError",
            "detail": "原生数据读取失败",
        }


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    payload = (
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix="." + path.name + ".",
        dir=str(path.parent),
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        path.chmod(0o600)
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def write_feed_success(path: Path, target: str, snapshot: dict[str, Any]) -> None:
    value = {"schema": 1, "observed_at": int(time.time()), **snapshot}
    if value.get("target") != target:
        raise DatabaseRootNotFound("目标解析结果不一致")
    atomic_write_json(path, value)


def write_feed_error(path: Path, target: str, error: BaseException) -> None:
    error_type, detail = _error_payload(error)
    atomic_write_json(
        path,
        {
            "schema": 0,
            "observed_at": int(time.time()),
            "target": target,
            "error": error_type,
            "detail": detail,
        },
    )


_UnixStreamServer = getattr(
    socketserver,
    "UnixStreamServer",
    socketserver.TCPServer,
)


class _ThreadingUnixServer(socketserver.ThreadingMixIn, _UnixStreamServer):
    daemon_threads = True
    block_on_close = False
    address_family = getattr(socket, "AF_UNIX", socket.AF_INET)


class _RequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.connection.settimeout(SOCKET_READ_TIMEOUT_SECONDS)
        try:
            raw = self.rfile.readline(MAX_REQUEST_BYTES + 2)
            body = raw.rstrip(b"\r\n")
            if len(body) > MAX_REQUEST_BYTES:
                response = {
                    "ok": False,
                    "error": RequestTooLarge.error,
                    "detail": RequestTooLarge.detail,
                }
            elif not raw.endswith(b"\n"):
                response = {
                    "ok": False,
                    "error": RelayProtocolError.error,
                    "detail": "请求必须以换行结束",
                }
            else:
                response = request_response(
                    self.server.store,
                    raw.rstrip(b"\r\n"),
                    sender=getattr(self.server, "sender", None),
                )
        except TimeoutError:
            response = {
                "ok": False,
                "error": ReadTimeout.error,
                "detail": ReadTimeout.detail,
            }
        except Exception:
            response = {
                "ok": False,
                "error": "InternalError",
                "detail": "原生数据读取失败",
            }
        payload = (
            json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
            + b"\n"
        )
        try:
            self.wfile.write(payload)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionError, OSError):
            pass


class UnixSocketRelay:
    def __init__(
        self,
        store: MessageStore,
        path: Path,
        *,
        sender: Any = None,
        container: str = DEFAULT_CONTAINER,
    ) -> None:
        self.store = store
        self.path = path
        self.sender = sender if sender is not None else NativeSender(container=container)
        self._server: _ThreadingUnixServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            existing = self.path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(existing.st_mode):
                raise SocketSetupError("socket 路径已存在且不是 socket")
            self.path.unlink()
        try:
            server = _ThreadingUnixServer(str(self.path), _RequestHandler)
            server.store = self.store
            server.sender = self.sender
            self.path.chmod(0o600)
        except OSError:
            raise SocketSetupError from None
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="native-data-unix-socket",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        server = self._server
        if server is not None:
            server.shutdown()
            server.server_close()
            self._server = None
        thread = self._thread
        if thread is not None:
            thread.join(timeout=SOCKET_READ_TIMEOUT_SECONDS)
            self._thread = None
        if self.sender is not None and hasattr(self.sender, "close"):
            try:
                self.sender.close()
            except Exception:
                pass
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def discover_db_storage(container: str = DEFAULT_CONTAINER) -> Path:
    """Find the single account-scoped db_storage below docker-top processes."""

    if locate_account is not None:
        try:
            _pid, root, discovered_self = locate_account(container)
            derived_self, _account_directory = account_username(root)
        except RuntimeError as error:
            if "ExpectedOneLoggedInAccount" in str(error):
                raise DatabaseRootAmbiguous from None
            raise DatabaseRootNotFound from None
        except (OSError, NativeDataError):
            raise DatabaseRootNotFound from None
        if discovered_self != derived_self:
            raise DatabaseRootNotFound
        return root

    try:
        completed = subprocess.run(
            ["docker", "top", container, "-eo", "pid,args"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        raise DatabaseRootNotFound from None
    process_ids: set[int] = set()
    for line in completed.stdout.splitlines():
        first = line.strip().split(maxsplit=1)[0] if line.strip() else ""
        if first.isdecimal():
            process_ids.add(int(first))
    candidates: dict[str, Path] = {}
    for process_id in sorted(process_ids):
        config_root = Path(f"/proc/{process_id}/root/config")
        if not config_root.is_dir():
            continue
        try:
            for directory, dirs, _files in os.walk(config_root):
                dirs[:] = [name for name in dirs if not name.startswith(".")]
                if Path(directory).name != "db_storage":
                    continue
                candidate = Path(directory)
                try:
                    self_username, _account_directory = account_username(candidate)
                    identity = str(candidate.resolve())
                except (OSError, NativeDataError):
                    continue
                candidates.setdefault(identity, candidate.with_name(candidate.name))
                if self_username:
                    candidates[identity] = candidate
        except OSError:
            continue
    if not candidates:
        raise DatabaseRootNotFound
    if len(candidates) != 1:
        raise DatabaseRootAmbiguous
    return next(iter(candidates.values()))


def _run_feed_once(store: MessageStore, output: Path, target: str) -> bool:
    try:
        snapshot = store.messages(target, MAX_MESSAGE_LIMIT)
        write_feed_success(output, target, snapshot)
        return True
    except Exception as error:
        try:
            write_feed_error(output, target, error)
        except OSError:
            pass
        return False


def _build_store(args: argparse.Namespace) -> MessageStore:
    root = Path(args.root) if args.root else discover_db_storage(args.container)
    derived_self, _account_directory = account_username(root)
    self_username = args.self_username or derived_self
    if self_username != derived_self:
        raise SelfUsernameMismatch
    keys = load_keys(args.keys)
    return MessageStore(root, self_username, keys)


def verify_store_identity(store: MessageStore, container: str) -> None:
    """Do not keep serving an old, readable account after login/PID changes."""
    if locate_account is None:
        raise DatabaseRootNotFound
    _pid, root, username = locate_account(container)
    if Path(os.path.abspath(root)) != store.root or username != store.self_username:
        raise SelfUsernameMismatch


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", help="account-scoped db_storage directory")
    parser.add_argument("--container", default=DEFAULT_CONTAINER)
    parser.add_argument("--self-username")
    parser.add_argument("--target", default=DEFAULT_TARGET)
    parser.add_argument("--keys", required=True)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(
            "/opt/astrbot-wechat/data/plugin_data/wechat_desktop/native.json"
        ),
    )
    parser.add_argument("--socket", type=Path)
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error("--interval 必须大于 0")
    if args.socket is None:
        args.socket = args.output.with_name("native.sock")
    return args


def main() -> int:
    args = _parse_args()
    stop = threading.Event()
    relay: UnixSocketRelay | None = None

    def request_stop(_signum: int, _frame: Any) -> None:
        stop.set()

    previous_term = signal.signal(signal.SIGTERM, request_stop)
    previous_int = signal.signal(signal.SIGINT, request_stop)
    try:
        try:
            store = _build_store(args)
            relay = UnixSocketRelay(store, args.socket, container=args.container)
            relay.start()
        except Exception as error:
            try:
                write_feed_error(args.output, args.target, error)
            except OSError:
                pass
            return 1

        failures = 0
        next_identity_check = 0.0
        while not stop.is_set():
            if not args.root and time.monotonic() >= next_identity_check:
                try:
                    verify_store_identity(store, args.container)
                except Exception as error:
                    write_feed_error(args.output, args.target, error)
                    return 1
                next_identity_check = time.monotonic() + 10
            failures = 0 if _run_feed_once(store, args.output, args.target) else failures + 1
            if failures >= 10:
                return 1
            if args.once:
                break
            stop.wait(args.interval)
        return 0
    finally:
        if relay is not None:
            relay.close()
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)


if __name__ == "__main__":
    raise SystemExit(main())
