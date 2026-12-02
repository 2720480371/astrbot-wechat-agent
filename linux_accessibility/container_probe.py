from __future__ import annotations

import argparse
import glob
import json
import numbers
import os
from dataclasses import dataclass
import stat
import sys
import time
from typing import Any, Iterable

try:
    import dbus
except ImportError:
    dbus = None


TARGET = os.getenv("WECHAT_TARGET", "示例联系人").strip()
if not TARGET:
    raise ValueError("WECHAT_TARGET 不能为空")
SCHEMA = 1
REGISTRY_SERVICE = "org.a11y.atspi.Registry"
REGISTRY_ROOT = "/org/a11y/atspi/accessible/root"
ACCESSIBLE_INTERFACE = "org.a11y.atspi.Accessible"
COMPONENT_INTERFACE = "org.a11y.atspi.Component"
PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
BUS_GLOB = "/tmp/runtime-ubuntu/at-spi/bus_*"
MAX_NODES = 2400
DISCOVERY_SECONDS = 4.0
REBUILD_SECONDS = 10.0
POLL_SECONDS = 0.5


class BusUnavailable(RuntimeError):
    pass


class DiscoveryDeadline(RuntimeError):
    pass


class DiscoveryNodeLimit(RuntimeError):
    pass


class ApplicationAmbiguous(RuntimeError):
    pass


class ApplicationNotFound(RuntimeError):
    pass


class FrameAmbiguous(RuntimeError):
    pass


class MessageListAmbiguous(RuntimeError):
    pass


class MessageListNotFound(RuntimeError):
    pass


class HeaderAmbiguous(RuntimeError):
    pass


class HeaderNotFound(RuntimeError):
    pass


class EditorAmbiguous(RuntimeError):
    pass


class EditorNotFound(RuntimeError):
    pass


class InvalidRectangle(RuntimeError):
    pass


class InvalidReference(RuntimeError):
    pass


class EmptyMessageName(RuntimeError):
    pass


class ForeignMessageObject(RuntimeError):
    pass


class TargetMismatch(RuntimeError):
    pass


@dataclass(frozen=True)
class NodeRef:
    owner: str
    path: str


@dataclass(frozen=True)
class CachedTargets:
    application: NodeRef
    frame: NodeRef
    message_list: NodeRef
    header: NodeRef
    editor: NodeRef


@dataclass(frozen=True)
class DiscoveryNode:
    ref: NodeRef
    depth: int
    ancestors: tuple[str, ...]


def _as_sequence(value: Any) -> Iterable[Any]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)):
        raise InvalidReference
    try:
        return iter(value)
    except TypeError as error:
        raise InvalidReference from error


def parse_reference(value: Any) -> NodeRef:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise InvalidReference
    owner, path = value
    owner_text = str(owner)
    path_text = str(path)
    if not owner_text or not path_text.startswith("/"):
        raise InvalidReference
    return NodeRef(owner_text, path_text)


def parse_children(value: Any) -> list[NodeRef]:
    if isinstance(value, (tuple, list)) and len(value) == 2:
        owner, path = value
        if isinstance(owner, str) and isinstance(path, str) and path.startswith("/"):
            return [parse_reference(value)]
    return [parse_reference(item) for item in _as_sequence(value)]


def rectangle(value: Any) -> list[int]:
    try:
        parts = tuple(value)
    except TypeError as error:
        raise InvalidRectangle from error
    if len(parts) != 4:
        raise InvalidRectangle
    converted: list[int] = []
    for part in parts:
        if isinstance(part, bool) or not isinstance(part, numbers.Integral):
            raise InvalidRectangle
        converted.append(int(part))
    if converted[2] <= 0 or converted[3] <= 0:
        raise InvalidRectangle
    return converted


