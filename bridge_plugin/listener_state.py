from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any


STATE_VERSION = 1
MAX_PROCESSED_MESSAGES = 100
MAX_ERROR_LENGTH = 500


class ListenerStateError(Exception):
    """Base exception for listener state errors."""


class StateVersionError(ListenerStateError, ValueError):
    """Raised when the persisted state version is unsupported."""


class StateFormatError(ListenerStateError, ValueError):
    """Raised when persisted state does not match the expected schema."""


class PendingSendError(ListenerStateError):
    """Base exception for a pending send transition."""


class PendingSendExistsError(PendingSendError):
    """Raised when a second send is started before the first is confirmed."""


class NoPendingSendError(PendingSendError):
    """Raised when confirmation has no persisted pending send."""


class PendingReplyMismatchError(PendingSendError):
    """Raised when confirmation uses a different reply."""


class ReplyNotVisibleError(ListenerStateError):
    """Raised when a pending reply is not in the newly visible tail."""


_SENSITIVE_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passwd|pwd|token|secret|api[_-]?key|custom_user)"
    r"(\s*[:=]\s*)([^\s,;]+)"
)
_AUTHORIZATION = re.compile(
    r"(?i)\bauthorization\s*[:=]\s*(?:basic|bearer)?\s*[^\s,;]+"
)
_URL_CREDENTIALS = re.compile(r"(?i)\b(https?://[^/\s:@]+:)[^@\s]+@")


def _sanitize_error(message: str) -> str:
    safe = _SENSITIVE_ASSIGNMENT.sub(r"\1\2[REDACTED]", message)
    safe = _AUTHORIZATION.sub("authorization=[REDACTED]", safe)
    safe = _URL_CREDENTIALS.sub(r"\1[REDACTED]@", safe)
    safe = safe.strip()
    if not safe:
        raise ValueError("failure message must not be empty")
    return safe[:MAX_ERROR_LENGTH]


def _validate_messages(messages: list[str], name: str = "messages") -> list[str]:
    if not isinstance(messages, list):
        raise TypeError(f"{name} must be a list[str]")
    for index, message in enumerate(messages):
        if not isinstance(message, str):
            raise TypeError(f"{name}[{index}] must be a str")
    return list(messages)


def _tail(messages: list[str]) -> list[str]:
    return messages[-MAX_PROCESSED_MESSAGES:]


def _overlap_size(previous: list[str], current: list[str]) -> int:
    for size in range(min(len(previous), len(current)), -1, -1):
        if size == 0:
            return 0
        if previous[-size:] == current[:size]:
            return size
    raise AssertionError("zero-sized overlap must always match")


