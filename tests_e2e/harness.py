"""Shared opaque-box E2E test harness for AstrBot WeChat Agent & ApiOps Upgrade.

Contains five isolated subsystems:
1. Path guard & deterministic SQLite + Zstd builder (`SyntheticWeChatDBBuilder`,
   `make_plain_snapshot_reader`).
2. Canonical AstrBot 4.29.1 + lightweight MCP runtime stubs (`astrbot_runtime_stub`,
   `install_astrbot_stubs`) with snapshot/restore of `sys.modules`.
3. Fake `aiohttp` transport (`FakeAiohttpClientSession`, `mock_aiohttp_session`),
   local `aiohttp` loopback server (`LocalAiohttpTestServer`), and synchronous
   Dashboard mock server (`SyncDashboardMockServer`).
4. Synthetic secrets & configuration sandbox (`ConfigSandbox`, `temp_environ`).
5. Fake `NativeClient`, `PelorusClient`, and UI snapshot drivers (`FakeNativeClient`,
   `FakePelorusClient`, `make_ui_tree`, `make_ui_snapshot`).

Zero `httpx` or real `mcp` package imports are used anywhere in this module.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import enum
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import sys
import tempfile
import threading
import time
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
import zstandard

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from multidict import CIMultiDict, CIMultiDictProxy
import yarl

from native_data.cipher_snapshot import KeyRecord
from native_data.message_store import MessageStore


REPO_ROOT: Path = Path(__file__).resolve().parents[1]
_repo_root_str = str(REPO_ROOT)
if sys.path[0:1] != [_repo_root_str]:
    if _repo_root_str in sys.path:
        sys.path.remove(_repo_root_str)
    sys.path.insert(0, _repo_root_str)


# ---------------------------------------------------------------------------
# 1. Path Guard & Deterministic SQLite + Zstd DB Builder
# ---------------------------------------------------------------------------


def make_plain_snapshot_reader(
    call_log: list[Path] | None = None,
    *,
    allowed_root: Path | None = None,
) -> Callable[[Path, KeyRecord], sqlite3.Connection]:
    """Return a deterministic read-only snapshot reader for synthetic DB files."""

    resolved_root = allowed_root.resolve() if allowed_root is not None else None
    temp_root = Path(tempfile.gettempdir()).resolve()

    def _reader(path: Path, keyrecord: KeyRecord) -> sqlite3.Connection:
        del keyrecord  # Plain synthetic SQLite files do not need SQLCipher decryption.
        candidate = Path(path).resolve()
        if resolved_root is not None:
            if candidate != resolved_root and resolved_root not in candidate.parents:
                raise PermissionError(
                    f"Refusing snapshot outside allowed temp root: {candidate}"
                )
        elif candidate != temp_root and temp_root not in candidate.parents:
            raise PermissionError(
                f"Refusing snapshot outside system temp dir: {candidate}"
            )
        if not candidate.is_file():
            raise FileNotFoundError(candidate)
        if call_log is not None:
            call_log.append(candidate)
        return sqlite3.connect(f"file:{candidate.as_posix()}?mode=ro", uri=True)

    return _reader


class SyntheticWeChatDBBuilder:
    """Builds deterministic temp-file WeChat SQLite + Zstd databases."""

    def __init__(
        self,
        *,
        self_username: str = "wxid_self",
        account_suffix: str = "7127",
        initialize_defaults: bool = True,
    ) -> None:
        self.self_username = self_username
        self.account_suffix = account_suffix
        self._tmpdir = tempfile.TemporaryDirectory(prefix="wechat_e2e_db_")
        self._cleaned = False
        self.root = Path(self._tmpdir.name)
        dir_name = (
            f"{self_username}_{account_suffix}"
            if account_suffix
            else self_username
        )
        self.account_dir = self.root / dir_name
        self.db_storage = self.account_dir / "db_storage"
        for sub in ("contact", "session", "message", "sns"):
            (self.db_storage / sub).mkdir(parents=True, exist_ok=True)
        self.contact_db = self.db_storage / "contact" / "contact.db"
        self.session_db = self.db_storage / "session" / "session.db"
        self.message_db = self.db_storage / "message" / "message_0.db"
        self.sns_db = self.db_storage / "sns" / "sns.db"
        self._next_local_id = 1
        self._next_sort_seq = 100
        if initialize_defaults:
            self.init_contact_db()
            self.init_session_db()
            self.init_message_db()

    def __enter__(self) -> SyntheticWeChatDBBuilder:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        if not self._cleaned:
            self._cleaned = True
            self._tmpdir.cleanup()

    def keys(self, *, include_sns: bool = True) -> dict[str, KeyRecord]:
        rels = [
            "contact/contact.db",
            "session/session.db",
            "message/message_0.db",
        ]
        if include_sns:
            rels.append("sns/sns.db")
        return {
            rel: KeyRecord(
                relative=rel,
                key=b"\x01" * 32,
                hmac_key=b"\x02" * 32,
                salt=b"\x03" * 16,
            )
            for rel in rels
        }

    def _connect(self, db_path: Path) -> sqlite3.Connection:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(str(db_path))

    def init_contact_db(
        self,
        rows: Sequence[tuple[str, str, str, str]] | None = None,
    ) -> Path:
        with closing(self._connect(self.contact_db)) as conn:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS contact(
                        username TEXT PRIMARY KEY,
                        nick_name TEXT,
                        remark TEXT,
                        alias TEXT
                    )
                    """
                )
                if rows:
                    conn.executemany(
                        "INSERT OR REPLACE INTO contact(username, nick_name, remark, alias) VALUES (?, ?, ?, ?)",
                        rows,
                    )
        return self.contact_db

    def upsert_contact(
        self,
        username: str,
        nick_name: str = "",
        remark: str = "",
        alias: str = "",
    ) -> None:
        if not self.contact_db.exists():
            self.init_contact_db()
        with closing(self._connect(self.contact_db)) as conn:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO contact(username, nick_name, remark, alias) VALUES (?, ?, ?, ?)",
                    (username, nick_name, remark, alias),
                )

    def remove_contact_db(self) -> None:
        if self.contact_db.exists():
            self.contact_db.unlink()

    def init_session_db(
        self,
        rows: Sequence[tuple[str, str, int, int, int, int]] | None = None,
    ) -> Path:
        with closing(self._connect(self.session_db)) as conn:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS SessionTable(
                        username TEXT,
                        summary TEXT,
                        unread_count INTEGER,
                        last_timestamp INTEGER,
                        last_msg_locald_id INTEGER,
                        last_msg_sender INTEGER
                    )
                    """
                )
                if rows:
                    conn.executemany(
                        """
                        INSERT INTO SessionTable(
                            username, summary, unread_count, last_timestamp,
                            last_msg_locald_id, last_msg_sender
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
        return self.session_db

    def insert_session(
        self,
        username: str,
        summary: str = "",
        unread_count: int = 0,
        last_timestamp: int = 1700000000,
        last_msg_locald_id: int = 1,
        last_msg_sender: int = 2,
    ) -> None:
        if not self.session_db.exists():
            self.init_session_db()
        with closing(self._connect(self.session_db)) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO SessionTable(
                        username, summary, unread_count, last_timestamp,
                        last_msg_locald_id, last_msg_sender
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        username,
                        summary,
                        unread_count,
                        last_timestamp,
                        last_msg_locald_id,
                        last_msg_sender,
                    ),
                )

    def init_message_db(
        self,
        name2id_rows: Sequence[tuple[Any, ...]] | None = None,
    ) -> Path:
        with closing(self._connect(self.message_db)) as conn:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS Name2Id(
                        user_name TEXT PRIMARY KEY,
                        is_session INTEGER
                    )
                    """
                )
                if name2id_rows is None:
                    conn.execute(
                        "INSERT OR IGNORE INTO Name2Id(rowid, user_name, is_session) VALUES (?, ?, ?)",
                        (1, self.self_username, 0),
                    )
                else:
                    for row in name2id_rows:
                        if len(row) == 3:
                            conn.execute(
                                "INSERT OR REPLACE INTO Name2Id(rowid, user_name, is_session) VALUES (?, ?, ?)",
                                row,
                            )
                        elif len(row) == 2:
                            conn.execute(
                                "INSERT OR REPLACE INTO Name2Id(user_name, is_session) VALUES (?, ?)",
                                row,
                            )
                        else:
                            raise ValueError(f"Unsupported Name2Id row shape: {row!r}")
        return self.message_db

    def register_name2id(self, user_name: str, is_session: int = 0) -> int:
        if not self.message_db.exists():
            self.init_message_db()
        with closing(self._connect(self.message_db)) as conn:
            with conn:
                existing = conn.execute(
                    "SELECT rowid FROM Name2Id WHERE user_name = ?",
                    (user_name,),
                ).fetchone()
                if existing is not None:
                    return int(existing[0])
                cur = conn.execute(
                    "INSERT INTO Name2Id(user_name, is_session) VALUES (?, ?)",
                    (user_name, is_session),
                )
                return int(cur.lastrowid)

    @staticmethod
    def message_table_name(target_username: str) -> str:
        return "Msg_" + hashlib.md5(target_username.encode("utf-8")).hexdigest()

    def create_message_table(
        self,
        target_username: str,
        *,
        include_source_columns: bool = True,
        include_ct_source_column: bool | None = None,
    ) -> str:
        if include_ct_source_column is None:
            include_ct_source_column = include_source_columns
        table = self.message_table_name(target_username)
        extra_cols = ""
        if include_source_columns:
            extra_cols += ",\n                        source BLOB"
        if include_ct_source_column:
            extra_cols += ",\n                        WCDB_CT_source INTEGER"
        with closing(self._connect(self.message_db)) as conn:
            with conn:
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS "{table}"(
                        local_id INTEGER,
                        server_id INTEGER,
                        local_type INTEGER,
                        sort_seq INTEGER,
                        real_sender_id INTEGER,
                        create_time INTEGER,
                        status INTEGER,
                        message_content BLOB,
                        compress_content BLOB,
                        WCDB_CT_message_content INTEGER{extra_cols}
                    )
                    """
                )
        return table

    def insert_message(
        self,
        target_username: str,
        *,
        local_id: int | None = None,
        server_id: int | None = None,
        local_type: int = 1,
        sort_seq: int | None = None,
        real_sender_id: int = 2,
        create_time: int = 1700000000,
        status: int = 2,
        message_content: str | bytes | None = "",
        compress_content: str | bytes | None = None,
        wc_content: int | None = 0,
        source: str | bytes | None = None,
        wc_source: int | None = 0,
        include_source_columns: bool = True,
        include_ct_source_column: bool | None = None,
    ) -> int:
        if local_id is None:
            local_id = self._next_local_id
            self._next_local_id += 1
        if sort_seq is None:
            sort_seq = self._next_sort_seq
            self._next_sort_seq += 1
        if server_id is None:
            server_id = 10_000 + local_id

        table = self.message_table_name(target_username)
        with closing(self._connect(self.message_db)) as conn:
            existing_cols = [
                row[1]
                for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            ]
        if not existing_cols:
            self.create_message_table(
                target_username,
                include_source_columns=include_source_columns,
                include_ct_source_column=include_ct_source_column,
            )
            with closing(self._connect(self.message_db)) as conn:
                existing_cols = [
                    row[1]
                    for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
                ]

        row_map: dict[str, Any] = {
            "local_id": local_id,
            "server_id": server_id,
            "local_type": local_type,
            "sort_seq": sort_seq,
            "real_sender_id": real_sender_id,
            "create_time": create_time,
            "status": status,
            "message_content": message_content,
            "compress_content": compress_content,
            "WCDB_CT_message_content": wc_content,
            "source": source,
            "WCDB_CT_source": wc_source,
        }
        cols = [c for c in existing_cols if c in row_map]
        placeholders = ", ".join("?" for _ in cols)
        col_sql = ", ".join(cols)
        values = [row_map[c] for c in cols]
        with closing(self._connect(self.message_db)) as conn:
            with conn:
                conn.execute(
                    f'INSERT INTO "{table}"({col_sql}) VALUES ({placeholders})',
                    values,
                )
        return local_id

    @staticmethod
    def zstd_compress(
        data: bytes | str,
        *,
        streaming_unknown_size: bool = False,
    ) -> bytes:
        raw = data.encode("utf-8") if isinstance(data, str) else data
        compressor = zstandard.ZstdCompressor()
        if not streaming_unknown_size:
            return compressor.compress(raw)
        buf = io.BytesIO()
        with compressor.stream_writer(buf, closefd=False) as writer:
            writer.write(raw)
        return buf.getvalue()

    def open_store(
        self,
        *,
        self_username: str | None = None,
        keys: Mapping[str, KeyRecord] | None = None,
        call_log: list[Path] | None = None,
    ) -> MessageStore:
        return MessageStore(
            self.db_storage,
            self_username if self_username is not None else self.self_username,
            keys if keys is not None else self.keys(),
            snapshot_reader=make_plain_snapshot_reader(
                call_log,
                allowed_root=self.root,
            ),
        )