class AtspiReader:
    def __init__(self, bus: Any) -> None:
        if dbus is None:
            raise BusUnavailable
        self.bus = bus

    def _call(self, ref: NodeRef, interface: str, method: str,
              signature: str = "", arguments: tuple = ()) -> Any:
        return self.bus.call_blocking(
            ref.owner, ref.path, interface, method, signature, arguments, timeout=1,
        )

    def children(self, ref: NodeRef) -> list[NodeRef]:
        value = self._call(ref, ACCESSIBLE_INTERFACE, "GetChildren")
        return parse_children(value)

    def role(self, ref: NodeRef) -> str:
        value = self._call(ref, ACCESSIBLE_INTERFACE, "GetRoleName")
        return str(value)

    def name(self, ref: NodeRef) -> str:
        value = self._call(ref, PROPERTIES_INTERFACE, "Get", "ss", (ACCESSIBLE_INTERFACE, "Name"))
        return str(value)

    def extents(self, ref: NodeRef) -> list[int]:
        value = self._call(ref, COMPONENT_INTERFACE, "GetExtents", "u", (0,))
        return rectangle(value)


def _bus_addresses() -> list[str]:
    candidates: list[tuple[float, str]] = []
    for path in glob.glob(BUS_GLOB):
        try:
            mode = os.stat(path).st_mode
        except OSError:
            continue
        if not stat.S_ISSOCK(mode):
            continue
        try:
            modified = os.stat(path).st_mtime
        except OSError:
            continue
        candidates.append((modified, "unix:path=" + path))
    candidates.sort(reverse=True)
    return [address for _, address in candidates]


def connect_session_bus() -> Any:
    if dbus is None:
        raise BusUnavailable
    for address in _bus_addresses():
        try:
            return dbus.bus.BusConnection(address)
        except Exception:
            continue
    raise BusUnavailable


def _frame_for(
    frames: list[DiscoveryNode],
    candidates: list[DiscoveryNode],
) -> DiscoveryNode:
    common = set(candidates[0].ancestors)
    for candidate in candidates[1:]:
        common.intersection_update(candidate.ancestors)
    matching = [frame for frame in frames if frame.ref.path in common]
    if not matching:
        raise FrameAmbiguous
    shallowest = min(frame.depth for frame in matching)
    roots = [frame for frame in matching if frame.depth == shallowest]
    if len(roots) != 1:
        raise FrameAmbiguous
    return roots[0]


def discover_target(bus: Any) -> tuple[AtspiReader, CachedTargets]:
    reader = AtspiReader(bus)
    registry_root = NodeRef(REGISTRY_SERVICE, REGISTRY_ROOT)
    applications = reader.children(registry_root)
    matching_apps = [
        ref for ref in applications
        if reader.name(ref) == "wechat"
    ]
    if not matching_apps:
        raise ApplicationNotFound
    if len(matching_apps) != 1:
        raise ApplicationAmbiguous
    application = matching_apps[0]

    started = time.monotonic()
    visited: set[tuple[str, str]] = set()
    stack: list[tuple[NodeRef, int, tuple[str, ...]]] = [
        (application, 0, (application.path,))
    ]
    frames: list[DiscoveryNode] = []
    message_lists: list[DiscoveryNode] = []
    headers: list[DiscoveryNode] = []
    editors: list[DiscoveryNode] = []
    inspected = 0

    while stack:
        if time.monotonic() - started > DISCOVERY_SECONDS:
            raise DiscoveryDeadline
        ref, depth, ancestors = stack.pop()
        key = (ref.owner, ref.path)
        if key in visited:
            continue
        visited.add(key)
        inspected += 1
        if inspected > MAX_NODES:
            raise DiscoveryNodeLimit

        role = reader.role(ref)
        node = DiscoveryNode(ref, depth, ancestors)
        if role == "frame":
            frames.append(node)

        # Session and transcript subtrees are never traversed or read.
        if role == "list":
            list_name = reader.name(ref)
            if list_name in {"消息", "会话"}:
                if list_name == "消息":
                    message_lists.append(node)
                continue

        if role == "label":
            if reader.name(ref) == TARGET:
                headers.append(node)
                # A matching parent label is the outermost duplicate.
                continue
        elif role == "text" and reader.name(ref) == TARGET:
            editors.append(node)

        children = reader.children(ref)
        for child in reversed(children):
            stack.append((child, depth + 1, ancestors + (child.path,)))

    if not frames:
        raise FrameAmbiguous
    if not message_lists:
        raise MessageListNotFound
    if len(message_lists) != 1:
        raise MessageListAmbiguous
    if not headers:
        raise HeaderNotFound
    if len(headers) != 1:
        raise HeaderAmbiguous
    if not editors:
        raise EditorNotFound
    if len(editors) != 1:
        raise EditorAmbiguous

    message_list = message_lists[0]
    header = headers[0]
    editor = editors[0]
    frame = _frame_for(frames, [header, message_list, editor])

    frame_rect = reader.extents(frame.ref)
    message_rect = reader.extents(message_list.ref)
    reader.extents(header.ref)
    editor_rect = reader.extents(editor.ref)
    if editor_rect[1] < message_rect[1] + message_rect[3]:
        raise EditorNotFound
    if frame_rect[2] <= 0 or frame_rect[3] <= 0:
        raise FrameAmbiguous

    return reader, CachedTargets(
        application=application,
        frame=frame.ref,
        message_list=message_list.ref,
        header=header.ref,
        editor=editor.ref,
    )