class ListenerState:
    """Persistent visible-message cursor and send state machine.

    ``candidates`` is observational except when a fresh state has no anchor:
    that first call records the currently visible history as the baseline.
    A caller must explicitly commit observations or enter a pending send.
    """

    version = STATE_VERSION
    max_processed_messages = MAX_PROCESSED_MESSAGES

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._state = self._load()

    @property
    def initialized(self) -> bool:
        with self._lock:
            return self._state["initialized"]

    @property
    def processed_messages(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._state["processed_messages"])

    @property
    def pending(self) -> dict[str, Any] | None:
        with self._lock:
            return copy.deepcopy(self._state["pending"])

    @property
    def last_reply(self) -> str | None:
        with self._lock:
            return self._state["last_reply"]

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._state["last_error"]

    @property
    def anchor(self) -> str | None:
        with self._lock:
            return self._state["anchor"]

    def seed_anchor(self, anchor: str) -> None:
        """Set a test-send anchor before the first cursor commit."""
        if not isinstance(anchor, str) or not anchor:
            raise ValueError("anchor must be a non-empty str")
        with self._lock:
            if self._state["initialized"] or self._state["processed_messages"]:
                raise ListenerStateError(
                    "anchor can only be set before the first cursor commit"
                )
            next_state = copy.deepcopy(self._state)
            next_state["anchor"] = anchor
            self._replace_state(next_state)

    def candidates(self, messages: list[str]) -> list[str]:
        """Return messages after the recorded cursor without committing them."""
        current = _validate_messages(messages)
        with self._lock:
            if not self._state["initialized"]:
                anchor = self._state["anchor"]
                if anchor is None:
                    baseline = copy.deepcopy(self._state)
                    baseline["initialized"] = True
                    baseline["processed_messages"] = _tail(current)
                    self._replace_state(baseline)
                    return []

                anchor_index = self._last_index(current, anchor)
                if anchor_index is None:
                    return []
                return current[anchor_index + 1 :]

            previous = self._state["processed_messages"]
            overlap = _overlap_size(previous, current)
            return current[overlap:]

    def commit_observed(self, messages: list[str]) -> None:
        """Commit a fully processed visible-message cursor."""
        current = _validate_messages(messages)
        with self._lock:
            self._require_no_pending()
            next_state = copy.deepcopy(self._state)
            next_state.update(
                initialized=True,
                processed_messages=_tail(current),
                anchor=None,
                last_error=None,
            )
            self._replace_state(next_state)

    def start_send(
        self,
        messages: list[str],
        reply: str,
        incoming: list[str],
        *,
        processed_messages: list[str] | None = None,
    ) -> None:
        """Persist a pending send before the caller presses the send key."""
        current = _validate_messages(messages)
        checked_reply = self._validate_reply(reply)
        checked_incoming = _validate_messages(incoming, "incoming")
        checked_processed = None
        if processed_messages is not None:
            checked_processed = _validate_messages(
                processed_messages,
                "processed_messages",
            )
            if (
                not checked_processed
                or len(checked_processed) > len(current)
                or current[: len(checked_processed)] != checked_processed
            ):
                raise ValueError(
                    "processed_messages must be a non-empty prefix of messages"
                )
        with self._lock:
            self._require_no_pending()
            pending_messages = _tail(current)
            pending = {
                "messages": pending_messages,
                "reply": checked_reply,
                "incoming": checked_incoming,
            }
            cursor = pending_messages
            if checked_processed is not None:
                cursor = _tail(checked_processed)
                pending["processed_messages"] = cursor
            next_state = copy.deepcopy(self._state)
            next_state.update(
                initialized=True,
                processed_messages=cursor,
                anchor=None,
                pending=pending,
                last_error=None,
            )
            self._replace_state(next_state)

    def confirm_sent(
        self, messages: list[str], reply: str, *, preserve_unprocessed: bool = False,
    ) -> None:
        """Confirm that the exact reply appeared after the pending cursor."""
        current = _validate_messages(messages)
        checked_reply = self._validate_reply(reply)
        with self._lock:
            pending = self._state["pending"]
            if pending is None:
                raise NoPendingSendError("there is no pending send to confirm")
            if pending["reply"] != checked_reply:
                raise PendingReplyMismatchError(
                    "reply does not match the pending send"
                )

            pending_messages = pending["messages"]
            overlap = _overlap_size(pending_messages, current)
            if pending_messages and overlap == 0:
                raise ReplyNotVisibleError(
                    "visible messages no longer overlap the pending cursor"
                )
            if checked_reply not in current[overlap:]:
                raise ReplyNotVisibleError(
                    "reply is not present in the newly visible tail"
                )

            if "processed_messages" in pending or preserve_unprocessed:
                processed_messages = pending.get("processed_messages", pending_messages)
                if (
                    processed_messages == pending_messages
                    and current[overlap : overlap + 1] == [checked_reply]
                ):
                    processed_messages = current[: overlap + 1]
            else:
                processed_messages = current

            next_state = copy.deepcopy(self._state)
            next_state.update(
                initialized=True,
                processed_messages=_tail(processed_messages),
                anchor=None,
                pending=None,
                last_reply=checked_reply,
                last_error=None,
            )
            self._replace_state(next_state)

    def record_failure(self, message: str) -> None:
        """Persist a sanitized pause reason without moving the cursor."""
        if not isinstance(message, str):
            raise TypeError("failure message must be a str")
        safe_message = _sanitize_error(message)
        with self._lock:
            next_state = copy.deepcopy(self._state)
            next_state["last_error"] = safe_message
            self._replace_state(next_state)

    def _validate_reply(self, reply: str) -> str:
        if not isinstance(reply, str):
            raise TypeError("reply must be a str")
        if not reply:
            raise ValueError("reply must not be empty")
        return reply

    def _require_no_pending(self) -> None:
        if self._state["pending"] is not None:
            raise PendingSendExistsError(
                "a pending send must be manually verified and confirmed"
            )

    @staticmethod
    def _last_index(messages: list[str], target: str) -> int | None:
        for index in range(len(messages) - 1, -1, -1):
            if messages[index] == target:
                return index
        return None

    def _replace_state(self, next_state: dict[str, Any]) -> None:
        self._write(next_state)
        self._state = next_state

    def _default_state(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "initialized": False,
            "processed_messages": [],
            "anchor": None,
            "pending": None,
            "last_reply": None,
            "last_error": None,
        }

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return self._default_state()
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                loaded = json.load(handle)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise StateFormatError("listener state JSON could not be read") from exc
        return self._validate_state(loaded)

    def _validate_state(self, loaded: Any) -> dict[str, Any]:
        if not isinstance(loaded, dict):
            raise StateFormatError("listener state must be a JSON object")
        if loaded.get("version") != STATE_VERSION:
            raise StateVersionError(
                f"unsupported listener state version: {loaded.get('version')!r}"
            )

        state = self._default_state()
        initialized = loaded.get("initialized")
        processed = loaded.get("processed_messages")
        anchor = loaded.get("anchor")
        pending = loaded.get("pending")
        last_reply = loaded.get("last_reply")
        last_error = loaded.get("last_error")
        if not isinstance(initialized, bool):
            raise StateFormatError("initialized must be a bool")
        if not isinstance(processed, list) or not all(
            isinstance(item, str) for item in processed
        ):
            raise StateFormatError("processed_messages must be a list[str]")
        if anchor is not None and (not isinstance(anchor, str) or not anchor):
            raise StateFormatError("anchor must be null or a non-empty str")
        if last_reply is not None and not isinstance(last_reply, str):
            raise StateFormatError("last_reply must be null or a str")
        if last_error is not None and not isinstance(last_error, str):
            raise StateFormatError("last_error must be null or a str")

        state.update(
            initialized=initialized,
            processed_messages=_tail(processed),
            anchor=anchor,
            last_reply=last_reply,
            last_error=last_error,
        )
        if pending is not None:
            state["pending"] = self._validate_pending(pending)
        return state

    def _validate_pending(self, pending: Any) -> dict[str, Any]:
        if not isinstance(pending, dict):
            raise StateFormatError("pending must be null or a JSON object")
        messages = _validate_messages(
            pending.get("messages"),
            "pending.messages",
        )
        reply = pending.get("reply")
        if not isinstance(reply, str) or not reply:
            raise StateFormatError("pending.reply must be a non-empty str")
        incoming = _validate_messages(
            pending.get("incoming"),
            "pending.incoming",
        )
        checked = {
            "messages": _tail(messages),
            "reply": reply,
            "incoming": incoming,
        }
        if "processed_messages" in pending:
            processed_messages = _validate_messages(
                pending["processed_messages"],
                "pending.processed_messages",
            )
            if not processed_messages:
                raise StateFormatError(
                    "pending.processed_messages must be a non-empty list[str]"
                )
            checked["processed_messages"] = _tail(processed_messages)
        return checked

    def _write(self, state: dict[str, Any]) -> None:
        checked = self._validate_state(state)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
                json.dump(
                    checked,
                    handle,
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, self.path)
            temporary_path = None
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink()
                except FileNotFoundError:
                    pass