# ---------------------------------------------------------------------------
# 2. Canonical AstrBot 4.29.1 + Lightweight MCP Runtime Stubs
# ---------------------------------------------------------------------------


class StubBaseMessageComponent:
    type: str = "Component"


@dataclass
class StubPlain(StubBaseMessageComponent):
    text: str = ""
    type: str = "Plain"


@dataclass
class StubAt(StubBaseMessageComponent):
    qq: str | int = ""
    name: str = ""
    type: str = "At"


@dataclass
class StubAtAll(StubBaseMessageComponent):
    type: str = "AtAll"


@dataclass
class StubImage(StubBaseMessageComponent):
    file: str = ""
    url: str | None = None
    data: bytes | None = None
    type: str = "Image"

    @classmethod
    def fromURL(cls, url: str) -> StubImage:
        return cls(file=url, url=url)

    @classmethod
    def fromFileSystem(cls, path: str) -> StubImage:
        return cls(file=path)

    @classmethod
    def fromBase64(cls, base64_str: str) -> StubImage:
        raw = base64.b64decode(base64_str)
        return cls(file=f"base64://{base64_str[:16]}", data=raw)

    @classmethod
    def fromBytes(cls, byte_data: bytes) -> StubImage:
        return cls(file="bytes://image", data=byte_data)

    async def convert_to_base64(self) -> str:
        if self.data is not None:
            return base64.b64encode(self.data).decode("ascii")
        if self.file and Path(self.file).is_file():
            return base64.b64encode(Path(self.file).read_bytes()).decode("ascii")
        return ""


@dataclass
class StubJson(StubBaseMessageComponent):
    data: Any = None
    type: str = "Json"


@dataclass
class StubRecord(StubBaseMessageComponent):
    file: str = ""
    url: str | None = None
    type: str = "Record"


@dataclass
class StubFile(StubBaseMessageComponent):
    name: str = ""
    file: str = ""
    url: str | None = None
    type: str = "File"


@dataclass
class StubMessageChain:
    chain: list[StubBaseMessageComponent] = field(default_factory=list)
    use_t2i_: bool | None = None
    use_markdown_: bool | None = None
    type: str | None = None

    def derive(
        self, chain: list[StubBaseMessageComponent] | None = None
    ) -> StubMessageChain:
        new = StubMessageChain(chain=chain if chain is not None else [])
        new.use_t2i_ = self.use_t2i_
        new.use_markdown_ = self.use_markdown_
        new.type = self.type
        return new

    def message(self, message: str) -> StubMessageChain:
        self.chain.append(StubPlain(message))
        return self

    def at(self, name: str, qq: str | int) -> StubMessageChain:
        self.chain.append(StubAt(name=name, qq=qq))
        return self

    def at_all(self) -> StubMessageChain:
        self.chain.append(StubAtAll())
        return self

    def error(self, message: str) -> StubMessageChain:
        self.chain.append(StubPlain(message))
        return self

    def url_image(self, url: str) -> StubMessageChain:
        self.chain.append(StubImage.fromURL(url))
        return self

    def file_image(self, path: str) -> StubMessageChain:
        self.chain.append(StubImage.fromFileSystem(path))
        return self

    def base64_image(self, base64_str: str) -> StubMessageChain:
        self.chain.append(StubImage.fromBase64(base64_str))
        return self

    def use_t2i(self, use_t2i: bool) -> StubMessageChain:
        self.use_t2i_ = use_t2i
        return self

    def use_markdown(self, use: bool | None = True) -> StubMessageChain:
        self.use_markdown_ = use
        return self

    def get_plain_text(self, with_other_comps_mark: bool = False) -> str:
        if not with_other_comps_mark:
            return " ".join(
                comp.text for comp in self.chain if isinstance(comp, StubPlain)
            )
        texts: list[str] = []
        for comp in self.chain:
            if isinstance(comp, StubPlain):
                texts.append(comp.text)
            elif isinstance(comp, StubJson):
                texts.append(f"{comp.data}")
            else:
                texts.append(f"[{comp.__class__.__name__}]")
        return " ".join(texts)

    def squash_plain(self) -> StubMessageChain | None:
        if not self.chain:
            return None
        new_chain: list[StubBaseMessageComponent] = []
        first_plain: StubPlain | None = None
        plain_texts: list[str] = []
        for comp in self.chain:
            if isinstance(comp, StubPlain):
                if first_plain is None:
                    first_plain = comp
                    new_chain.append(comp)
                plain_texts.append(comp.text)
            else:
                new_chain.append(comp)
        if first_plain is not None:
            first_plain.text = "".join(plain_texts)
        self.chain = new_chain
        return self


class StubEventResultType(enum.Enum):
    CONTINUE = enum.auto()
    STOP = enum.auto()


class StubResultContentType(enum.Enum):
    LLM_RESULT = enum.auto()
    AGENT_RUNNER_ERROR = enum.auto()
    GENERAL_RESULT = enum.auto()
    STREAMING_RESULT = enum.auto()
    STREAMING_FINISH = enum.auto()


@dataclass
class StubMessageEventResult(StubMessageChain):
    result_type: StubEventResultType | None = field(
        default_factory=lambda: StubEventResultType.CONTINUE
    )
    result_content_type: StubResultContentType | None = field(
        default_factory=lambda: StubResultContentType.GENERAL_RESULT
    )
    async_stream: AsyncGenerator[Any, None] | None = None

    def stop_event(self) -> StubMessageEventResult:
        self.result_type = StubEventResultType.STOP
        return self

    def continue_event(self) -> StubMessageEventResult:
        self.result_type = StubEventResultType.CONTINUE
        return self

    def is_stopped(self) -> bool:
        return self.result_type == StubEventResultType.STOP

    def set_async_stream(
        self, stream: AsyncGenerator[Any, None]
    ) -> StubMessageEventResult:
        self.async_stream = stream
        return self

    def set_result_content_type(
        self, typ: StubResultContentType
    ) -> StubMessageEventResult:
        self.result_content_type = typ
        return self

    def is_llm_result(self) -> bool:
        return self.result_content_type == StubResultContentType.LLM_RESULT

    def is_model_result(self) -> bool:
        return self.result_content_type in (
            StubResultContentType.LLM_RESULT,
            StubResultContentType.AGENT_RUNNER_ERROR,
        )


StubCommandResult = StubMessageEventResult


class StubMessageType(enum.Enum):
    GROUP_MESSAGE = "GroupMessage"
    FRIEND_MESSAGE = "FriendMessage"
    OTHER_MESSAGE = "OtherMessage"


@dataclass
class StubMessageMember:
    user_id: str = ""
    nickname: str = ""


@dataclass
class StubPlatformMetadata:
    name: str = ""
    description: str = ""
    id: str = "default"
    default_config_tmpl: dict[str, Any] | None = None
    adapter_display_name: str | None = None
    support_streaming_message: bool = False
    support_proactive_message: bool = True


@dataclass
class StubMessageSession:
    platform_name: str
    message_type: StubMessageType
    session_id: str

    @property
    def platform_id(self) -> str:
        return self.platform_name

    @classmethod
    def from_str(cls, umo: str) -> StubMessageSession:
        parts = str(umo).split(":", 2)
        if len(parts) != 3 or not all(parts):
            raise ValueError(f"Invalid UMO string: {umo!r}")
        platform_name, msg_type_raw, session_id = parts
        try:
            msg_type = StubMessageType(msg_type_raw)
        except ValueError:
            msg_type = StubMessageType[msg_type_raw]
        return cls(
            platform_name=platform_name,
            message_type=msg_type,
            session_id=session_id,
        )

    def __str__(self) -> str:
        return f"{self.platform_name}:{self.message_type.value}:{self.session_id}"


StubMessageSesion = StubMessageSession


@dataclass
class StubAstrBotMessage:
    type: StubMessageType = StubMessageType.FRIEND_MESSAGE
    self_id: str = ""
    session_id: str = ""
    message_id: str = ""
    group_id: str = ""
    sender: StubMessageMember = field(default_factory=StubMessageMember)
    message: list[StubBaseMessageComponent] = field(default_factory=list)
    message_str: str = ""
    raw_message: Any = None
    timestamp: int = 0


class StubPlatform:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._event_queue: asyncio.Queue[Any] | None = None
        for arg in args:
            if isinstance(arg, asyncio.Queue):
                self._event_queue = arg
        if "event_queue" in kwargs:
            self._event_queue = kwargs["event_queue"]
        elif self._event_queue is None and len(args) >= 2 and not isinstance(args[1], Mapping):
            self._event_queue = args[1]
        raw_config: Any = None
        if args and isinstance(args[0], Mapping):
            raw_config = args[0]
        elif kwargs.get("platform_config") is not None:
            raw_config = kwargs["platform_config"]
        elif kwargs.get("config") is not None:
            raw_config = kwargs["config"]
        self.config: dict[str, Any] = dict(raw_config) if isinstance(raw_config, Mapping) else {}
        self.platform_config: dict[str, Any] = self.config
        self.sent_by_session: list[tuple[Any, StubMessageChain]] = []

    def meta(self) -> StubPlatformMetadata:
        return StubPlatformMetadata(name="stub", description="Stub Platform", id="stub")

    async def run(self) -> None:
        return None

    async def terminate(self) -> None:
        return None

    def commit_event(self, event: StubAstrMessageEvent) -> None:
        if self._event_queue is not None:
            self._event_queue.put_nowait(event)

    async def send_by_session(
        self, session: Any, message_chain: StubMessageChain
    ) -> None:
        self.sent_by_session.append((session, message_chain))