def poll_target(reader: AtspiReader, cached: CachedTargets) -> dict[str, Any]:
    if reader.name(cached.application) != "wechat":
        raise TargetMismatch
    if reader.role(cached.frame) != "frame":
        raise TargetMismatch
    if reader.role(cached.message_list) != "list":
        raise TargetMismatch
    if reader.name(cached.message_list) != "消息":
        raise TargetMismatch
    if reader.role(cached.header) != "label":
        raise TargetMismatch
    if reader.name(cached.header) != TARGET:
        raise TargetMismatch
    if reader.role(cached.editor) != "text":
        raise TargetMismatch
    if reader.name(cached.editor) != TARGET:
        raise TargetMismatch

    root_rect = reader.extents(cached.frame)
    message_rect = reader.extents(cached.message_list)
    reader.extents(cached.header)
    editor_rect = reader.extents(cached.editor)
    if editor_rect[1] < message_rect[1] + message_rect[3]:
        raise TargetMismatch

    rows: list[dict[str, Any]] = []
    for row_ref in reader.children(cached.message_list):
        if row_ref.owner != cached.application.owner:
            raise ForeignMessageObject
        text = reader.name(row_ref)
        if not text.strip():
            raise EmptyMessageName
        rows.append({
            "text": text,
            "rect": reader.extents(row_ref),
            "object_path": row_ref.path,
        })

    return {
        "schema": SCHEMA,
        "target": TARGET,
        "captured_at": int(time.time()),
        "application_owner": cached.application.owner,
        "application_pid": int(reader._call(
            NodeRef("org.freedesktop.DBus", "/org/freedesktop/DBus"),
            "org.freedesktop.DBus", "GetConnectionUnixProcessID", "s",
            (cached.application.owner,),
        )),
        "root_rect": root_rect,
        "message_rect": message_rect,
        "rows": rows,
    }


def emit(value: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def emit_error(error: BaseException) -> None:
    emit({
        "schema": "error",
        "error": error.__class__.__name__,
        "captured_at": int(time.time()),
    })


def close_bus(bus: Any) -> None:
    if bus is None:
        return
    try:
        bus.close()
    except Exception:
        pass


def run(once: bool) -> int:
    bus: Any = None
    reader: AtspiReader | None = None
    cached: CachedTargets | None = None
    cached_at = 0.0

    while True:
        started = time.monotonic()
        try:
            if cached is None or started - cached_at >= REBUILD_SECONDS:
                close_bus(bus)
                bus = connect_session_bus()
                reader, cached = discover_target(bus)
                cached_at = time.monotonic()
            if reader is None or cached is None:
                raise TargetMismatch
            emit(poll_target(reader, cached))
            if once:
                return 0
        except Exception as error:
            if once:
                emit_error(error)
                return 1
            emit_error(error)
            cached = None
            reader = None
            close_bus(bus)
            bus = None

        delay = POLL_SECONDS - (time.monotonic() - started)
        if delay > 0:
            time.sleep(delay)


def main() -> int:
    global TARGET
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--relay-id", help=argparse.SUPPRESS)
    parser.add_argument("--target", default=TARGET)
    args = parser.parse_args()
    TARGET = args.target.strip()
    if not TARGET:
        parser.error("--target 不能为空")
    try:
        return run(args.once)
    except (BrokenPipeError, KeyboardInterrupt):
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
