from __future__ import annotations

import argparse
import json
import numbers
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any


TARGET = os.getenv("WECHAT_TARGET", "示例联系人").strip()
if not TARGET:
    raise ValueError("WECHAT_TARGET 不能为空")
MAX_FRAME_BYTES = 256 * 1024
OUTPUT_PATH = Path(
    "/opt/astrbot-wechat/data/plugin_data/wechat_desktop/atspi.json"
)
PROBE_PATH = Path(__file__).with_name("container_probe.py")
CONTAINER = os.getenv("WECHAT_CONTAINER", "wechat-selkies").strip()
if not CONTAINER:
    raise ValueError("WECHAT_CONTAINER 不能为空")
DOCKER_COMMAND = [
    "docker",
    "exec",
    "-i",
    "-u1000",
    CONTAINER,
    "python3",
    "-u",
    "-",
    "--target",
    TARGET,
]
MAX_BACKOFF_SECONDS = 10.0
ERROR_CLASS = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
STOP_OWN_PROBE = r'''
import os, signal, sys
from pathlib import Path
marker = sys.argv[1].encode()
assert len(marker) == 32 and all(c in b'0123456789abcdef' for c in marker)
for path in Path('/proc').iterdir():
    if not path.name.isdecimal():
        continue
    try:
        if path.stat().st_uid != 1000:
            continue
        args = (path / 'cmdline').read_bytes().split(b'\0')
        if args[:5] == [b'python3', b'-u', b'-', b'--relay-id', marker]:
            os.kill(int(path.name), signal.SIGTERM)
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        pass
'''


class SchemaError(ValueError):
    pass


class FrameTooLarge(ValueError):
    pass


def _is_int(value: Any) -> bool:
    return isinstance(value, numbers.Integral) and not isinstance(value, bool)


def _validate_rect(value: Any) -> list[int]:
    if not isinstance(value, list) or len(value) != 4:
        raise SchemaError
    if any(not _is_int(part) for part in value):
        raise SchemaError
    rect = [int(part) for part in value]
    if rect[2] <= 0 or rect[3] <= 0:
        raise SchemaError
    return rect


def _validate_error(value: dict[str, Any]) -> dict[str, Any]:
    if set(value) != {"schema", "error", "captured_at"}:
        raise SchemaError
    error = value["error"]
    if not isinstance(error, str) or ERROR_CLASS.fullmatch(error) is None:
        raise SchemaError
    if not _is_int(value["captured_at"]):
        raise SchemaError
    return {
        "schema": "error",
        "error": error,
        "captured_at": int(value["captured_at"]),
    }


def validate_frame(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SchemaError
    if value.get("schema") == "error":
        return _validate_error(value)
    required = {
        "schema",
        "target",
        "captured_at",
        "application_owner",
        "application_pid",
        "root_rect",
        "message_rect",
        "rows",
    }
    if set(value) != required:
        raise SchemaError
    if value["schema"] != 1 or isinstance(value["schema"], bool):
        raise SchemaError
    if value["target"] != TARGET:
        raise SchemaError
    if not _is_int(value["captured_at"]):
        raise SchemaError
    owner = value["application_owner"]
    if not isinstance(owner, str) or not owner:
        raise SchemaError
    if not _is_int(value["application_pid"]) or value["application_pid"] <= 0:
        raise SchemaError
    rows = value["rows"]
    if not isinstance(rows, list):
        raise SchemaError
    checked_rows: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"text", "rect", "object_path"}:
            raise SchemaError
        if not isinstance(row["text"], str) or not row["text"]:
            raise SchemaError
        path = row["object_path"]
        if not isinstance(path, str) or not path.startswith("/"):
            raise SchemaError
        checked_rows.append({
            "text": row["text"],
            "rect": _validate_rect(row["rect"]),
            "object_path": path,
        })
    return {
        "schema": 1,
        "target": TARGET,
        "captured_at": int(value["captured_at"]),
        "application_owner": owner,
        "application_pid": int(value["application_pid"]),
        "root_rect": _validate_rect(value["root_rect"]),
        "message_rect": _validate_rect(value["message_rect"]),
        "rows": checked_rows,
    }