class StubAstrMessageEvent:
    def __init__(
        self,
        message_str: str,
        message_obj: StubAstrBotMessage,
        platform_meta: StubPlatformMetadata,
        session_id: str,
        *,
        role: str = "member",
        is_wake: bool = True,
        is_at_or_wake_command: bool = True,
    ) -> None:
        self.message_str = message_str
        self.message_obj = message_obj
        self.platform_meta = platform_meta
        self.session_id = session_id
        self.role = role
        self.is_wake = is_wake
        self.is_at_or_wake_command = is_at_or_wake_command
        self._extras: dict[str, Any] = {}
        self._result: StubMessageEventResult | None = None
        self._stopped: bool = False
        self._has_send_oper: bool = False
        self.sent: list[StubMessageChain] = []
        self.sent_streaming: list[tuple[list[Any], bool]] = []

    @property
    def unified_msg_origin(self) -> str:
        return (
            f"{self.platform_meta.id}:"
            f"{self.message_obj.type.value}:"
            f"{self.session_id}"
        )

    @property
    def session(self) -> StubMessageSession:
        return StubMessageSession(
            platform_name=self.platform_meta.id,
            message_type=self.message_obj.type,
            session_id=self.session_id,
        )

    def get_platform_name(self) -> str:
        return self.platform_meta.name

    def get_platform_id(self) -> str:
        return self.platform_meta.id

    def get_message_type(self) -> StubMessageType:
        return self.message_obj.type

    def get_session_id(self) -> str:
        return self.session_id

    def get_group_id(self) -> str:
        return self.message_obj.group_id

    def get_sender_id(self) -> str:
        return self.message_obj.sender.user_id

    def get_sender_name(self) -> str:
        return self.message_obj.sender.nickname

    def get_self_id(self) -> str:
        return self.message_obj.self_id

    def get_message_str(self) -> str:
        return self.message_str

    def get_messages(self) -> list[StubBaseMessageComponent]:
        return list(self.message_obj.message)

    def is_private_chat(self) -> bool:
        return self.message_obj.type == StubMessageType.FRIEND_MESSAGE

    def is_admin(self) -> bool:
        return self.role == "admin"

    def get_extra(self, key: str | None = None, default: Any = None) -> Any:
        if key is None:
            return dict(self._extras)
        return self._extras.get(key, default)

    def set_extra(self, key: str, value: Any) -> None:
        self._extras[key] = value

    def plain_result(self, text: str) -> StubMessageEventResult:
        res = StubMessageEventResult().message(text)
        self._result = res
        return res

    def chain_result(
        self, chain: list[StubBaseMessageComponent]
    ) -> StubMessageEventResult:
        res = StubMessageEventResult(chain=list(chain))
        self._result = res
        return res

    def set_result(self, result: StubMessageEventResult | str) -> None:
        if isinstance(result, str):
            self._result = StubMessageEventResult().message(result)
        else:
            self._result = result

    def get_result(self) -> StubMessageEventResult | None:
        return self._result

    def stop_event(self) -> None:
        self._stopped = True
        if self._result is not None:
            self._result.stop_event()

    def is_stopped(self) -> bool:
        if self._result is not None and self._result.is_stopped():
            return True
        return self._stopped

    async def send(self, message: StubMessageChain | str) -> None:
        if isinstance(message, str):
            chain = StubMessageChain().message(message)
        else:
            chain = message
        self._has_send_oper = True
        self.sent.append(chain)

    async def send_streaming(
        self, generator: Any, use_fallback: bool = False
    ) -> None:
        self._has_send_oper = True
        streamed: list[Any] = []
        if generator is not None and hasattr(generator, "__aiter__"):
            async for chunk in generator:
                streamed.append(chunk)
        elif generator is not None:
            streamed.append(generator)
        self.sent_streaming.append((streamed, use_fallback))


def make_event(
    *,
    message_str: str = "",
    sender_id: str = "wxid_friend",
    sender_name: str = "Friend",
    platform_name: str = "wechat_desktop",
    platform_id: str | None = None,
    message_type: StubMessageType = StubMessageType.FRIEND_MESSAGE,
    session_id: str | None = None,
    group_id: str = "",
    self_id: str = "wxid_self",
    role: str = "member",
    is_admin: bool | None = None,
    components: Sequence[StubBaseMessageComponent] | None = None,
    raw_message: Any = None,
    is_wake: bool = True,
    is_at_or_wake_command: bool = True,
    message_id: str = "msg_1",
    timestamp: int = 1700000000,
) -> StubAstrMessageEvent:
    """Factory helper for constructing realistic `StubAstrMessageEvent` instances."""

    resolved_platform_id = platform_id or platform_name
    resolved_role = "admin" if is_admin is True else ("member" if is_admin is False else role)
    resolved_session_id = session_id or (group_id if group_id else sender_id)
    resolved_components = (
        list(components)
        if components is not None
        else ([StubPlain(message_str)] if message_str else [])
    )
    abm = StubAstrBotMessage(
        type=message_type,
        self_id=self_id,
        session_id=resolved_session_id,
        message_id=message_id,
        group_id=group_id,
        sender=StubMessageMember(user_id=sender_id, nickname=sender_name),
        message=resolved_components,
        message_str=message_str,
        raw_message=raw_message,
        timestamp=timestamp,
    )
    meta = StubPlatformMetadata(
        name=platform_name,
        description=f"{platform_name} stub",
        id=resolved_platform_id,
    )
    return StubAstrMessageEvent(
        message_str=message_str,
        message_obj=abm,
        platform_meta=meta,
        session_id=resolved_session_id,
        role=resolved_role,
        is_wake=is_wake,
        is_at_or_wake_command=is_at_or_wake_command,
    )


@dataclass
class StubToolSchema:
    name: str
    description: str = ""
    parameters: dict[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )


@dataclass
class StubFunctionTool(StubToolSchema):
    handler: Callable[..., Any] | None = None
    handler_module_path: str | None = None
    active: bool = True
    is_background_task: bool = False

    async def call(self, context: Any, **kwargs: Any) -> Any:
        if self.handler is None:
            raise NotImplementedError("StubFunctionTool has no handler")
        result = self.handler(context, **kwargs)
        if asyncio.iscoroutine(result):
            return await result
        return result


@dataclass
class StubToolSet:
    tools: list[StubFunctionTool] = field(default_factory=list)

    def empty(self) -> bool:
        return len(self.tools) == 0

    def add_tool(self, tool: StubFunctionTool) -> None:
        for i, existing in enumerate(self.tools):
            if existing.name == tool.name:
                self.tools[i] = tool
                return
        self.tools.append(tool)

    def remove_tool(self, name: str) -> None:
        self.tools = [tool for tool in self.tools if tool.name != name]

    def get_tool(self, name: str) -> StubFunctionTool | None:
        for tool in self.tools:
            if tool.name == name:
                return tool
        return None

    def names(self) -> list[str]:
        return [tool.name for tool in self.tools]

    @property
    def func_list(self) -> list[StubFunctionTool]:
        return list(self.tools)

    def merge(self, other: StubToolSet) -> None:
        for tool in other.tools:
            self.add_tool(tool)

    def __len__(self) -> int:
        return len(self.tools)

    def __bool__(self) -> bool:
        return bool(self.tools)

    def __iter__(self) -> Iterator[StubFunctionTool]:
        return iter(self.tools)


@dataclass
class StubProviderRequest:
    prompt: str | None = None
    session_id: str | None = ""
    image_urls: list[str] = field(default_factory=list)
    audio_urls: list[str] = field(default_factory=list)
    extra_user_content_parts: list[Any] = field(default_factory=list)
    func_tool: StubToolSet | None = None
    contexts: list[dict[str, Any]] = field(default_factory=list)
    system_prompt: str = ""
    conversation: Any = None
    tool_calls_result: Any = None
    model: str | None = None


@dataclass
class StubLLMResponse:
    role: str = "assistant"
    completion_text: str | None = None
    result_chain: StubMessageChain | None = None
    tools_call_args: list[dict[str, Any]] = field(default_factory=list)
    tools_call_name: list[str] = field(default_factory=list)
    tools_call_ids: list[str] = field(default_factory=list)
    is_chunk: bool = False

    def __post_init__(self) -> None:
        if self.completion_text is None and self.result_chain is not None:
            self.completion_text = self.result_chain.get_plain_text()


class StubPermissionType(enum.Flag):
    ADMIN = enum.auto()
    MEMBER = enum.auto()
    GROUP_ADMIN = enum.auto()
    SHARED_GROUP_ADMIN = enum.auto()


class StubPermissionTypeFilter:
    def __init__(self, permission_type: StubPermissionType, raise_error: bool = True) -> None:
        self.permission_type = permission_type
        self.raise_error = raise_error


class StubEventMessageType(enum.Enum):
    ALL = enum.auto()
    GROUP_MESSAGE = enum.auto()
    PRIVATE_MESSAGE = enum.auto()
    FRIEND_MESSAGE = enum.auto()


class StubEventMessageTypeFilter:
    def __init__(self, event_message_type: StubEventMessageType) -> None:
        self.event_message_type = event_message_type


class StubPlatformAdapterType(enum.Enum):
    ALL = enum.auto()
    WECHAT_DESKTOP = enum.auto()


class StubPlatformAdapterTypeFilter:
    def __init__(self, platform_adapter_type: StubPlatformAdapterType) -> None:
        self.platform_adapter_type = platform_adapter_type


class StubPersonaManager:
    def __init__(self, personas: dict[str, dict[str, Any]] | None = None) -> None:
        self.personas: dict[str, dict[str, Any]] = dict(personas or {})

    def get_persona(self, persona_id: str) -> dict[str, Any] | None:
        return self.personas.get(persona_id)


class StubProviderManager:
    def __init__(self, provider_id: str = "gpt-6-luna") -> None:
        self.default_provider_id = provider_id


class StubPlatformManager:
    def __init__(self, platform_insts: list[StubPlatform] | None = None) -> None:
        self.platform_insts: list[StubPlatform] = list(platform_insts or [])

    def get_insts(self) -> list[StubPlatform]:
        return list(self.platform_insts)


class StubFunctionToolManager:
    def __init__(self) -> None:
        self.tools: list[StubFunctionTool] = []

    def add_func_tool(self, tool: StubFunctionTool) -> None:
        self.tools.append(tool)


