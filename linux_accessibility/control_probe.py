from __future__ import annotations

import argparse
import glob
import json
import numbers
import os
import stat
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence

try:
    import dbus
except ImportError:
    dbus = None


SCHEMA = 1
MAX_NODES = 1500
MAX_DEPTH = 40
MAX_SECONDS = 6.0
DBUS_CALL_SECONDS = 1.0
MAX_JSON_BYTES = 512 * 1024
MAX_TEXT_CHARS = 8192
ROOT_TOLERANCE_PX = 3.0

REGISTRY_SERVICE = "org.a11y.atspi.Registry"
REGISTRY_ROOT = "/org/a11y/atspi/accessible/root"
ACCESSIBLE_INTERFACE = "org.a11y.atspi.Accessible"
COMPONENT_INTERFACE = "org.a11y.atspi.Component"
TEXT_INTERFACE = "org.a11y.atspi.Text"
PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
DBUS_SERVICE = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"
DBUS_INTERFACE = "org.freedesktop.DBus"
BUS_GLOB = "/tmp/runtime-ubuntu/at-spi/bus_*"
APPLICATION_NAME = "wechat"
MAIN_FRAME_NAME = "微信"

STATE_NAMES = (
    "invalid",
    "active",
    "armed",
    "busy",
    "checked",
    "collapsed",
    "defunct",
    "editable",
    "enabled",
    "expandable",
    "expanded",
    "focusable",
    "focused",
    "has_tooltip",
    "horizontal",
    "iconified",
    "modal",
    "multi_line",
    "multiselectable",
    "opaque",
    "pressed",
    "resizable",
    "selectable",
    "selected",
    "sensitive",
    "showing",
    "single_line",
    "stale",
    "transient",
    "vertical",
    "visible",
    "manages_descendants",
    "indeterminate_progress",
    "truncated",
    "required",
    "invalid_entry",
    "supports_autocompletion",
    "selectable_text",
    "is_default",
    "visited",
    "checkable",
    "has_popup",
    "read_only",
)


class ProbeError(RuntimeError):
    pass


class InvalidArgument(ProbeError):
    pass


class BusUnavailable(ProbeError):
    pass


class ApplicationNotFound(ProbeError):
    pass


class ApplicationAmbiguous(ProbeError):
    pass


class ApplicationPidMismatch(ProbeError):
    pass


class MainFrameNotFound(ProbeError):
    pass


class MainFrameAmbiguous(ProbeError):
    pass


class ScaleMismatch(ProbeError):
    pass


class RootNotFound(ProbeError):
    pass


class RootDeviation(ProbeError):
    pass


class RootAmbiguous(ProbeError):
    pass


class OutputTooLarge(ProbeError):
    pass


@dataclass(frozen=True)
class NodeRef:
    owner: str
    path: str


@dataclass(frozen=True)
class RootCandidate:
    name: str
    role: str
    object_path: str
    owner: str
    bounds: tuple[int, int, int, int]
    pid: int
    active: bool = False


@dataclass(frozen=True)
class RootMatch:
    candidate: RootCandidate
    scale: float


class TraversalEnded(Exception):
    pass


def _is_int(value: Any) -> bool:
    return isinstance(value, numbers.Integral) and not isinstance(value, bool)


def parse_rectangle(raw: str) -> tuple[int, int, int, int]:
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as error:
        raise InvalidArgument from error
    if not isinstance(value, list) or len(value) != 4:
        raise InvalidArgument
    if any(not _is_int(part) for part in value):
        raise InvalidArgument
    rectangle = tuple(int(part) for part in value)
    if rectangle[2] <= 0 or rectangle[3] <= 0:
        raise InvalidArgument
    return rectangle


def _physical_deviation(
    bounds: tuple[int, int, int, int],
    physical: tuple[int, int, int, int],
    scale: float,
) -> float:
    logical_edges = (
        bounds[0],
        bounds[1],
        bounds[0] + bounds[2],
        bounds[1] + bounds[3],
    )
    physical_edges = (
        physical[0],
        physical[1],
        physical[0] + physical[2],
        physical[1] + physical[3],
    )
    return max(
        abs(logical / scale - image)
        for logical, image in zip(logical_edges, physical_edges)
    )