def parse_frame(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_FRAME_BYTES:
        raise FrameTooLarge
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SchemaError from error
    checked = validate_frame(value)
    encoded = json.dumps(
        checked,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8") + b"\n"
    if len(encoded) > MAX_FRAME_BYTES:
        raise FrameTooLarge
    return checked


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8") + b"\n"
    if len(payload) > MAX_FRAME_BYTES:
        raise FrameTooLarge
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


def write_error(path: Path, error: str) -> None:
    if ERROR_CLASS.fullmatch(error) is None:
        error = "RelayError"
    atomic_write_json(path, {
        "schema": "error",
        "error": error,
        "captured_at": int(time.time()),
    })


def _process_line(
    path: Path,
    raw: bytes,
) -> tuple[bool, str | None, str | None]:
    try:
        frame = parse_frame(raw)
        atomic_write_json(path, frame)
    except FrameTooLarge:
        return False, "FrameTooLarge", None
    except SchemaError:
        return False, "SchemaError", None
    except Exception as error:
        return False, error.__class__.__name__, None
    if frame["schema"] == 1:
        return True, None, None
    return False, None, frame["error"]


def _stop_process(process: subprocess.Popen[bytes], relay_id: str) -> None:
    # Killing docker exec alone leaves its container process running.
    try:
        cleanup = subprocess.run(
            ["docker", "exec", "-u1000", CONTAINER, "python3", "-c", STOP_OWN_PROBE, relay_id],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6,
        )
        if cleanup.returncode != 0:
            raise RuntimeError("ProbeCleanupFailed")
    finally:
        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=3)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)


def _run_child(
    path: Path,
    *,
    once: bool,
    stop: threading.Event,
) -> tuple[bool, str | None]:
    relay_id = uuid.uuid4().hex
    command = DOCKER_COMMAND + ["--relay-id", relay_id] + (["--once"] if once else [])
    try:
        probe = PROBE_PATH.read_bytes()
    except OSError as error:
        return False, error.__class__.__name__
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as error:
        return False, error.__class__.__name__
    assert process.stdin is not None
    assert process.stdout is not None
    try:
        process.stdin.write(probe)
        process.stdin.close()
    except (BrokenPipeError, OSError):
        pass

    success = False
    invalid: str | None = None
    reported_error: str | None = None
    buffer = bytearray()
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    try:
        eof = False
        while True:
            if stop.is_set():
                return success, "RelayStopped"
            events = selector.select(0.25)
            for _ in events:
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    eof = True
                    break
                buffer.extend(chunk)
                if len(buffer) > MAX_FRAME_BYTES and b"\n" not in buffer:
                    invalid = "FrameTooLarge"
                    return success, invalid
                while True:
                    newline = buffer.find(b"\n")
                    if newline < 0:
                        break
                    raw = bytes(buffer[:newline])
                    del buffer[:newline + 1]
                    valid_success, problem, frame_error = _process_line(path, raw)
                    success = success or valid_success
                    reported_error = frame_error or reported_error
                    if problem is not None:
                        invalid = problem
                        return success, invalid
            if eof:
                break
            if not events and process.poll() is not None:
                break
        if buffer:
            valid_success, invalid, frame_error = _process_line(path, bytes(buffer))
            success = success or valid_success
            reported_error = frame_error or reported_error
        return success, invalid or reported_error or ("ChildExited" if not once else None)
    finally:
        selector.close()
        process.stdout.close()
        _stop_process(process, relay_id)


def run_once(path: Path = OUTPUT_PATH) -> int:
    stop = threading.Event()
    success, problem = _run_child(path, once=True, stop=stop)
    if success:
        return 0
    write_error(path, problem or "ChildExited")
    return 1


def run_forever(path: Path = OUTPUT_PATH) -> int:
    stop = threading.Event()

    def request_stop(_signum: int, _frame: Any) -> None:
        stop.set()

    previous_term = signal.signal(signal.SIGTERM, request_stop)
    previous_int = signal.signal(signal.SIGINT, request_stop)
    delay = 0.5
    try:
        while not stop.is_set():
            success, problem = _run_child(path, once=False, stop=stop)
            if stop.is_set():
                write_error(path, "RelayStopped")
                return 0
            write_error(path, problem or "ChildExited")
            if success:
                delay = min(MAX_BACKOFF_SECONDS, delay * 2)
            else:
                delay = min(MAX_BACKOFF_SECONDS, max(0.5, delay * 2))
            stop.wait(delay)
        return 0
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)


def main() -> int:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    return run_once() if args.once else run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