class StubContext:
    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        llm_handler: Callable[..., Awaitable[StubLLMResponse] | StubLLMResponse] | None = None,
        personas: dict[str, dict[str, Any]] | None = None,
        platform_insts: list[StubPlatform] | None = None,
    ) -> None:
        self._config: dict[str, Any] = dict(config or {})
        self._event_queue: asyncio.Queue[Any] = asyncio.Queue()
        self._db: Any = None
        self.persona_manager = StubPersonaManager(personas)
        self.provider_manager = StubProviderManager()
        self.platform_manager = StubPlatformManager(platform_insts)
        self.conversation_manager: Any = None
        self.message_history_manager: Any = None
        self.astrbot_config_mgr: Any = None
        self.kb_manager: Any = None
        self.cron_manager: Any = None
        self.subagent_orchestrator: Any = None
        self._llm_handler = llm_handler
        self._tool_manager = StubFunctionToolManager()
        self.sent_messages: list[tuple[str, StubMessageChain]] = []
        self.llm_calls: list[dict[str, Any]] = []

    def get_config(self, umo: str | None = None) -> dict[str, Any]:
        del umo
        return self._config

    def get_event_queue(self) -> asyncio.Queue[Any]:
        return self._event_queue

    def get_platform_inst(self, platform_id: str) -> StubPlatform | None:
        for inst in self.platform_manager.platform_insts:
            if inst.meta().id == platform_id:
                return inst
        return None

    def get_platform(self, platform_type: Any) -> StubPlatform | None:
        for inst in self.platform_manager.platform_insts:
            if inst.meta().name == platform_type:
                return inst
        return None

    def add_llm_tools(self, *tools: StubFunctionTool) -> None:
        for tool in tools:
            self._tool_manager.add_func_tool(tool)

    def get_llm_tool_manager(self) -> StubFunctionToolManager:
        return self._tool_manager

    async def llm_generate(
        self,
        *,
        chat_provider_id: str = "",
        prompt: str | None = None,
        image_urls: list[str] | None = None,
        audio_urls: list[str] | None = None,
        tools: StubToolSet | None = None,
        system_prompt: str | None = None,
        contexts: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> StubLLMResponse:
        call = {
            "chat_provider_id": chat_provider_id,
            "prompt": prompt,
            "image_urls": image_urls,
            "audio_urls": audio_urls,
            "tools": tools,
            "system_prompt": system_prompt,
            "contexts": contexts,
            **kwargs,
        }
        self.llm_calls.append(call)
        if self._llm_handler is not None:
            res = self._llm_handler(**call)
            if asyncio.iscoroutine(res):
                return await res
            return res
        return StubLLMResponse(role="assistant", completion_text="ok")

    async def send_message(
        self,
        session: str | StubMessageSession,
        message_chain: StubMessageChain,
    ) -> bool:
        parsed = (
            StubMessageSession.from_str(session)
            if isinstance(session, str)
            else session
        )
        self.sent_messages.append((str(parsed), message_chain))
        platform = self.get_platform_inst(parsed.platform_name)
        if platform is not None:
            await platform.send_by_session(parsed, message_chain)
            return True
        return True


class StubStar:
    def __init__(self, context: StubContext, config: dict[str, Any] | None = None) -> None:
        self.context = context
        self.config = config
        self.logger = logging.getLogger("astrbot")

    async def initialize(self) -> None:
        return None

    async def terminate(self) -> None:
        return None


# Lightweight MCP stubs (when real `mcp` package is absent)
@dataclass
class StubTextContent:
    text: str = ""
    type: str = "text"


@dataclass
class StubImageContent:
    data: str = ""
    mimeType: str = "image/png"
    type: str = "image"


@dataclass
class StubCallToolResult:
    content: list[Any] = field(default_factory=list)
    isError: bool = False


@dataclass
class StubTool:
    name: str
    description: str = ""
    inputSchema: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def model_validate(cls, payload: Mapping[str, Any]) -> StubTool:
        if not isinstance(payload, Mapping) or not payload.get("name"):
            raise ValueError("Tool payload missing 'name'")
        return cls(
            name=str(payload["name"]),
            description=str(payload.get("description") or ""),
            inputSchema=dict(payload.get("inputSchema") or {}),
        )


class StubMcpServer:
    def __init__(self, name: str = "mcp-stub") -> None:
        self.name = name
        self._list_tools_handler: Callable[..., Any] | None = None
        self._call_tool_handler: Callable[..., Any] | None = None

    def list_tools(self) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._list_tools_handler = fn
            return fn

        return decorator

    def call_tool(self) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._call_tool_handler = fn
            return fn

        return decorator


class StubTransportSecuritySettings:
    def __init__(self, **kwargs: Any) -> None:
        self.settings = dict(kwargs)


class StubStreamableHTTPSessionManager:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = dict(kwargs)

    @contextmanager
    def run(self) -> Iterator[None]:
        yield

    async def handle_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class AstrBotStubRegistry:
    """Tracks decorators and registrations recorded while the AstrBot stub is active."""

    def __init__(self) -> None:
        self.stars: list[dict[str, Any]] = []
        self.platform_adapters: dict[str, dict[str, Any]] = {}
        self.handlers: list[dict[str, Any]] = []


class StubFilter:
    PermissionType = StubPermissionType
    PermissionTypeFilter = StubPermissionTypeFilter
    EventMessageType = StubEventMessageType
    EventMessageTypeFilter = StubEventMessageTypeFilter
    PlatformAdapterType = StubPlatformAdapterType
    PlatformAdapterTypeFilter = StubPlatformAdapterTypeFilter

    def __init__(self, registry: AstrBotStubRegistry) -> None:
        self._registry = registry

    def _tag(self, kind: str, **meta: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            entry = {"kind": kind, "fn": fn, "name": getattr(fn, "__name__", ""), **meta}
            self._registry.handlers.append(entry)
            existing = list(getattr(fn, "__astrbot_filters__", []))
            existing.append(entry)
            setattr(fn, "__astrbot_filters__", existing)
            return fn

        return decorator

    def command(self, name: str, *args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._tag("command", command=name, args=args, kwargs=kwargs)

    def command_group(self, name: str, *args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._tag("command_group", command_group=name, args=args, kwargs=kwargs)

    def llm_tool(self, name: str | None = None, *args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._tag("llm_tool", tool_name=name, args=args, kwargs=kwargs)

    def on_llm_request(self, priority: int = 0, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._tag("on_llm_request", priority=priority, kwargs=kwargs)

    def permission_type(self, permission_type: StubPermissionType, raise_error: bool = True) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._tag("permission_type", permission_type=permission_type, raise_error=raise_error)

    def event_message_type(self, event_message_type: StubEventMessageType) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._tag("event_message_type", event_message_type=event_message_type)

    def platform_adapter_type(self, platform_adapter_type: StubPlatformAdapterType) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._tag("platform_adapter_type", platform_adapter_type=platform_adapter_type)

    def regex(self, pattern: str, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._tag("regex", pattern=pattern, kwargs=kwargs)

    def event_handler(self, *args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._tag("event_handler", args=args, kwargs=kwargs)


def register_platform_adapter(
    adapter_name: str,
    desc: str,
    default_config_tmpl: dict[str, Any] | None = None,
    **kwargs: Any,
) -> Callable[[type], type]:
    def decorator(cls: type) -> type:
        setattr(
            cls,
            "__platform_adapter_meta__",
            {
                "adapter_name": adapter_name,
                "desc": desc,
                "default_config_tmpl": default_config_tmpl,
                **kwargs,
            },
        )
        return cls

    return decorator


def _make_module(name: str, *, is_pkg: bool = False, **attrs: Any) -> Any:
    import types

    mod = types.ModuleType(name)
    if is_pkg:
        mod.__path__ = []
    for k, v in attrs.items():
        setattr(mod, k, v)
    return mod


def _build_stub_modules(
    registry: AstrBotStubRegistry,
    *,
    include_mcp: bool,
) -> dict[str, Any]:
    stub_filter = StubFilter(registry)

    def register_star(name: str, author: str = "", desc: str = "", version: str = "", *args: Any, **kwargs: Any) -> Callable[[type], type]:
        def decorator(cls: type) -> type:
            registry.stars.append(
                {
                    "name": name,
                    "author": author,
                    "desc": desc,
                    "version": version,
                    "cls": cls,
                    "args": args,
                    "kwargs": kwargs,
                }
            )
            return cls

        return decorator

    def reg_platform_adapter(
        adapter_name: str,
        desc: str,
        default_config_tmpl: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Callable[[type], type]:
        def decorator(cls: type) -> type:
            registry.platform_adapters[adapter_name] = {
                "adapter_name": adapter_name,
                "desc": desc,
                "default_config_tmpl": default_config_tmpl,
                "cls": cls,
                **kwargs,
            }
            return cls

        return decorator

    class _EmptyModelOutputError(Exception):
        pass

    class _ProviderOpenAIOfficial:
        pass

    class _Provider:
        pass

    class _ProviderMetaData:
        pass

    class _Personality(dict):
        pass

    class _AstrBotConfig(dict):
        pass

    logger = logging.getLogger("astrbot")

    modules: dict[str, Any] = {
        "astrbot": _make_module("astrbot", is_pkg=True, logger=logger),
        "astrbot.api": _make_module("astrbot.api", is_pkg=True, logger=logger),
        "astrbot.api.star": _make_module(
            "astrbot.api.star",
            Context=StubContext,
            Star=StubStar,
            register=register_star,
        ),
        "astrbot.api.event": _make_module(
            "astrbot.api.event",
            is_pkg=True,
            AstrMessageEvent=StubAstrMessageEvent,
            MessageChain=StubMessageChain,
            MessageEventResult=StubMessageEventResult,
            CommandResult=StubCommandResult,
            EventResultType=StubEventResultType,
            ResultContentType=StubResultContentType,
            filter=stub_filter,
        ),
        "astrbot.api.event.filter": _make_module(
            "astrbot.api.event.filter",
            command=stub_filter.command,
            command_group=stub_filter.command_group,
            llm_tool=stub_filter.llm_tool,
            on_llm_request=stub_filter.on_llm_request,
            permission_type=stub_filter.permission_type,
            PermissionType=StubPermissionType,
            event_message_type=stub_filter.event_message_type,
            EventMessageType=StubEventMessageType,
            platform_adapter_type=stub_filter.platform_adapter_type,
            PlatformAdapterType=StubPlatformAdapterType,
            regex=stub_filter.regex,
            event_handler=stub_filter.event_handler,
        ),
        "astrbot.api.platform": _make_module(
            "astrbot.api.platform",
            AstrBotMessage=StubAstrBotMessage,
            AstrMessageEvent=StubAstrMessageEvent,
            MessageMember=StubMessageMember,
            MessageType=StubMessageType,
            MessageSession=StubMessageSession,
            MessageSesion=StubMessageSesion,
            Platform=StubPlatform,
            PlatformMetadata=StubPlatformMetadata,
            register_platform_adapter=reg_platform_adapter,
        ),
        "astrbot.api.provider": _make_module(
            "astrbot.api.provider",
            Provider=_Provider,
            ProviderMetaData=_ProviderMetaData,
            ProviderRequest=StubProviderRequest,
            LLMResponse=StubLLMResponse,
        ),
        "astrbot.api.message_components": _make_module(
            "astrbot.api.message_components",
            BaseMessageComponent=StubBaseMessageComponent,
            Plain=StubPlain,
            At=StubAt,
            AtAll=StubAtAll,
            Image=StubImage,
            Json=StubJson,
            Record=StubRecord,
            File=StubFile,
        ),
        "astrbot.api.all": _make_module(
            "astrbot.api.all",
            AstrBotConfig=_AstrBotConfig,
            logger=logger,
            llm_tool=stub_filter.llm_tool,
            MessageEventResult=StubMessageEventResult,
            MessageChain=StubMessageChain,
            CommandResult=StubCommandResult,
            EventResultType=StubEventResultType,
            AstrMessageEvent=StubAstrMessageEvent,
            command=stub_filter.command,
            command_group=stub_filter.command_group,
            event_message_type=stub_filter.event_message_type,
            regex=stub_filter.regex,
            platform_adapter_type=stub_filter.platform_adapter_type,
            EventMessageTypeFilter=StubEventMessageTypeFilter,
            EventMessageType=StubEventMessageType,
            PlatformAdapterTypeFilter=StubPlatformAdapterTypeFilter,
            PlatformAdapterType=StubPlatformAdapterType,
            register=register_star,
            Context=StubContext,
            Star=StubStar,
            Provider=_Provider,
            ProviderMetaData=_ProviderMetaData,
            Personality=_Personality,
            Platform=StubPlatform,
            AstrBotMessage=StubAstrBotMessage,
            MessageMember=StubMessageMember,
            MessageType=StubMessageType,
            PlatformMetadata=StubPlatformMetadata,
            register_platform_adapter=reg_platform_adapter,
            BaseMessageComponent=StubBaseMessageComponent,
            Plain=StubPlain,
            At=StubAt,
            AtAll=StubAtAll,
            Image=StubImage,
            Json=StubJson,
            Record=StubRecord,
            File=StubFile,
        ),
        "astrbot.core": _make_module("astrbot.core", is_pkg=True),
        "astrbot.core.agent": _make_module("astrbot.core.agent", is_pkg=True),
        "astrbot.core.agent.tool": _make_module(
            "astrbot.core.agent.tool",
            ToolSchema=StubToolSchema,
            FunctionTool=StubFunctionTool,
            ToolSet=StubToolSet,
        ),
        "astrbot.core.provider": _make_module(
            "astrbot.core.provider",
            is_pkg=True,
            Provider=_Provider,
            ProviderMetaData=_ProviderMetaData,
        ),
        "astrbot.core.provider.entities": _make_module(
            "astrbot.core.provider.entities",
            ProviderRequest=StubProviderRequest,
            LLMResponse=StubLLMResponse,
        ),
        "astrbot.core.provider.register": _make_module(
            "astrbot.core.provider.register",
            register_provider_adapter=lambda *a, **kw: (lambda cls: cls),
        ),
        "astrbot.core.provider.sources": _make_module(
            "astrbot.core.provider.sources", is_pkg=True
        ),
        "astrbot.core.provider.sources.openai_source": _make_module(
            "astrbot.core.provider.sources.openai_source",
            ProviderOpenAIOfficial=_ProviderOpenAIOfficial,
        ),
        "astrbot.core.message": _make_module("astrbot.core.message", is_pkg=True),
        "astrbot.core.message.components": _make_module(
            "astrbot.core.message.components",
            BaseMessageComponent=StubBaseMessageComponent,
            Plain=StubPlain,
            At=StubAt,
            AtAll=StubAtAll,
            Image=StubImage,
            Json=StubJson,
            Record=StubRecord,
            File=StubFile,
        ),
        "astrbot.core.message.message_event_result": _make_module(
            "astrbot.core.message.message_event_result",
            MessageChain=StubMessageChain,
            MessageEventResult=StubMessageEventResult,
            CommandResult=StubCommandResult,
            EventResultType=StubEventResultType,
            ResultContentType=StubResultContentType,
        ),
        "astrbot.core.platform": _make_module(
            "astrbot.core.platform",
            is_pkg=True,
            AstrBotMessage=StubAstrBotMessage,
            AstrMessageEvent=StubAstrMessageEvent,
            MessageMember=StubMessageMember,
            MessageType=StubMessageType,
            Platform=StubPlatform,
            PlatformMetadata=StubPlatformMetadata,
        ),
        "astrbot.core.platform.astr_message_event": _make_module(
            "astrbot.core.platform.astr_message_event",
            AstrMessageEvent=StubAstrMessageEvent,
        ),
        "astrbot.core.platform.message_session": _make_module(
            "astrbot.core.platform.message_session",
            MessageSession=StubMessageSession,
            MessageSesion=StubMessageSesion,
        ),
        "astrbot.core.platform.register": _make_module(
            "astrbot.core.platform.register",
            register_platform_adapter=reg_platform_adapter,
        ),
        "astrbot.core.star": _make_module(
            "astrbot.core.star",
            is_pkg=True,
            Context=StubContext,
            Star=StubStar,
        ),
        "astrbot.core.star.register": _make_module(
            "astrbot.core.star.register",
            register_star=register_star,
            register_llm_tool=stub_filter.llm_tool,
            register_command=stub_filter.command,
            register_command_group=stub_filter.command_group,
            register_event_message_type=stub_filter.event_message_type,
            register_regex=stub_filter.regex,
            register_platform_adapter_type=stub_filter.platform_adapter_type,
        ),
        "astrbot.core.star.filter": _make_module(
            "astrbot.core.star.filter", is_pkg=True
        ),
        "astrbot.core.star.filter.permission": _make_module(
            "astrbot.core.star.filter.permission",
            PermissionType=StubPermissionType,
            PermissionTypeFilter=StubPermissionTypeFilter,
        ),
        "astrbot.core.star.filter.event_message_type": _make_module(
            "astrbot.core.star.filter.event_message_type",
            EventMessageType=StubEventMessageType,
            EventMessageTypeFilter=StubEventMessageTypeFilter,
        ),
        "astrbot.core.star.filter.platform_adapter_type": _make_module(
            "astrbot.core.star.filter.platform_adapter_type",
            PlatformAdapterType=StubPlatformAdapterType,
            PlatformAdapterTypeFilter=StubPlatformAdapterTypeFilter,
        ),
        "astrbot.core.exceptions": _make_module(
            "astrbot.core.exceptions",
            EmptyModelOutputError=_EmptyModelOutputError,
        ),
        "astrbot.core.config": _make_module("astrbot.core.config", is_pkg=True),
        "astrbot.core.config.astrbot_config": _make_module(
            "astrbot.core.config.astrbot_config",
            AstrBotConfig=_AstrBotConfig,
        ),
        "astrbot.core.db": _make_module("astrbot.core.db", is_pkg=True),
        "astrbot.core.db.po": _make_module(
            "astrbot.core.db.po",
            Personality=_Personality,
        ),
    }

    if include_mcp:
        modules.update(
            {
                "mcp": _make_module("mcp", is_pkg=True),
                "mcp.types": _make_module(
                    "mcp.types",
                    CallToolResult=StubCallToolResult,
                    ImageContent=StubImageContent,
                    TextContent=StubTextContent,
                    Tool=StubTool,
                ),
                "mcp.server": _make_module("mcp.server", is_pkg=True),
                "mcp.server.lowlevel": _make_module(
                    "mcp.server.lowlevel",
                    Server=StubMcpServer,
                ),
                "mcp.server.streamable_http_manager": _make_module(
                    "mcp.server.streamable_http_manager",
                    StreamableHTTPSessionManager=StubStreamableHTTPSessionManager,
                ),
                "mcp.server.transport_security": _make_module(
                    "mcp.server.transport_security",
                    TransportSecuritySettings=StubTransportSecuritySettings,
                ),
            }
        )

    return modules


def _install_stubs_with_snapshot(
    *,
    include_mcp: bool = True,
    clear_modules: Sequence[str] = (),
) -> tuple[AstrBotStubRegistry, Callable[[], None]]:
    prefixes = ("astrbot",) + (("mcp",) if include_mcp else ())
    clear_prefixes = tuple(clear_modules)
    saved: dict[str, Any] = {}
    for key in list(sys.modules):
        if any(
            key == p or key.startswith(p + ".")
            for p in prefixes + clear_prefixes
        ):
            saved[key] = sys.modules[key]

    for key in list(sys.modules):
        if any(key == p or key.startswith(p + ".") for p in clear_prefixes):
            sys.modules.pop(key, None)

    registry = AstrBotStubRegistry()
    stub_modules = _build_stub_modules(registry, include_mcp=include_mcp)
    sys.modules.update(stub_modules)

    def _restore() -> None:
        for key in list(sys.modules):
            if any(
                key == p or key.startswith(p + ".")
                for p in prefixes + clear_prefixes
            ):
                sys.modules.pop(key, None)
        sys.modules.update(saved)

    return registry, _restore


@contextmanager
def astrbot_runtime_stub(
    *,
    include_mcp: bool = True,
    clear_modules: Sequence[str] = (),
) -> Iterator[AstrBotStubRegistry]:
    """Context manager installing AstrBot 4.29.1 + MCP stubs and restoring `sys.modules`."""

    registry, restore = _install_stubs_with_snapshot(
        include_mcp=include_mcp,
        clear_modules=clear_modules,
    )
    try:
        yield registry
    finally:
        restore()


def install_astrbot_stubs(
    *,
    include_mcp: bool = True,
    clear_modules: Sequence[str] = (),
) -> Callable[[], None]:
    """Install AstrBot stubs and return a restore callback for `TestCase.addCleanup`."""

    _, restore = _install_stubs_with_snapshot(
        include_mcp=include_mcp,
        clear_modules=clear_modules,
    )
    return restore


# ---------------------------------------------------------------------------
# 3. Fake aiohttp Transport, Local Loopback Server & Sync Dashboard Server
# ---------------------------------------------------------------------------


class _CaseInsensitiveHeaders(dict[str, str]):
    def __init__(self, initial: Mapping[str, str] | None = None) -> None:
        super().__init__(initial or {})
        self._lower = {k.lower(): v for k, v in self.items()}

    def __getitem__(self, key: str) -> str:
        if dict.__contains__(self, key):
            return super().__getitem__(key)
        return self._lower[key.lower()]

    def get(self, key: str, default: Any = None) -> Any:
        if dict.__contains__(self, key):
            return super().get(key, default)
        return self._lower.get(key.lower(), default)

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        return dict.__contains__(self, key) or key.lower() in self._lower


@dataclass
class RecordedHttpRequest:
    method: str
    url: str
    headers: dict[str, str]
    params: dict[str, Any] | None = None
    json_body: Any = None
    text_body: str | None = None
    timeout: Any = None


class FakeClientResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        json_data: Any = None,
        text_data: str | None = None,
        body_bytes: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        reason: str = "OK",
        url: str = "",
        method: str = "GET",
    ) -> None:
        self.status = status
        self.reason = reason
        self.url = url
        self.method = str(method or "GET").upper()
        self.headers = _CaseInsensitiveHeaders(headers)
        if body_bytes is not None:
            self._body = body_bytes
        elif text_data is not None:
            self._body = text_data.encode("utf-8")
        elif json_data is not None:
            self._body = json.dumps(json_data, ensure_ascii=False).encode("utf-8")
        else:
            self._body = b"{}"

    async def __aenter__(self) -> FakeClientResponse:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def read(self) -> bytes:
        return self._body

    async def text(self, encoding: str = "utf-8", errors: str = "strict") -> str:
        return self._body.decode(encoding, errors=errors)

    async def json(self, **kwargs: Any) -> Any:
        del kwargs
        return json.loads(self._body.decode("utf-8"))

    def raise_for_status(self) -> None:
        if self.status >= 400:
            target_url = yarl.URL(self.url or "https://fake.invalid")
            req_info = aiohttp.RequestInfo(
                url=target_url,
                method=self.method or "GET",
                headers=CIMultiDictProxy(CIMultiDict()),
                real_url=target_url,
            )
            raise aiohttp.ClientResponseError(
                request_info=req_info,
                history=(),
                status=self.status,
                message=self.reason,
                headers=CIMultiDictProxy(CIMultiDict(self.headers)),
            )


class _FakeRequestContextManager:
    def __init__(self, coro: Awaitable[FakeClientResponse]) -> None:
        self._coro = coro
        self._resp: FakeClientResponse | None = None

    async def __aenter__(self) -> FakeClientResponse:
        self._resp = await self._coro
        return self._resp

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def __await__(self) -> Any:
        return self._coro.__await__()


class FakeAiohttpClientSession:
    """In-memory `aiohttp.ClientSession` replacement supporting `https://` without TLS."""

    def __init__(
        self,
        handler_or_routes: Any = None,
        *,
        recorded: list[RecordedHttpRequest] | None = None,
        default_timeout: Any = None,
        default_headers: Mapping[str, str] | None = None,
        **kwargs: Any,
    ) -> None:
        raw_headers = default_headers if default_headers is not None else kwargs.get("headers")
        self._default_headers: dict[str, str] = (
            dict(raw_headers) if isinstance(raw_headers, Mapping) else {}
        )
        self._handler_or_routes = handler_or_routes
        self.requests: list[RecordedHttpRequest] = (
            recorded if recorded is not None else []
        )
        self._default_timeout = default_timeout
        self.closed: bool = False
        self._queue: list[Any] = (
            list(handler_or_routes)
            if isinstance(handler_or_routes, list)
            else []
        )

    async def __aenter__(self) -> FakeAiohttpClientSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def close(self) -> None:
        self.closed = True

    async def _dispatch(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        data: Any = None,
        headers: Mapping[str, str] | None = None,
        timeout: Any = None,
    ) -> FakeClientResponse:
        if self.closed:
            raise RuntimeError("Session is closed")
        text_body = (
            data.decode("utf-8", errors="replace")
            if isinstance(data, bytes)
            else (str(data) if data is not None else None)
        )
        effective_timeout = timeout if timeout is not None else self._default_timeout
        merged_headers: dict[str, str] = dict(self._default_headers)
        if headers:
            lower_to_existing = {k.lower(): k for k in merged_headers}
            for k, v in headers.items():
                existing_key = lower_to_existing.get(k.lower())
                if existing_key is not None and existing_key != k:
                    merged_headers.pop(existing_key, None)
                merged_headers[k] = v
                lower_to_existing[k.lower()] = k
        req = RecordedHttpRequest(
            method=method.upper(),
            url=str(url),
            headers=_CaseInsensitiveHeaders(merged_headers),
            params=dict(params) if params else None,
            json_body=json_body,
            text_body=text_body,
            timeout=effective_timeout,
        )
        self.requests.append(req)

        spec: Any
        if callable(self._handler_or_routes):
            spec = self._handler_or_routes(req)
            if asyncio.iscoroutine(spec):
                spec = await spec
        elif isinstance(self._handler_or_routes, list):
            if not self._queue:
                raise AssertionError(f"Unexpected extra HTTP request: {req.method} {req.url}")
            spec = self._queue.pop(0)
        elif isinstance(self._handler_or_routes, Mapping):
            parsed = urlparse(req.url)
            spec = (
                self._handler_or_routes.get((req.method, req.url))
                or self._handler_or_routes.get((req.method, parsed.path))
                or self._handler_or_routes.get(req.url)
                or self._handler_or_routes.get(parsed.path)
            )
            if callable(spec):
                spec = spec(req)
                if asyncio.iscoroutine(spec):
                    spec = await spec
        else:
            spec = {"status": 200, "json": {}}

        if isinstance(spec, FakeClientResponse):
            return spec
        if isinstance(spec, BaseException):
            raise spec
        if not isinstance(spec, Mapping):
            return FakeClientResponse(
                status=200, json_data=spec, url=req.url, method=req.method
            )

        if spec.get("exc") is not None:
            exc = spec["exc"]
            if isinstance(exc, type) and issubclass(exc, BaseException):
                raise exc()
            raise exc

        sleep_sec = float(spec.get("sleep", 0.0) or 0.0)
        timeout_total = getattr(effective_timeout, "total", effective_timeout)
        if (
            sleep_sec > 0
            and isinstance(timeout_total, (int, float))
            and sleep_sec > float(timeout_total)
        ):
            raise asyncio.TimeoutError("Simulated request timeout")
        if sleep_sec > 0:
            await asyncio.sleep(sleep_sec)

        return FakeClientResponse(
            status=int(spec.get("status", 200)),
            json_data=spec.get("json"),
            text_data=spec.get("text"),
            body_bytes=spec.get("bytes"),
            headers=spec.get("headers"),
            reason=str(spec.get("reason", "OK")),
            url=req.url,
            method=req.method,
        )

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeRequestContextManager:
        return _FakeRequestContextManager(
            self._dispatch(
                method,
                url,
                params=kwargs.get("params"),
                json_body=kwargs.get("json"),
                data=kwargs.get("data"),
                headers=kwargs.get("headers"),
                timeout=kwargs.get("timeout"),
            )
        )

    def get(self, url: str, **kwargs: Any) -> _FakeRequestContextManager:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> _FakeRequestContextManager:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> _FakeRequestContextManager:
        return self.request("PUT", url, **kwargs)

    def patch(self, url: str, **kwargs: Any) -> _FakeRequestContextManager:
        return self.request("PATCH", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> _FakeRequestContextManager:
        return self.request("DELETE", url, **kwargs)


@contextmanager
def mock_aiohttp_session(
    handler_or_routes: Any = None,
) -> Iterator[list[RecordedHttpRequest]]:
    """Patch `aiohttp.ClientSession` with `FakeAiohttpClientSession`, returning recorded requests."""

    recorded: list[RecordedHttpRequest] = []

    def _factory(*args: Any, **kwargs: Any) -> FakeAiohttpClientSession:
        del args
        return FakeAiohttpClientSession(
            handler_or_routes,
            recorded=recorded,
            default_timeout=kwargs.get("timeout"),
            default_headers=kwargs.get("headers"),
        )

    with patch.object(aiohttp, "ClientSession", side_effect=_factory):
        yield recorded


class LocalAiohttpTestServer:
    """Real loopback `aiohttp.test_utils.TestServer` wrapper for HTTP socket tests."""

    def __init__(
        self,
        handler: Callable[[web.Request, RecordedHttpRequest], Awaitable[web.StreamResponse] | web.StreamResponse]
        | None = None,
    ) -> None:
        self._handler = handler
        self.requests: list[RecordedHttpRequest] = []
        self._app = web.Application()
        self._app.router.add_route("*", "/{tail:.*}", self._handle)
        self._server: TestServer | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        return str(self._server.make_url("/")).rstrip("/")

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        raw_body = await request.read()
        text_body = raw_body.decode("utf-8", errors="replace") if raw_body else None
        json_body = None
        if text_body:
            try:
                json_body = json.loads(text_body)
            except ValueError:
                json_body = None
        rec = RecordedHttpRequest(
            method=request.method,
            url=str(request.url),
            headers=_CaseInsensitiveHeaders(request.headers),
            params=dict(request.query),
            json_body=json_body,
            text_body=text_body,
        )
        self.requests.append(rec)
        if self._handler is not None:
            resp = self._handler(request, rec)
            if asyncio.iscoroutine(resp):
                return await resp
            return resp
        return web.json_response({"ok": True})

    async def __aenter__(self) -> LocalAiohttpTestServer:
        self._server = TestServer(self._app)
        await self._server.start_server()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._server is not None:
            await self._server.close()
            self._server = None


@dataclass
class DashboardMockState:
    username: str = "astrbot"
    password: str = "test-pass"
    token: str = "mock-dashboard-token"
    personas: dict[str, dict[str, Any]] = field(default_factory=dict)
    tools: list[dict[str, Any]] = field(default_factory=list)
    providers: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {
            "gpt-6-luna": {"status": "available", "model": "gpt-6-luna"}
        }
    )
    chat_sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    requests: list[dict[str, Any]] = field(default_factory=list)


class SyncDashboardMockServer:
    """Threaded loopback HTTP server mocking AstrBot Dashboard `/api/v1/*` routes."""

    def __init__(self, state: DashboardMockState | None = None) -> None:
        self.state = state or DashboardMockState()
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def api_base(self) -> str:
        return f"{self.base_url}/api/v1"

    def __enter__(self) -> SyncDashboardMockServer:
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def _send_json(self, code: int, payload: Any) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_json(self) -> Any:
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0:
                    return None
                raw = self.rfile.read(length)
                return json.loads(raw.decode("utf-8"))

            def _is_authed(self) -> bool:
                return self.headers.get("Authorization") == f"Bearer {outer.state.token}"

            def _dispatch(self, method: str) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                body = self._read_json()
                with outer._lock:
                    outer.state.requests.append(
                        {
                            "method": method,
                            "path": path,
                            "headers": dict(self.headers),
                            "body": body,
                        }
                    )
                    if path == "/" and method == "GET":
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html")
                        self.end_headers()
                        self.wfile.write(b"<html>AstrBot Mock</html>")
                        return
                    if path == "/api/v1/auth/login" and method == "POST":
                        if (
                            isinstance(body, dict)
                            and body.get("username") == outer.state.username
                            and body.get("password") == outer.state.password
                        ):
                            self._send_json(200, {"status": "ok", "data": {"token": outer.state.token}})
                        else:
                            self._send_json(401, {"status": "error", "message": "unauthorized"})
                        return
                    if not self._is_authed():
                        self._send_json(401, {"status": "error", "message": "missing or invalid token"})
                        return
                    if path == "/api/v1/personas" and method == "POST":
                        pid = str((body or {}).get("persona_id") or "")
                        if pid in outer.state.personas:
                            self._send_json(409, {"status": "error", "message": "already exists"})
                            return
                        outer.state.personas[pid] = dict(body or {})
                        self._send_json(200, {"status": "ok", "data": outer.state.personas[pid]})
                        return
                    if path == "/api/v1/personas/by-id" and method == "PUT":
                        pid = str((body or {}).get("persona_id") or "")
                        outer.state.personas[pid] = dict(body or {})
                        self._send_json(200, {"status": "ok", "data": outer.state.personas[pid]})
                        return
                    if path == "/api/v1/tools" and method == "GET":
                        self._send_json(200, {"status": "ok", "data": list(outer.state.tools)})
                        return
                    if path.startswith("/api/v1/tools/") and path.endswith("/permission") and method == "PATCH":
                        tool_name = path[len("/api/v1/tools/") : -len("/permission")]
                        perm = (body or {}).get("permission")
                        for tool in outer.state.tools:
                            if tool.get("name") == tool_name:
                                tool["permission"] = perm
                                self._send_json(200, {"status": "ok", "data": tool})
                                return
                        self._send_json(404, {"status": "error", "message": f"unknown tool {tool_name}"})
                        return
                    if path.startswith("/api/v1/providers/") and path.endswith("/test") and method == "POST":
                        pid = path[len("/api/v1/providers/") : -len("/test")]
                        prov = outer.state.providers.get(pid)
                        if prov is None:
                            self._send_json(404, {"status": "error", "message": "provider not found"})
                            return
                        self._send_json(200, {"status": "ok", "data": dict(prov)})
                        return
                    if path.startswith("/api/v1/chat/sessions/") and method == "GET":
                        sid = path[len("/api/v1/chat/sessions/") :]
                        sess = outer.state.chat_sessions.get(sid)
                        if sess is None:
                            self._send_json(404, {"status": "error", "message": "session not found"})
                            return
                        self._send_json(200, {"status": "ok", "data": dict(sess)})
                        return
                    self._send_json(404, {"status": "error", "message": f"not found: {path}"})

            def do_GET(self) -> None:
                self._dispatch("GET")

            def do_POST(self) -> None:
                self._dispatch("POST")

            def do_PUT(self) -> None:
                self._dispatch("PUT")

            def do_PATCH(self) -> None:
                self._dispatch("PATCH")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


# ---------------------------------------------------------------------------
# 4. Synthetic Secrets & Config Sandbox
# ---------------------------------------------------------------------------


_MISSING = object()


@contextmanager
def temp_environ(**overrides: str | None) -> Iterator[None]:
    """Temporarily override `os.environ` keys and restore exact prior state."""

    saved: dict[str, Any] = {}
    for key, val in overrides.items():
        saved[key] = os.environ.get(key, _MISSING)
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val
    try:
        yield
    finally:
        for key, prev in saved.items():
            if prev is _MISSING:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev


class ConfigSandbox:
    """Temporary directory holding isolated secrets, configs, outbox, and audit logs."""

    def __init__(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="astrbot_e2e_cfg_")
        self._cleaned = False
        self.root = Path(self._tmpdir.name)
        self.secrets_dir = self.root / "secrets"
        self.secrets_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.listener_dir = self.data_dir / "plugin_data" / "wechat_desktop"
        self.listener_dir.mkdir(parents=True, exist_ok=True)
        self.api_ops_dir = self.data_dir / "plugin_data" / "api_ops"
        self.api_ops_dir.mkdir(parents=True, exist_ok=True)
        self.api_ops_file = self.secrets_dir / "api-ops.json"
        self.credentials_file = self.secrets_dir / "wechat.env"
        self.mcp_token_file = self.secrets_dir / "agent-mcp-token"
        self.listener_json = self.listener_dir / "listener.json"
        self.outbox_json = self.listener_dir / "agent-outbox.json"
        self.audit_jsonl = self.api_ops_dir / "audit.jsonl"

    def __enter__(self) -> ConfigSandbox:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        if not self._cleaned:
            self._cleaned = True
            self._tmpdir.cleanup()

    def write_api_ops_secrets(
        self,
        data: Mapping[str, Any] | None = None,
        **overrides: Any,
    ) -> Path:
        payload: dict[str, Any] = {
            "owner_wxid": "wxid_owner",
            "owner_ids": ["wxid_owner", "astrbot", "wechatadmin"],
            "public_models": ["gpt-6-luna", "claude-sonnet-4"],
            "sub2api": {
                "base_url": "https://sub2api.example.invalid",
                "read_key": "sub2-scoped-read-key",
                "scoped_admin_key": "sub2-scoped-read-key",
                "write_key": "sub2-primary-write-key",
                "primary_key": "sub2-primary-write-key",
            },
            "newapi": {
                "base_url": "https://newapi.example.invalid",
                "admin_token": "newapi-admin-token-placeholder",
                "user_id": "1",
            },
            "watchdog": {"enabled": False},
        }
        if data is not None:
            for k, v in data.items():
                if isinstance(v, Mapping) and isinstance(payload.get(k), dict):
                    payload[k] = {**payload[k], **dict(v)}
                else:
                    payload[k] = v
        for k, v in overrides.items():
            if isinstance(v, Mapping) and isinstance(payload.get(k), dict):
                payload[k] = {**payload[k], **dict(v)}
            else:
                payload[k] = v
        self.api_ops_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        try:
            os.chmod(self.api_ops_file, 0o600)
        except OSError:
            pass
        return self.api_ops_file

    def write_wechat_credentials(
        self,
        username: str = "test-user",
        password: str = "test-password",
    ) -> Path:
        self.credentials_file.write_text(
            f"CUSTOM_USER={username}\nPASSWORD={password}\n",
            encoding="utf-8",
        )
        return self.credentials_file

    def write_mcp_token(self, token: str = "test-mcp-token-6190") -> Path:
        self.mcp_token_file.write_text(token, encoding="utf-8")
        return self.mcp_token_file

    def write_listener_config(
        self,
        *,
        enabled: bool = False,
        target: str = "示例联系人",
        interval_seconds: int = 1,
    ) -> Path:
        self.listener_json.write_text(
            json.dumps(
                {
                    "enabled": enabled,
                    "target": target,
                    "interval_seconds": interval_seconds,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return self.listener_json

    def write_outbox(self, records: dict[str, Any] | None = None) -> Path:
        self.outbox_json.write_text(
            json.dumps(records or {}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return self.outbox_json

    def read_audit_jsonl(self, path: Path | None = None) -> list[dict[str, Any]]:
        target = path or self.audit_jsonl
        if not target.exists():
            return []
        entries: list[dict[str, Any]] = []
        for line in target.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped:
                entries.append(json.loads(stripped))
        return entries

    @contextmanager
    def apply_env(
        self,
        *,
        adapter_mode: str = "platform",
        api_url: str = "http://127.0.0.1:3000",
        **extra: str | None,
    ) -> Iterator[None]:
        env_map: dict[str, str | None] = {
            "WECHAT_ADAPTER_MODE": adapter_mode,
            "WECHAT_API_URL": api_url,
            "WECHAT_CREDENTIALS_FILE": str(self.credentials_file),
            "WECHAT_MCP_TOKEN_FILE": str(self.mcp_token_file),
            "WECHAT_DATA_DIR": str(self.listener_dir),
            "WECHAT_LISTENER_DIR": str(self.listener_dir),
            "API_OPS_DATA_DIR": str(self.api_ops_dir),
            "API_OPS_SECRET_FILE": str(self.api_ops_file),
            "API_OPS_AUDIT_FILE": str(self.audit_jsonl),
        }
        env_map.update(extra)
        with temp_environ(**env_map):
            yield


# ---------------------------------------------------------------------------
# 5. Fake NativeClient, PelorusClient & UISnapshot Drivers
# ---------------------------------------------------------------------------


class FakeNativeClient:
    """In-memory async test double matching `bridge_plugin.native_client.NativeClient`."""

    def __init__(self, *, self_username: str = "wxid_self") -> None:
        self.self_username = self_username
        self._contacts: dict[str, dict[str, Any]] = {}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._messages: dict[str, list[dict[str, Any]]] = {}
        self._moments: list[dict[str, Any]] = []
        self._sns_errors: list[dict[str, Any]] = []
        self._controls: dict[str, Any] = {"controls": []}
        self.queries: list[tuple[str, dict[str, Any]]] = []
        self._next_exc: BaseException | None = None
        self._seq = 100

    def fail_next(self, exc: BaseException) -> None:
        self._next_exc = exc

    def add_session(
        self,
        username: str,
        *,
        nick_name: str = "",
        remark: str = "",
        alias: str = "",
        summary: str = "",
        unread_count: int = 0,
        last_timestamp: int = 1700000000,
        last_msg_locald_id: int = 0,
        last_msg_sender: int = 2,
    ) -> None:
        display_name = remark or nick_name or username
        self._contacts[username] = {
            "username": username,
            "nick_name": nick_name or display_name,
            "remark": remark,
            "alias": alias,
            "display_name": display_name,
        }
        self._sessions[username] = {
            "username": username,
            "display_name": display_name,
            "is_group": username.endswith("@chatroom"),
            "summary": summary,
            "unread_count": unread_count,
            "last_timestamp": last_timestamp,
            "last_msg_locald_id": last_msg_locald_id,
            "last_msg_sender": last_msg_sender,
        }
        self._messages.setdefault(username, [])

    def push_message(
        self,
        target_username: str,
        *,
        sender: str | None = None,
        text: str = "",
        local_type: int = 1,
        local_id: int | None = None,
        server_id: int | None = None,
        sort_seq: int | None = None,
        created_at: int = 1700000000,
        mentions: dict[str, Any] | None = None,
        app_message: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if target_username not in self._sessions:
            self.add_session(target_username)
        msgs = self._messages.setdefault(target_username, [])
        self._seq += 1
        lid = local_id if local_id is not None else (max((m["local_id"] for m in msgs), default=0) + 1)
        sid = server_id if server_id is not None else 20_000 + lid
        sseq = sort_seq if sort_seq is not None else self._seq
        actual_sender = sender if sender is not None else target_username
        direction = (
            "unknown"
            if actual_sender is None
            else ("outgoing" if actual_sender == self.self_username else "incoming")
        )
        msg: dict[str, Any] = {
            "id": str(sid),
            "local_id": lid,
            "server_id": sid,
            "sort_seq": sseq,
            "created_at": created_at,
            "type": local_type,
            "sender": actual_sender,
            "direction": direction,
            "text": text,
            "status": 2,
            "mentions": mentions
            or {"at_user_ids": [], "at_self": False, "at_all": False},
        }
        if app_message is not None:
            msg["app_message"] = app_message
        if metadata is not None:
            msg["metadata"] = metadata
        msgs.append(msg)
        sess = self._sessions[target_username]
        sess["summary"] = text
        sess["last_timestamp"] = created_at
        sess["last_msg_locald_id"] = lid
        sess["last_msg_sender"] = 1 if actual_sender == self.self_username else 2
        if direction == "incoming":
            sess["unread_count"] = int(sess.get("unread_count", 0)) + 1
        return msg

    def push_moment(self, moment: dict[str, Any]) -> None:
        self._moments.append(dict(moment))

    def _resolve_target(self, target: str) -> dict[str, str]:
        if target in self._contacts:
            c = self._contacts[target]
            return {"username": c["username"], "display_name": c["display_name"]}
        matches = [
            c
            for c in self._contacts.values()
            if target in (c.get("nick_name"), c.get("remark"))
        ]
        if not matches:
            raise RuntimeError("NativeDataUnavailable: TargetNotFound")
        if len(matches) > 1:
            raise RuntimeError("NativeDataUnavailable: TargetAmbiguous")
        c = matches[0]
        return {"username": c["username"], "display_name": c["display_name"]}

    async def query(self, method: str, **arguments: Any) -> dict[str, Any] | list[Any]:
        if method in {"contacts", "sessions", "moments", "sns_errors"}:
            arguments.setdefault("target", "*")
        self.queries.append((method, dict(arguments)))
        if self._next_exc is not None:
            exc = self._next_exc
            self._next_exc = None
            raise exc

        limit = int(arguments.get("limit", 100))
        target = str(arguments.get("target", "*"))

        if method == "sessions":
            rows = sorted(
                self._sessions.values(),
                key=lambda s: int(s.get("last_timestamp", 0)),
                reverse=True,
            )
            if target == "*":
                return {"target": "*", "sessions": [dict(r) for r in rows[:limit]]}
            resolved = self._resolve_target(target)
            filtered = [dict(r) for r in rows if r["username"] == resolved["username"]][:limit]
            return {
                "target": target,
                "resolve": resolved,
                "display_name": resolved["display_name"],
                "sessions": filtered,
            }

        if method == "messages":
            resolved = self._resolve_target(target)
            uname = resolved["username"]
            msgs = [dict(m) for m in self._messages.get(uname, [])][-limit:]
            return {
                "target": target,
                "username": uname,
                "self_username": self.self_username,
                "resolve": resolved,
                "display_name": resolved["display_name"],
                "is_group": uname.endswith("@chatroom"),
                "messages": msgs,
            }

        if method == "contacts":
            if target == "*":
                return {"contacts": [dict(c) for c in list(self._contacts.values())[:limit]]}
            resolved = self._resolve_target(target)
            c = self._contacts[resolved["username"]]
            return {
                "target": target,
                "resolve": resolved,
                "display_name": resolved["display_name"],
                "contacts": [dict(c)],
            }

        if method == "moments":
            return {"target": target, "moments": [dict(m) for m in self._moments[:limit]]}

        if method == "sns_errors":
            return {"errors": [dict(e) for e in self._sns_errors[:limit]]}

        if method == "controls":
            return dict(self._controls)

        raise RuntimeError(f"NativeDataUnavailable: UnsupportedMethod({method})")

    async def sns_errors(self, *, target: str = "*", limit: int = 100) -> dict[str, Any]:
        res = await self.query("sns_errors", target=target, limit=limit)
        assert isinstance(res, dict)
        return res

    async def controls(
        self,
        *,
        window_rect: tuple[int, int, int, int],
        main_window_rect: tuple[int, int, int, int],
        application_pid: int | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "window_rect": list(window_rect),
            "main_window_rect": list(main_window_rect),
        }
        if application_pid is not None:
            args["application_pid"] = application_pid
        res = await self.query("controls", **args)
        assert isinstance(res, dict)
        return res


def make_ui_tree(
    *,
    window_id: int = 8,
    window_rect: Sequence[int] = (295, 0, 1100, 590),
    current_target: str = "示例联系人",
    visible_sessions: Sequence[str] = ("示例联系人",),
    messages: Sequence[str] = (),
    draft: str = "",
    send_enabled: bool | None = None,
    duplicate_header: bool = False,
) -> dict[str, Any]:
    """Generate a Pelorus window payload parseable by `bridge_plugin.ui_snapshot.parse_snapshot`."""

    rect = list(window_rect)
    is_send_enabled = bool(draft) if send_enabled is None else bool(send_enabled)

    session_items = [
        {
            "role": "list item",
            "name": name,
            "bounds": [20, 90 + idx * 54, 210, 48],
            "children": [],
        }
        for idx, name in enumerate(visible_sessions)
    ]
    message_items = [
        {
            "role": "list item",
            "name": text,
            "bounds": [260, 80 + idx * 36, 780, 32],
            "children": [],
        }
        for idx, text in enumerate(messages)
    ]
    header_nodes = [
        {
            "role": "label",
            "name": current_target,
            "bounds": [260, 14, 240, 28],
            "children": [],
        }
    ]
    if duplicate_header:
        header_nodes.append(
            {
                "role": "label",
                "name": current_target,
                "bounds": [520, 14, 240, 28],
                "children": [],
            }
        )

    return {
        "id": window_id,
        "rect": rect,
        "tree": {
            "role": "window",
            "name": "微信",
            "bounds": [0, 0, rect[2], rect[3]],
            "children": [
                *header_nodes,
                {
                    "role": "list",
                    "name": "会话",
                    "bounds": [12, 70, 224, 480],
                    "children": session_items,
                },
                {
                    "role": "list",
                    "name": "消息",
                    "bounds": [250, 60, 820, 360],
                    "children": message_items,
                },
                {
                    "role": "text",
                    "name": "输入",
                    "text": draft,
                    "states": {"editable": True},
                    "bounds": [255, 440, 720, 110],
                    "children": [],
                },
                {
                    "role": "button",
                    "name": "发送",
                    "states": {"enabled": is_send_enabled},
                    "bounds": [980, 520, 88, 36],
                    "children": [],
                },
            ],
        },
    }


def make_ui_snapshot(
    *,
    window_id: int = 8,
    target_verified: bool = True,
    messages: Sequence[str] = (),
    draft: str = "",
    send_enabled: bool = False,
    input_point: tuple[float, float] | None = (910.0, 495.0),
    target_row_point: tuple[float, float] | None = (420.0, 114.0),
) -> Any:
    """Construct a `bridge_plugin.ui_snapshot.UISnapshot` directly for unit/E2E tests."""

    from bridge_plugin.ui_snapshot import UISnapshot

    return UISnapshot(
        window_id=window_id,
        target_verified=target_verified,
        messages=list(messages),
        draft=draft,
        send_enabled=send_enabled,
        input_point=input_point,
        target_row_point=target_row_point,
    )


class FakePelorusClient:
    """Stateful async Pelorus double compatible with `DesktopControl` and `PelorusClient`."""

    _TINY_PNG = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00"
        b"\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    def __init__(
        self,
        *,
        window_id: int = 8,
        window_rect: Sequence[int] = (295, 0, 1100, 590),
        current_target: str = "示例联系人",
        visible_sessions: Sequence[str] = ("示例联系人",),
        searchable_sessions: Mapping[str, str] | None = None,
        draft: str = "",
        focused: bool = True,
        native_client: FakeNativeClient | None = None,
        target_username_map: Mapping[str, str] | None = None,
    ) -> None:
        self.window_id = window_id
        self.window_rect = list(window_rect)
        self.current_target = current_target
        self.visible_sessions = list(visible_sessions)
        self.searchable_sessions = dict(searchable_sessions or {})
        self.draft = draft
        self.focused = focused
        self.native_client = native_client
        self.target_username_map = dict(target_username_map or {})
        self.messages: list[str] = []
        self.actions: list[tuple[str, dict[str, Any]]] = []
        self.search_query: str | None = None
        self.next_error: BaseException | None = None
        self.duplicate_header = False

    def fail_next(self, exc: BaseException) -> None:
        self.next_error = exc

    async def desktop(self, *, timeout: float | None = None) -> dict[str, Any]:
        del timeout
        if self.next_error is not None:
            exc = self.next_error
            self.next_error = None
            raise exc
        return {
            "wm": "labwc",
            "focus": self.window_id if self.focused else self.window_id + 99,
            "outputs": [{"name": "HEADLESS-1", "rect": [0, 0, 1920, 1080]}],
            "windows": [
                {
                    "id": self.window_id,
                    "title": "微信",
                    "app_id": "wechat",
                    "rect": list(self.window_rect),
                    "focused": self.focused,
                }
            ],
        }

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
        write: bool = False,
    ) -> dict[str, Any]:
        del method, payload, timeout, write
        if self.next_error is not None:
            exc = self.next_error
            self.next_error = None
            raise exc
        if path == "/api/pelorus/desktop":
            return await self.desktop()
        if path == f"/api/pelorus/window/{self.window_id}/tree":
            sessions = list(self.visible_sessions)
            if self.search_query and self.search_query in self.searchable_sessions:
                sessions = [self.searchable_sessions[self.search_query]]
            elif self.search_query and self.search_query in self.visible_sessions:
                sessions = [self.search_query]
            return make_ui_tree(
                window_id=self.window_id,
                window_rect=self.window_rect,
                current_target=self.current_target,
                visible_sessions=sessions,
                messages=self.messages,
                draft=self.draft,
                duplicate_header=self.duplicate_header,
            )
        raise RuntimeError(f"Unexpected FakePelorusClient path: {path}")

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout: float | None = None,
        write: bool = False,
    ) -> dict[str, Any]:
        del timeout, write
        if self.next_error is not None:
            exc = self.next_error
            self.next_error = None
            raise exc
        self.actions.append((name, dict(arguments)))
        if name == "look":
            return {"text": f"window #{self.window_id} target={self.current_target}"}
        if name == "screenshot":
            return {"image": base64.b64encode(self._TINY_PNG).decode("ascii")}
        return {"ok": True}

    async def observe(self) -> str:
        desktop = await self.desktop()
        look = await self.call_tool("look", {"window": self.window_id})
        return f"desktop={desktop}\n{look['text']}"

    async def act(self, action: str, arguments: dict[str, Any]) -> dict[str, Any]:
        from bridge_plugin.pelorus_client import PelorusError, validate_action

        checked = validate_action(action, arguments)
        desktop = await self.desktop()
        if desktop.get("focus") != self.window_id:
            raise PelorusError("当前焦点不在微信窗口")
        left, top, width, height = self.window_rect
        for field in ("at", "from", "to"):
            if field in checked:
                x, y = checked[field]
                if not (left <= x < left + width and top <= y < top + height):
                    raise PelorusError("坐标位于微信窗口之外")

        self.actions.append((action, dict(checked)))
        if action == "key":
            keys = str(checked.get("keys") or "")
            if keys.lower() == "ctrl+f":
                self.search_query = ""
            elif keys == "Return" and self.draft:
                sent_text = self.draft
                self.messages.append(sent_text)
                self.draft = ""
                if self.native_client is not None:
                    target_uname = self.target_username_map.get(
                        self.current_target, self.current_target
                    )
                    self.native_client.push_message(
                        target_uname,
                        sender=self.native_client.self_username,
                        text=sent_text,
                    )
        elif action == "type":
            typed = str(checked.get("text") or "")
            if self.search_query is not None and checked.get("replace"):
                self.search_query = typed
            else:
                self.draft = typed if checked.get("replace") else (self.draft + typed)
        elif action == "click":
            x, y = checked["at"]
            # Map left-side session list clicks (`y >= 90`) back to session index
            local_x = x - left
            local_y = y - top
            sessions = list(self.visible_sessions)
            if self.search_query and self.search_query in self.searchable_sessions:
                sessions = [self.searchable_sessions[self.search_query]]
            elif self.search_query and self.search_query in self.visible_sessions:
                sessions = [self.search_query]
            if 12 <= local_x <= 240 and local_y >= 90:
                idx = int((local_y - 90) // 54)
                if 0 <= idx < len(sessions):
                    self.current_target = sessions[idx]
                    self.search_query = None

        return {"ok": True}

    async def screenshot_current_wechat(self) -> tuple[int, bytes]:
        await self.desktop()
        await self.call_tool("screenshot", {})
        return self.window_id, self._TINY_PNG


__all__ = [
    "REPO_ROOT",
    "make_plain_snapshot_reader",
    "SyntheticWeChatDBBuilder",
    "StubBaseMessageComponent",
    "StubPlain",
    "StubAt",
    "StubAtAll",
    "StubImage",
    "StubJson",
    "StubRecord",
    "StubFile",
    "StubMessageChain",
    "StubMessageEventResult",
    "StubCommandResult",
    "StubEventResultType",
    "StubResultContentType",
    "StubMessageType",
    "StubMessageMember",
    "StubPlatformMetadata",
    "StubMessageSession",
    "StubMessageSesion",
    "StubAstrBotMessage",
    "StubPlatform",
    "StubAstrMessageEvent",
    "make_event",
    "StubToolSchema",
    "StubFunctionTool",
    "StubToolSet",
    "StubProviderRequest",
    "StubLLMResponse",
    "StubPermissionType",
    "StubFilter",
    "StubPersonaManager",
    "StubProviderManager",
    "StubPlatformManager",
    "StubContext",
    "StubStar",
    "StubTextContent",
    "StubImageContent",
    "StubCallToolResult",
    "StubTool",
    "StubMcpServer",
    "StubStreamableHTTPSessionManager",
    "StubTransportSecuritySettings",
    "AstrBotStubRegistry",
    "register_platform_adapter",
    "astrbot_runtime_stub",
    "install_astrbot_stubs",
    "RecordedHttpRequest",
    "FakeClientResponse",
    "FakeAiohttpClientSession",
    "mock_aiohttp_session",
    "LocalAiohttpTestServer",
    "DashboardMockState",
    "SyncDashboardMockServer",
    "temp_environ",
    "ConfigSandbox",
    "FakeNativeClient",
    "make_ui_tree",
    "make_ui_snapshot",
    "FakePelorusClient",
]