def _matches_main_window_geometry(
    candidate: RootCandidate,
    main_window_rect: tuple[int, int, int, int],
    tolerance_px: float,
) -> bool:
    scale = candidate.bounds[2] / main_window_rect[2]
    return (
        scale > 0
        and _physical_deviation(candidate.bounds, main_window_rect, scale)
        <= tolerance_px
    )


def match_root(
    candidates: Sequence[RootCandidate],
    *,
    application_pid: int,
    expected_pid: int | None,
    window_rect: tuple[int, int, int, int],
    main_window_rect: tuple[int, int, int, int],
    main_frame_name: str = MAIN_FRAME_NAME,
    tolerance_px: float = ROOT_TOLERANCE_PX,
) -> RootMatch:
    if _is_int(application_pid) is False or int(application_pid) <= 0:
        raise ApplicationPidMismatch
    if expected_pid is not None:
        if not _is_int(expected_pid) or int(expected_pid) != int(application_pid):
            raise ApplicationPidMismatch
    if any(
        not _is_int(candidate.pid) or int(candidate.pid) != int(application_pid)
        for candidate in candidates
    ):
        raise ApplicationPidMismatch

    main_frames = [
        candidate
        for candidate in candidates
        if candidate.name == main_frame_name and candidate.role == "frame"
    ]
    if not main_frames:
        raise MainFrameNotFound
    if len(main_frames) > 1:
        main_frames = [
            frame
            for frame in main_frames
            if _matches_main_window_geometry(
                frame,
                main_window_rect,
                tolerance_px,
            )
        ]
        # Re-login can leave identical inactive main frames. They establish the
        # same scale; only a unique active root can disambiguate the target below.
        if not main_frames or len({frame.bounds for frame in main_frames}) != 1:
            raise MainFrameAmbiguous

    main = main_frames[0]
    scale = main.bounds[2] / main_window_rect[2]
    if scale <= 0:
        raise ScaleMismatch
    if abs(main.bounds[3] / main_window_rect[3] - scale) * main_window_rect[2] > tolerance_px:
        raise ScaleMismatch

    scored = [
        (_physical_deviation(candidate.bounds, window_rect, scale), candidate)
        for candidate in candidates
    ]
    matches = [candidate for deviation, candidate in scored if deviation <= tolerance_px]
    if len(matches) == 1:
        return RootMatch(matches[0], scale)
    if len(matches) > 1:
        active = [candidate for candidate in matches if candidate.active]
        if len(active) == 1:
            return RootMatch(active[0], scale)
        raise RootAmbiguous
    if scored:
        raise RootDeviation
    raise RootNotFound


def parse_reference(value: Any) -> NodeRef:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ProbeFailure
    owner = str(value[0])
    path = str(value[1])
    if not owner or not path.startswith("/"):
        raise ProbeFailure
    return NodeRef(owner, path)


def parse_children(value: Any) -> list[NodeRef]:
    if isinstance(value, (tuple, list)) and len(value) == 2:
        if isinstance(value[0], str) and isinstance(value[1], str):
            return [parse_reference(value)]
    try:
        return [parse_reference(item) for item in value]
    except (TypeError, ValueError) as error:
        raise ProbeFailure from error


class ProbeFailure(ProbeError):
    pass


