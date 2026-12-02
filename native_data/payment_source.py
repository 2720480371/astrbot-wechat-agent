"""Incremental, read-only payment notification message feeds."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from collections.abc import Mapping
from typing import Any

try:
    from .message_store import (
        MAX_DECOMPRESSED_BYTES,
        MAX_MESSAGE_LIMIT,
        CompressionLimitExceeded,
        DatabaseQueryError,
        DatabaseSnapshotError,
        NativeDataError,
        SelfUsernameMismatch,
        _decode_text_message,
        _stable_int,
    )
except ImportError:
    from message_store import (
        MAX_DECOMPRESSED_BYTES,
        MAX_MESSAGE_LIMIT,
        CompressionLimitExceeded,
        DatabaseQueryError,
        DatabaseSnapshotError,
        NativeDataError,
        SelfUsernameMismatch,
        _decode_text_message,
        _stable_int,
    )


# Optional public-account feeds are selected by each deployment, never copied from a live account.
PAYMENT_SOURCES = tuple(
    item.strip() for item in os.getenv('WECHAT_PAYMENT_SOURCES', 'notifymessage').split(',')
    if item.strip()
)

_SOURCE_TABLES = {
    username: "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()
    for username in PAYMENT_SOURCES
}
_SOURCE_BY_TABLE = {table: username for username, table in _SOURCE_TABLES.items()}
_MESSAGE_DB_RE = re.compile(r"^message/(?:message|biz_message)_[0-9]+\.db$")
_SOURCE_KEY_RE = re.compile(
    r"^message/(?:message|biz_message)_[0-9]+\.db:(Msg_[0-9a-f]{32})$"
)
_CURSOR_MAX = (1 << 63) - 1
_REQUIRED_COLUMNS = {
    "local_id",
    "server_id",
    "sort_seq",
    "real_sender_id",
    "create_time",
    "message_content",
    "compress_content",
    "WCDB_CT_message_content",
}


class PaymentRequestError(NativeDataError):
    error = "InvalidRequest"
    detail = "支付消息请求无效"


class PaymentCursorError(PaymentRequestError):
    error = "InvalidCursor"
    detail = "支付消息游标无效"


class PaymentRolloverError(PaymentCursorError):
    detail = "支付消息数据库已回退或重建"


class PaymentSchemaError(DatabaseQueryError):
    error = "PaymentSchemaError"
    detail = "支付消息数据库结构不受支持"


def _validate_request(cursors: Any, limit: Any) -> None:
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_MESSAGE_LIMIT
    ):
        raise PaymentRequestError(f"limit 必须为 1 到 {MAX_MESSAGE_LIMIT}")
    if cursors is None:
        return
    if not isinstance(cursors, Mapping):
        raise PaymentRequestError("cursors 必须是对象")
    for source_key, cursor in cursors.items():
        if not isinstance(source_key, str):
            raise PaymentCursorError("cursor source key 必须是字符串")
        match = _SOURCE_KEY_RE.fullmatch(source_key)
        if match is None or match.group(1) not in _SOURCE_BY_TABLE:
            raise PaymentCursorError("cursor source key 无效")
        if not isinstance(cursor, list) or len(cursor) != 3:
            raise PaymentCursorError("cursor 必须是 3 个非负整数")
        if any(
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= _CURSOR_MAX
            for value in cursor
        ):
            raise PaymentCursorError("cursor 必须是 3 个非负整数")


def _message_relatives(store: Any) -> list[str]:
    directory = store.root / "message"
    if not directory.exists():
        return []
    if not directory.is_dir():
        raise DatabaseSnapshotError("message 不是数据库目录")
    try:
        entries = list(directory.iterdir())
    except OSError:
        raise DatabaseSnapshotError("无法枚举消息数据库") from None
    relatives = []
    for entry in entries:
        relative = f"message/{entry.name}"
        if _MESSAGE_DB_RE.fullmatch(relative) is None:
            continue
        try:
            if not entry.is_file():
                continue
        except OSError:
            raise DatabaseSnapshotError(f"无法读取数据库：{relative}") from None
        if entry.parent != directory:
            raise DatabaseSnapshotError(f"数据库路径无效：{relative}")
        relatives.append(relative)
    return sorted(relatives)


def _name_map(
    connection: sqlite3.Connection,
    relative: str,
) -> tuple[dict[int, str], set[str]]:
    try:
        rows = connection.execute(
            "SELECT rowid, user_name, is_session FROM Name2Id ORDER BY rowid"
        ).fetchall()
    except sqlite3.Error:
        raise PaymentSchemaError(f"{relative} 缺少 Name2Id 映射") from None
    names: dict[int, str] = {}
    for rowid, user_name, _is_session in rows:
        row_number = _stable_int(rowid)
        if row_number is None or row_number < 0 or not isinstance(user_name, str):
            raise PaymentSchemaError(f"{relative} 的 Name2Id 映射无效")
        names[row_number] = user_name
    return names, set(names.values())


def _table_names(connection: sqlite3.Connection, relative: str) -> set[str]:
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    except sqlite3.Error:
        raise PaymentSchemaError(f"{relative} 无法读取表结构") from None
    return {name for (name,) in rows if isinstance(name, str)}


def _validate_table(
    connection: sqlite3.Connection,
    relative: str,
    table: str,
) -> None:
    try:
        rows = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
    except sqlite3.Error:
        raise PaymentSchemaError(f"{relative}:{table} 结构不可读") from None
    columns = {row[1] for row in rows if len(row) >= 2 and isinstance(row[1], str)}
    if not _REQUIRED_COLUMNS.issubset(columns):
        raise PaymentSchemaError(f"{relative}:{table} 缺少必需字段")
    try:
        connection.execute(
            f'SELECT sort_seq, local_id, rowid FROM "{table}" LIMIT 0'
        ).fetchall()
    except sqlite3.Error:
        raise PaymentSchemaError(f"{relative}:{table} 不支持增量游标") from None


def _discover_sources(store: Any) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    for relative in _message_relatives(store):
        with store._snapshot(relative) as connection:
            names, usernames = _name_map(connection, relative)
            if store.self_username not in usernames:
                raise SelfUsernameMismatch
            tables = _table_names(connection, relative)
            for username in PAYMENT_SOURCES:
                table = _SOURCE_TABLES[username]
                if username not in usernames or table not in tables:
                    continue
                _validate_table(connection, relative, table)
                sources.append(
                    {
                        "relative": relative,
                        "table": table,
                        "username": username,
                        "key": f"{relative}:{table}",
                        "names": names,
                    }
                )
    return sorted(sources, key=lambda source: source["key"])


def _cursor(value: Any, relative: str, table: str) -> tuple[int, int, int]:
    if not isinstance(value, (tuple, list)) or len(value) != 3:
        raise PaymentSchemaError(f"{relative}:{table} 包含无效游标数据")
    numbers = tuple(_stable_int(part) for part in value)
    if any(number is None or not 0 <= number <= _CURSOR_MAX for number in numbers):
        raise PaymentSchemaError(f"{relative}:{table} 包含无效游标数据")
    return numbers  # type: ignore[return-value]


def _highest_cursor(
    connection: sqlite3.Connection,
    relative: str,
    table: str,
) -> tuple[int, int, int] | None:
    try:
        row = connection.execute(
            f'''SELECT sort_seq, local_id, rowid
                FROM "{table}"
                ORDER BY sort_seq DESC, local_id DESC, rowid DESC
                LIMIT 1'''
        ).fetchone()
    except sqlite3.Error:
        raise PaymentSchemaError(f"{relative}:{table} 无法读取游标") from None
    if row is None:
        return None
    return _cursor(row, relative, table)


def _page_rows(
    connection: sqlite3.Connection,
    relative: str,
    table: str,
    cursor: tuple[int, int, int],
    limit: int,
) -> list[tuple[Any, ...]]:
    sort_seq, local_id, rowid = cursor
    params = (sort_seq, sort_seq, local_id, sort_seq, local_id, rowid, limit)
    try:
        return connection.execute(
            f'''SELECT local_id, sort_seq, rowid, server_id, real_sender_id,
                       create_time, message_content, compress_content,
                       WCDB_CT_message_content
                FROM "{table}"
                WHERE sort_seq > ?
                   OR (sort_seq = ? AND local_id > ?)
                   OR (sort_seq = ? AND local_id = ? AND rowid > ?)
                ORDER BY sort_seq ASC, local_id ASC, rowid ASC
                LIMIT ?''',
            params,
        ).fetchall()
    except sqlite3.Error:
        raise DatabaseQueryError(f"无法查询 {relative}:{table}") from None


def _message(
    row: tuple[Any, ...],
    source: Mapping[str, Any],
    store: Any,
) -> dict[str, Any]:
    (
        local_id,
        sort_seq,
        rowid,
        server_id,
        real_sender_id,
        create_time,
        message_content,
        compress_content,
        compression_type,
    ) = row
    _cursor((sort_seq, local_id, rowid), source["relative"], source["table"])
    sender_id = _stable_int(real_sender_id)
    sender = source["names"].get(sender_id) if sender_id is not None else None
    if sender == store.self_username:
        direction = "outgoing"
    elif sender is None:
        direction = "unknown"
    else:
        direction = "incoming"
    xml = _decode_text_message(message_content, compress_content, compression_type)
    if len(xml.encode("utf-8")) > MAX_DECOMPRESSED_BYTES:
        raise CompressionLimitExceeded
    server_number = _stable_int(server_id)
    message_id = (
        str(server_number)
        if server_number is not None and server_number > 0
        else f"{source['relative']}:{source['table']}:{local_id}"
    )
    return {
        "id": message_id,
        "local_id": local_id,
        "server_id": server_number,
        "sort_seq": sort_seq,
        "created_at": create_time,
        "sender": sender,
        "direction": direction,
        "session": source["username"],
        "source_db": source["relative"],
        "xml": xml,
    }


def payment_messages(
    store: Any,
    *,
    cursors: Mapping[str, list[int]] | None = None,
    limit: int = MAX_MESSAGE_LIMIT,
) -> dict[str, Any]:
    """Read one bounded incremental page from each fixed payment source table."""

    _validate_request(cursors, limit)
    sources = _discover_sources(store)
    known_sources = {source["key"]: source for source in sources}
    if cursors is not None:
        unknown = set(cursors) - set(known_sources)
        if unknown:
            raise PaymentCursorError("cursor source key 不属于当前固定来源")

    results: list[dict[str, Any]] = []
    source_pages: dict[str, list[dict[str, Any]]] = {}
    output_cursors: dict[str, tuple[int, int, int]] = {}
    for source in sources:
        with store._snapshot(source["relative"]) as connection:
            highest = _highest_cursor(
                connection,
                source["relative"],
                source["table"],
            )
            persisted = (
                tuple(cursors[source["key"]])
                if cursors is not None and source["key"] in cursors
                else None
            )
            if persisted is not None:
                current = highest or (0, 0, 0)
                if current < persisted:
                    raise PaymentRolloverError(f"{source['key']} 已回退到游标之前")
                if current == persisted:
                    source_pages[source["key"]] = []
                    output_cursors[source["key"]] = persisted
                    continue
            else:
                source_pages[source["key"]] = []
                output_cursors[source["key"]] = highest or (0, 0, 0)
                continue

            rows = _page_rows(
                connection,
                source["relative"],
                source["table"],
                persisted,
                limit,
            )
            names, _ = _name_map(connection, source["relative"])
            current_source = {**source, "names": names}
            source_pages[source["key"]] = [_message(row, current_source, store) for row in rows]
            output_cursors[source["key"]] = (
                _cursor(
                    (rows[-1][1], rows[-1][0], rows[-1][2]),
                    source["relative"],
                    source["table"],
                )
                if rows
                else persisted
            )

    for key, source in known_sources.items():
        results.append(
            {
                "key": key,
                "cursor": list(output_cursors[key]),
                "messages": source_pages.get(key, []),
            }
        )
    return {
        "account": store.self_username,
        "available": bool(results),
        "sources": results,
    }