class AtspiReader:
    def __init__(self, bus: Any, deadline: float | None = None) -> None:
        if dbus is None:
            raise BusUnavailable
        self.bus = bus
        self.deadline = deadline

    def call(
        self,
        ref: NodeRef,
        interface: str,
        method: str,
        signature: str = "",
        arguments: tuple[Any, ...] = (),
    ) -> Any:
        timeout = DBUS_CALL_SECONDS
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TraversalEnded
            timeout = min(timeout, remaining)
        return self.bus.call_blocking(
            ref.owner,
            ref.path,
            interface,
            method,
            signature,
            arguments,
            timeout=timeout,
        )

    def children(self, ref: NodeRef) -> list[NodeRef]:
        return parse_children(self.call(ref, ACCESSIBLE_INTERFACE, "GetChildren"))

    def role(self, ref: NodeRef) -> str:
        return str(self.call(ref, ACCESSIBLE_INTERFACE, "GetRoleName"))

    def name(self, ref: NodeRef) -> str:
        return str(self.call(
            ref,
            PROPERTIES_INTERFACE,
            "Get",
            "ss",
            (ACCESSIBLE_INTERFACE, "Name"),
        ))

    def interfaces(self, ref: NodeRef) -> list[str]:
        value = self.call(ref, ACCESSIBLE_INTERFACE, "GetInterfaces")
        return sorted({str(item) for item in value})

    def states(self, ref: NodeRef) -> list[str]:
        value = self.call(ref, ACCESSIBLE_INTERFACE, "GetState")
        words: list[int] = []
        for part in value:
            if _is_int(part):
                words.append(int(part))
            else:
                words.extend(int(word) for word in part)
        names: list[str] = []
        for index, state_name in enumerate(STATE_NAMES):
            word = words[index // 32] if index // 32 < len(words) else 0
            if word & (1 << (index % 32)):
                names.append(state_name)
        return names

    def bounds(self, ref: NodeRef) -> tuple[int, int, int, int] | None:
        value = self.call(ref, COMPONENT_INTERFACE, "GetExtents", "u", (0,))
        if not isinstance(value, (tuple, list)) or len(value) != 4:
            return None
        if any(not _is_int(part) for part in value):
            return None
        return tuple(int(part) for part in value)

    def text(self, ref: NodeRef) -> str:
        return str(self.call(ref, TEXT_INTERFACE, "GetText", "ii", (0, -1)))


def _bus_addresses() -> list[str]:
    candidates: list[tuple[float, str]] = []
    for path in glob.glob(BUS_GLOB):
        try:
            status = os.stat(path)
        except OSError:
            continue
        if not stat.S_ISSOCK(status.st_mode):
            continue
        candidates.append((status.st_mtime, "unix:path=" + path))
    candidates.sort(reverse=True)
    return [address for _, address in candidates]


def _connect(address: str) -> Any:
    if dbus is None:
        raise BusUnavailable
    try:
        return dbus.bus.BusConnection(address)
    except Exception as error:
        raise BusUnavailable from error


def _application_pid(reader: AtspiReader, application: NodeRef) -> int:
    try:
        value = reader.call(
            NodeRef(DBUS_SERVICE, DBUS_PATH),
            DBUS_INTERFACE,
            "GetConnectionUnixProcessID",
            "s",
            (application.owner,),
        )
    except TraversalEnded:
        raise
    except Exception as error:
        raise ProbeFailure from error
    if not _is_int(value) or int(value) <= 0:
        raise ProbeFailure
    return int(value)


def _find_application(reader: AtspiReader, expected_pid: int | None) -> tuple[NodeRef, int]:
    registry = NodeRef(REGISTRY_SERVICE, REGISTRY_ROOT)
    applications = [
        ref
        for ref in reader.children(registry)
        if reader.name(ref) == APPLICATION_NAME
    ]
    if not applications:
        raise ApplicationNotFound

    applications_with_pid = [
        (application, _application_pid(reader, application))
        for application in applications
    ]
    if expected_pid is not None:
        applications_with_pid = [
            item for item in applications_with_pid if item[1] == expected_pid
        ]
        if not applications_with_pid:
            raise ApplicationPidMismatch
    if len(applications_with_pid) != 1:
        raise ApplicationAmbiguous
    return applications_with_pid[0]


def _read_direct_candidates(
    reader: AtspiReader,
    application: NodeRef,
    application_pid: int,
) -> list[RootCandidate]:
    candidates: list[RootCandidate] = []
    for child in reader.children(application):
        if child.owner != application.owner:
            continue
        try:
            role = reader.role(child)
            name = reader.name(child)
            if COMPONENT_INTERFACE not in reader.interfaces(child):
                continue
            bounds = reader.bounds(child)
            states = reader.states(child)
        except TraversalEnded:
            raise
        except Exception as error:
            raise ProbeFailure from error
        if bounds is None or bounds[2] <= 0 or bounds[3] <= 0:
            continue
        candidates.append(RootCandidate(
            name=name,
            role=role,
            object_path=child.path,
            owner=child.owner,
            bounds=bounds,
            pid=application_pid,
            active="active" in states,
        ))
    return candidates


def _select_on_bus(
    address: str,
    *,
    expected_pid: int | None,
    window_rect: tuple[int, int, int, int],
    main_window_rect: tuple[int, int, int, int],
    deadline: float,
) -> tuple[Any, AtspiReader, NodeRef, int, RootMatch]:
    bus = _connect(address)
    reader = AtspiReader(bus, deadline=deadline)
    try:
        application, application_pid = _find_application(reader, expected_pid)
        candidates = _read_direct_candidates(reader, application, application_pid)
        match = match_root(
            candidates,
            application_pid=application_pid,
            expected_pid=expected_pid,
            window_rect=window_rect,
            main_window_rect=main_window_rect,
        )
        return bus, reader, application, application_pid, match
    except Exception:
        close_bus(bus)
        raise


def _optional(
    traversal: "Traversal",
    callback: Callable[[], Any],
    default: Any,
) -> Any:
    try:
        return callback()
    except TraversalEnded:
        traversal.truncated = True
        return default
    except Exception:
        traversal.truncated = True
        return default


class Traversal:
    def __init__(
        self,
        reader: AtspiReader,
        application: NodeRef,
        deadline: float,
    ) -> None:
        self.reader = reader
        self.application = application
        self.deadline = deadline
        self.reader.deadline = self.deadline
        self.nodes = 0
        self.truncated = False

    def expired(self) -> bool:
        if time.monotonic() >= self.deadline:
            self.truncated = True
            return True
        return False

    def visit(self, ref: NodeRef, depth: int) -> dict[str, Any] | None:
        if self.expired() or self.nodes >= MAX_NODES:
            self.truncated = True
            return None
        self.nodes += 1

        role = _optional(self, lambda: self.reader.role(ref), "")
        name = _optional(self, lambda: self.reader.name(ref), "")
        interfaces = _optional(self, lambda: self.reader.interfaces(ref), [])
        states = _optional(self, lambda: self.reader.states(ref), [])
        bounds = None
        if COMPONENT_INTERFACE in interfaces:
            bounds = _optional(self, lambda: self.reader.bounds(ref), None)
        visible = bool(
            bounds is not None
            and bounds[2] > 0
            and bounds[3] > 0
            and "visible" in states
            and "showing" in states
        )

        node: dict[str, Any] = {
            "name": name,
            "role": role,
            "object_path": ref.path,
            "owner": ref.owner,
            "bounds": list(bounds) if bounds is not None else None,
            "visible": visible,
            "interfaces": interfaces,
            "states": states,
        }
        if TEXT_INTERFACE in interfaces:
            text = _optional(self, lambda: self.reader.text(ref), "")
            if len(text) > MAX_TEXT_CHARS:
                self.truncated = True
                text = text[:MAX_TEXT_CHARS]
            node["text"] = text

        children = _optional(self, lambda: self.reader.children(ref), [])
        if depth >= MAX_DEPTH:
            if children:
                self.truncated = True
            return node

        output_children: list[dict[str, Any]] = []
        for child in children:
            if child.owner != self.application.owner:
                self.truncated = True
                continue
            if self.expired() or self.nodes >= MAX_NODES:
                self.truncated = True
                break
            item = self.visit(child, depth + 1)
            if item is not None:
                output_children.append(item)
        if output_children:
            node["children"] = output_children
        return node


def _json_bytes(value: dict[str, Any], newline: bool = False) -> int:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return len(payload) + (1 if newline else 0)


def _limited_tree(tree: dict[str, Any], limit: int) -> tuple[dict[str, Any], bool]:
    state = {"remaining": limit, "cut": False}

    def copy(node: dict[str, Any]) -> dict[str, Any] | None:
        if state["remaining"] <= 0:
            state["cut"] = True
            return None
        state["remaining"] -= 1
        result = {key: value for key, value in node.items() if key != "children"}
        children = node.get("children", [])
        kept: list[dict[str, Any]] = []
        for child in children:
            item = copy(child)
            if item is None:
                state["cut"] = True
                break
            kept.append(item)
        if kept:
            result["children"] = kept
        elif children:
            state["cut"] = True
        return result

    copied = copy(tree)
    if copied is None:
        raise OutputTooLarge
    return copied, bool(state["cut"])


def fit_output(
    *,
    application_pid: int,
    logical_bounds: tuple[int, int, int, int],
    scale: float,
    tree: dict[str, Any],
    truncated: bool,
) -> dict[str, Any]:
    output = {
        "schema": SCHEMA,
        "application_pid": application_pid,
        "logical_bounds": list(logical_bounds),
        "scale": scale,
        "tree": tree,
        "truncated": truncated,
    }
    if _json_bytes(output, newline=True) <= MAX_JSON_BYTES:
        return output

    node_count = sum(1 for _ in _walk_nodes(tree))
    low = 1
    high = node_count
    best: dict[str, Any] | None = None
    while low <= high:
        middle = (low + high) // 2
        limited, limited_was_cut = _limited_tree(tree, middle)
        candidate = {
            "schema": SCHEMA,
            "application_pid": application_pid,
            "logical_bounds": list(logical_bounds),
            "scale": scale,
            "tree": limited,
            "truncated": bool(truncated or limited_was_cut),
        }
        if _json_bytes(candidate, newline=True) <= MAX_JSON_BYTES:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    if best is None:
        raise OutputTooLarge
    return best


def _walk_nodes(tree: dict[str, Any]) -> Iterable[dict[str, Any]]:
    yield tree
    for child in tree.get("children", []):
        yield from _walk_nodes(child)


def probe(
    *,
    window_rect: tuple[int, int, int, int],
    main_window_rect: tuple[int, int, int, int],
    expected_pid: int | None,
) -> dict[str, Any]:
    deadline = time.monotonic() + MAX_SECONDS
    addresses = _bus_addresses()
    if not addresses:
        raise BusUnavailable

    failures: list[type[ProbeError]] = []
    for address in addresses:
        try:
            bus, reader, application, application_pid, match = _select_on_bus(
                address,
                expected_pid=expected_pid,
                window_rect=window_rect,
                main_window_rect=main_window_rect,
                deadline=deadline,
            )
        except TraversalEnded:
            failures.append(ProbeFailure)
            break
        except ProbeError as error:
            failures.append(error.__class__)
            continue
        except Exception:
            failures.append(ProbeFailure)
            continue

        try:
            traversal = Traversal(reader, application, deadline)
            tree = traversal.visit(NodeRef(
                match.candidate.owner,
                match.candidate.object_path,
            ), 0)
            if tree is None:
                if traversal.expired():
                    raise ProbeFailure
                raise OutputTooLarge
            return fit_output(
                application_pid=application_pid,
                logical_bounds=match.candidate.bounds,
                scale=match.scale,
                tree=tree,
                truncated=traversal.truncated,
            )
        finally:
            close_bus(bus)

    for category in (
        ApplicationAmbiguous,
        MainFrameAmbiguous,
        RootAmbiguous,
        MainFrameNotFound,
        ScaleMismatch,
        RootDeviation,
        RootNotFound,
        ApplicationPidMismatch,
        ApplicationNotFound,
    ):
        if category in failures:
            raise category
    if failures:
        raise failures[0]
    raise ApplicationNotFound


def emit(value: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
    ) + "\n")
    sys.stdout.flush()


def close_bus(bus: Any) -> None:
    try:
        bus.close()
    except Exception:
        pass


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise InvalidArgument


def main() -> int:
    parser = _ArgumentParser(add_help=True)
    parser.add_argument("--window-rect", required=True)
    parser.add_argument("--main-window-rect", required=True)
    parser.add_argument("--application-pid", type=int)
    try:
        args = parser.parse_args()
        if args.application_pid is not None and args.application_pid <= 0:
            raise InvalidArgument
        result = probe(
            window_rect=parse_rectangle(args.window_rect),
            main_window_rect=parse_rectangle(args.main_window_rect),
            expected_pid=args.application_pid,
        )
        emit(result)
        return 0
    except BrokenPipeError:
        return 0
    except ProbeError as error:
        emit({"schema": SCHEMA, "error": error.__class__.__name__})
        return 1
    except Exception:
        emit({"schema": SCHEMA, "error": "ProbeFailure"})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
