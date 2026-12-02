"""Read-only queries over authenticated Linux WeChat database snapshots."""

from __future__ import annotations

from contextlib import contextmanager
import copy
import ctypes
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Sequence
from xml.etree import ElementTree

try:
    import zstandard
except ImportError:
    zstandard = None

try:
    from .cipher_snapshot import CipherSnapshotError, KeyRecord, read_snapshot
except ImportError:
    from cipher_snapshot import CipherSnapshotError, KeyRecord, read_snapshot


MAX_MESSAGE_LIMIT = 100
MAX_DECOMPRESSED_BYTES = 2 * 1024 * 1024
TEXT_MESSAGE_TYPE = 1
IMAGE_MESSAGE_TYPE = 3
APP_MESSAGE_TYPE = 49
NO_COMPRESSION = 0
ZSTD_COMPRESSION = 4
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
ZSTD_CONTENTSIZE_ERROR = 0xFFFFFFFFFFFFFFFE
ZSTD_CONTENTSIZE_UNKNOWN = 0xFFFFFFFFFFFFFFFF
UINT64_MASK = (1 << 64) - 1

CONTACT_DB = "contact/contact.db"
SESSION_DB = "session/session.db"
MESSAGE_DB = "message/message_0.db"
SNS_DB = "sns/sns.db"

_ACCOUNT_DIRECTORY = re.compile(r"^(wxid_[A-Za-z0-9]+)(?:_[0-9]+)?$")
_MESSAGE_TABLE = re.compile(r"^Msg_[0-9a-f]{32}$")


class NativeDataError(RuntimeError):
    """An error whose type and text are safe for relay responses."""

    error = "NativeDataError"
    detail = "原生数据读取失败"

    def __init__(self, detail: str | None = None) -> None:
        super().__init__(detail or self.detail)
        self.public_detail = detail or self.detail


class InvalidRoot(NativeDataError):
    error = "InvalidRoot"
    detail = "db_storage 目录无效"


class SelfUsernameMismatch(NativeDataError):
    error = "SelfUsernameMismatch"
    detail = "本机微信账号与数据库目录或 Name2Id 不一致"


class DatabaseKeyMissing(NativeDataError):
    error = "KeyMissing"
    detail = "缺少数据库密钥"


class DatabaseKeyExpired(NativeDataError):
    error = "KeyExpired"
    detail = "数据库密钥无效或已过期"


class DatabaseSnapshotError(NativeDataError):
    error = "SnapshotError"
    detail = "无法取得一致的数据库快照"


class DatabaseQueryError(NativeDataError):
    error = "QueryError"
    detail = "数据库查询失败"


class TargetNotFound(NativeDataError):
    error = "TargetNotFound"
    detail = "目标不存在"


class TargetAmbiguous(NativeDataError):
    error = "TargetAmbiguous"
    detail = "目标名称不唯一"


class TextDecodeError(NativeDataError):
    error = "TextDecodeError"
    detail = "文本不是有效的 UTF-8"


class UnsupportedCompression(NativeDataError):
    error = "UnsupportedCompression"
    detail = "不支持该消息压缩格式"


class CompressionUnavailable(NativeDataError):
    error = "CompressionUnavailable"
    detail = "系统 Zstd 解压库不可用"


class CompressionLimitExceeded(NativeDataError):
    error = "CompressionLimitExceeded"
    detail = "消息解压后超过 2 MiB 限制"


def account_username(db_storage: str | os.PathLike[str]) -> tuple[str, str]:
    """Return ``(self_username, account_directory_name)`` for db_storage."""

    directory = Path(db_storage)
    if directory.name != "db_storage":
        raise InvalidRoot
    account_directory = directory.parent.name
    match = _ACCOUNT_DIRECTORY.fullmatch(account_directory)
    if match is None:
        raise InvalidRoot("db_storage 的账号目录无效")
    return match.group(1), account_directory


def _stable_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _display_name(row: Mapping[str, Any]) -> str:
    remark = row.get("remark")
    nickname = row.get("nick_name")
    if isinstance(remark, str) and remark:
        return remark
    if isinstance(nickname, str) and nickname:
        return nickname
    return str(row.get("username") or "")


def _decode_utf8(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise TextDecodeError from None
    if value is None:
        return ""
    raise TextDecodeError


def _sns_unsigned_tid(value: Any) -> str:
    number = _stable_int(value)
    if number is None:
        return str(value)
    return str(number & UINT64_MASK)


def _timeline_metadata(content: Any) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "author": None,
        "content_text": None,
        "create_time": None,
        "like_flag": None,
        "likes": [],
        "comments": [],
    }
    if isinstance(content, bytes):
        try:
            content = content.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return metadata
    if not isinstance(content, str):
        return metadata
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError:
        return metadata

    def local_name(element: ElementTree.Element) -> str:
        return element.tag.rsplit("}", 1)[-1] if isinstance(element.tag, str) else ""

    def first_child(
        element: ElementTree.Element,
        name: str,
    ) -> ElementTree.Element | None:
        return next(
            (child for child in element if local_name(child) == name),
            None,
        )

    def first_descendant(
        element: ElementTree.Element,
        name: str,
    ) -> ElementTree.Element | None:
        return next(
            (candidate for candidate in element.iter() if local_name(candidate) == name),
            None,
        )

    def text(
        element: ElementTree.Element | None,
        name: str,
    ) -> str | None:
        child = first_child(element, name) if element is not None else None
        if child is None or child.text is None or not child.text.strip():
            return None
        return child.text.strip()

    def integer(value: str | None) -> int | str | None:
        if value is None:
            return None
        try:
            return int(value)
        except ValueError:
            return value

    timeline = root if local_name(root) == "TimelineObject" else first_child(root, "TimelineObject")
    local_extra = first_child(root, "LocalExtraInfo")
    for field, names in (
        ("author", ("username", "author")),
        ("content_text", ("contentDesc",)),
        ("create_time", ("createTime",)),
    ):
        for name in names:
            value = text(timeline, name)
            if value is not None:
                metadata[field] = integer(value) if field == "create_time" else value
                break

    if local_extra is None:
        return metadata
    metadata["like_flag"] = integer(text(local_extra, "like_flag"))

    def list_items(
        container: ElementTree.Element | None,
    ) -> list[dict[str, Any]]:
        if container is None:
            return []
        items = []
        for item in container:
            username = text(item, "username")
            if username is None:
                continue
            parsed: dict[str, Any] = {
                "username": username,
                "nickname": text(item, "nickname") or "",
                "type": integer(text(item, "type")),
                "create_time": integer(text(item, "create_time")),
                "is_local_added": integer(text(item, "is_local_added")),
                "comment_id": integer(text(item, "comment_id")),
                "comment_64id": integer(text(item, "comment_64id")),
                "b_deleted": integer(text(item, "b_deleted")),
            }
            for field in ("content", "comment_content"):
                value = text(item, field)
                if value is not None:
                    parsed[field] = value
            items.append(parsed)
        return items

    metadata["likes"] = list_items(
        first_descendant(local_extra, "like_user_list"),
    )
    metadata["comments"] = list_items(
        first_descendant(local_extra, "comment_user_list"),
    )
    return metadata


_zstd_library: ctypes.CDLL | None = None
_zstd_lock = threading.Lock()


def _load_zstd_library() -> ctypes.CDLL:
    global _zstd_library
    with _zstd_lock:
        if _zstd_library is None:
            try:
                library = ctypes.CDLL("libzstd.so.1")
            except OSError:
                raise CompressionUnavailable from None
            library.ZSTD_getFrameContentSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            library.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
            library.ZSTD_decompress.argtypes = [
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_void_p,
                ctypes.c_size_t,
            ]
            library.ZSTD_decompress.restype = ctypes.c_size_t
            library.ZSTD_isError.argtypes = [ctypes.c_size_t]
            library.ZSTD_isError.restype = ctypes.c_uint
            library.ZSTD_getErrorName.argtypes = [ctypes.c_size_t]
            library.ZSTD_getErrorName.restype = ctypes.c_char_p
            _zstd_library = library
        return _zstd_library


_REDACTED_SENTINEL = "\x00"

_SECRET_WORD_CORE = (
    r"(?:"
    r"(?:api|secret|private|access|signing|encryption|master|hmac|aes|rsa|ssh|jwt|oauth|webhook|app|client|bot|auth|session|refresh)[-_]?keys?|"
    r"tokens?|secrets?|passwords?|passwds?|pwd|"
    r"tickets?|authorization|auth|sig|signature|cookies?|credentials?|"
    r"session[-_]?id"
    r")"
)
_KEY_PREFIX = (
    r"_*(?:[A-Za-z0-9]+[-_.])*"
    r"(?:(?-i:[A-Za-z0-9]*[a-z0-9](?=[A-Z]))|(?-i:[A-Z]+(?=[A-Z][a-z])))?"
)
_KEY_SUFFIX = (
    r"(?:[-_.](?:v?\d+|prod|dev|key|keys|val|value|id|code|str|data|hash|hex|secret|token))*"
)

_XML_SECRET_TAG_CORE = rf"(?:url|lowurl|dataurl|thumburl|cdnthumburl|{_SECRET_WORD_CORE})"
_XML_TAG_NAME_PATTERN = (
    r"(?:[A-Za-z_][A-Za-z0-9_-]*:)?"
    + _KEY_PREFIX
    + _XML_SECRET_TAG_CORE
    + _KEY_SUFFIX
)
_SENSITIVE_XML_TAG_RE = re.compile(rf"^(?:{_XML_TAG_NAME_PATTERN})$", re.IGNORECASE)
_XML_SCAN_TAG_RE = re.compile(
    r"""<(/?)\s*([A-Za-z_][A-Za-z0-9_.:-]*)(?:\s(?:[^<>"']|"[^"]*"|'[^']*')*|/?)>"""
)
_XML_TAG_RE = _XML_SCAN_TAG_RE
_URL_RE = re.compile(r"https?://[^\s<>\"'\x00]+", re.IGNORECASE)

_KV_KEY_PATTERN = _KEY_PREFIX + _SECRET_WORD_CORE + _KEY_SUFFIX
_QUOTED_OR_UNCLOSED_VALUE = (
    r'"(?:[^"\\]|\\.)*"'
    r'|"[^\n"]*'
    r"|'(?:[^'\\]|\\.)*'"
    r"|'[^\n']*"
)
_KV_VALUE_PATTERN = (
    rf"(?:{_QUOTED_OR_UNCLOSED_VALUE}"
    rf"|(?:Bearer|Basic|Token)[ \t]+(?:{_QUOTED_OR_UNCLOSED_VALUE}|[^\s&\"',;<>]+)"
    rf"|[^\s&\"',;<>]+)"
)
_KV_SECRET_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9_.-])"
    rf'(?:"{_KV_KEY_PATTERN}"|\'{_KV_KEY_PATTERN}\'|{_KV_KEY_PATTERN})'
    rf"[ \t]*[=:][ \t]*"
    rf"{_KV_VALUE_PATTERN}"
)

_BEARER_LOWERCASE_STOPWORDS = (
    r"(?!(?:certificate|certificates|information|identification|instruments|responsibility)\b)"
)
_BEARER_CRED_TOKEN = (
    r"(?:"
    r"\x00"
    r"|(?=[A-Za-z0-9._~+/=-]{3,}(?![A-Za-z0-9_~+/=-]))"
    r"(?=[A-Za-z0-9._~+/=-]*[0-9_+/=~-])"
    r"(?=[A-Za-z0-9._~+/=-]*[A-Za-z0-9])"
    r"[A-Za-z0-9._~+/=-]*[A-Za-z0-9_~+/=-]"
    r"|(?=[A-Za-z0-9._~+/=-]{6,}(?![A-Za-z0-9_~+/=-]))"
    r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_~+/=-]+)+"
    r"|(?-i:[A-Za-z0-9]*[a-z0-9][A-Z][A-Za-z0-9]{2,})(?![A-Za-z0-9_~+/=-])"
    r"|(?-i:[A-Z]{6,})(?![A-Za-z0-9_~+/=-])"
    rf"|(?-i:{_BEARER_LOWERCASE_STOPWORDS}[a-z]{{12,}})(?![A-Za-z0-9_~+/=-])"
    r")"
)
_BEARER_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9_.-])Bearer[ \t]+(?:{_QUOTED_OR_UNCLOSED_VALUE}|{_BEARER_CRED_TOKEN})"
)
_SK_SECRET_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+")
_REFER_FIELDS = ("svrid", "type", "fromusr", "chatusr", "displayname", "content")


def _is_sensitive_xml_tag(tag_name: str) -> bool:
    return bool(tag_name) and _SENSITIVE_XML_TAG_RE.fullmatch(tag_name.strip()) is not None


def _strip_sensitive_xml_blocks(text: str) -> str:
    if "<" not in text:
        return text
    tags = list(_XML_SCAN_TAG_RE.finditer(text))
    if not tags:
        return text

    open_stacks: dict[str, list[int]] = {}
    matching_close: dict[int, int] = {}
    for idx, match in enumerate(tags):
        is_closing = bool(match.group(1))
        tag_lower = match.group(2).lower()
        if is_closing:
            stack = open_stacks.get(tag_lower)
            if stack:
                matching_close[stack.pop()] = idx
        elif not match.group(0).endswith("/>"):
            open_stacks.setdefault(tag_lower, []).append(idx)

    sensitive_cache: dict[str, bool] = {}
    out: list[str] = []
    pos = 0
    num_tags = len(tags)
    idx = 0
    while idx < num_tags:
        match = tags[idx]
        if match.start() < pos:
            idx += 1
            continue
        if match.group(1):
            idx += 1
            continue
        tag_name = match.group(2)
        tag_lower = tag_name.lower()
        is_sensitive = sensitive_cache.get(tag_lower)
        if is_sensitive is None:
            is_sensitive = _is_sensitive_xml_tag(tag_name)
            sensitive_cache[tag_lower] = is_sensitive
        if not is_sensitive:
            idx += 1
            continue

        out.append(text[pos:match.start()])
        out.append(_REDACTED_SENTINEL)
        if match.group(0).endswith("/>"):
            pos = match.end()
            idx += 1
            continue
        close_idx = matching_close.get(idx)
        if close_idx is not None:
            pos = tags[close_idx].end()
            idx = close_idx + 1
            continue
        next_tag_pos = tags[idx + 1].start() if idx + 1 < num_tags else len(text)
        nl_pos = text.find("\n", match.end(), next_tag_pos)
        pos = nl_pos if nl_pos != -1 else next_tag_pos
        idx += 1

    out.append(text[pos:])
    return "".join(out)


def _zstd_decompress_python(payload: bytes) -> bytes:
    assert zstandard is not None
    try:
        params = zstandard.get_frame_parameters(payload)
    except zstandard.ZstdError:
        raise UnsupportedCompression("Zstd 消息帧无效") from None
    if (
        params.content_size not in (ZSTD_CONTENTSIZE_ERROR, ZSTD_CONTENTSIZE_UNKNOWN)
        and params.content_size > MAX_DECOMPRESSED_BYTES
    ):
        raise CompressionLimitExceeded

    # Stream first with bounded output chunks so unknown-size bombs abort
    # near MAX_DECOMPRESSED_BYTES instead of buffering unbounded output in RAM.
    total = 0
    try:
        for chunk in zstandard.ZstdDecompressor().read_to_iter(
            io.BytesIO(payload),
            read_size=16384,
            write_size=65536,
        ):
            total += len(chunk)
            if total > MAX_DECOMPRESSED_BYTES:
                raise CompressionLimitExceeded
    except zstandard.ZstdError:
        raise UnsupportedCompression("Zstd 消息帧无效") from None

    # Verify full frame completion (eof) and reject trailing garbage / extra data.
    dobj = zstandard.ZstdDecompressor().decompressobj()
    try:
        output = dobj.decompress(payload)
    except zstandard.ZstdError:
        raise UnsupportedCompression("Zstd 消息帧无效") from None
    if not dobj.eof or dobj.unconsumed_tail or dobj.unused_data:
        raise UnsupportedCompression("Zstd 消息帧不完整或无效")
    if len(output) > MAX_DECOMPRESSED_BYTES:
        raise CompressionLimitExceeded
    return output


def _zstd_decompress(payload: bytes) -> bytes:
    if not payload.startswith(ZSTD_MAGIC):
        raise UnsupportedCompression("Zstd 消息缺少标准帧头")
    try:
        library = _load_zstd_library()
    except CompressionUnavailable:
        if zstandard is None:
            raise
        return _zstd_decompress_python(payload)
    source = ctypes.create_string_buffer(payload)
    frame_size = int(library.ZSTD_getFrameContentSize(source, len(payload)))
    if frame_size == ZSTD_CONTENTSIZE_ERROR:
        raise UnsupportedCompression("Zstd 消息帧无效")
    if frame_size != ZSTD_CONTENTSIZE_UNKNOWN and frame_size > MAX_DECOMPRESSED_BYTES:
        raise CompressionLimitExceeded
    if frame_size != ZSTD_CONTENTSIZE_UNKNOWN:
        destination_size = frame_size
    else:
        destination_size = MAX_DECOMPRESSED_BYTES + 1
    destination = ctypes.create_string_buffer(max(1, destination_size))
    written = int(
        library.ZSTD_decompress(destination, destination_size, source, len(payload))
    )
    if library.ZSTD_isError(written):
        error_name = library.ZSTD_getErrorName(written).decode("ascii", "replace")
        if "Destination buffer is too small" in error_name:
            raise CompressionLimitExceeded
        raise UnsupportedCompression("Zstd 消息帧无效")
    if written > MAX_DECOMPRESSED_BYTES:
        raise CompressionLimitExceeded
    return destination.raw[:written]


def _decode_text_message(
    message_content: Any,
    compress_content: Any,
    compression_type: Any,
) -> str:
    compression = _stable_int(compression_type)
    if compression == NO_COMPRESSION:
        return _decode_utf8(message_content)
    if compression == ZSTD_COMPRESSION:
        payload = message_content if isinstance(message_content, (bytes, bytearray, memoryview)) else compress_content
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise UnsupportedCompression("压缩消息内容不是二进制 Zstd 帧")
        return _decode_utf8(_zstd_decompress(bytes(payload)))
    raise UnsupportedCompression


def _decode_source(source_raw: Any, source_compression_type: Any) -> str:
    if source_raw is None or source_raw == "" or source_raw == b"":
        return ""
    if isinstance(source_raw, (bytearray, memoryview)):
        if len(source_raw) == 0:
            return ""
        raw_value: Any = bytes(source_raw)
    else:
        raw_value = source_raw
    compression = (
        NO_COMPRESSION
        if source_compression_type is None
        else _stable_int(source_compression_type)
    )
    try:
        return _decode_text_message(raw_value, None, compression)
    except TextDecodeError:
        return ""


def _xml_local_name(element: ElementTree.Element) -> str:
    return element.tag.rsplit("}", 1)[-1] if isinstance(element.tag, str) else ""


def _parse_mentions(source_xml: str, self_username: str) -> dict[str, Any]:
    default: dict[str, Any] = {
        "at_user_ids": [],
        "at_self": False,
        "at_all": False,
    }
    stripped = source_xml.strip() if isinstance(source_xml, str) else ""
    if not stripped:
        return default
    try:
        root = ElementTree.fromstring(stripped)
    except ElementTree.ParseError:
        return default

    tokens: list[str] = []
    for element in root.iter():
        if _xml_local_name(element) == "atuserlist":
            raw_list = "".join(element.itertext()).strip()
            if raw_list:
                tokens.extend(part for part in re.split(r"[,\s]+", raw_list) if part)
    at_user_ids = list(dict.fromkeys(tokens))
    at_all = any(uid.lower() in {"notify@all", "all"} for uid in at_user_ids)
    at_self = bool(self_username and self_username in at_user_ids)
    return {
        "at_user_ids": at_user_ids,
        "at_self": at_self,
        "at_all": at_all,
    }


def _sanitize_text(value: str | None, *, _allow_sentinel: bool = False) -> str:
    if not isinstance(value, str) or not value:
        return ""
    cleaned = value if _allow_sentinel else value.replace(_REDACTED_SENTINEL, "")
    cleaned = _strip_sensitive_xml_blocks(cleaned)
    if "<" in cleaned:
        cleaned = _XML_TAG_RE.sub(" ", cleaned)
    if "http" in cleaned.lower():
        cleaned = _URL_RE.sub(_REDACTED_SENTINEL, cleaned)
    if "=" in cleaned or ":" in cleaned:
        cleaned = _KV_SECRET_RE.sub(_REDACTED_SENTINEL, cleaned)
    if "bearer" in cleaned.lower():
        cleaned = _BEARER_RE.sub(_REDACTED_SENTINEL, cleaned)
    if "sk-" in cleaned:
        cleaned = _SK_SECRET_RE.sub(_REDACTED_SENTINEL, cleaned)
    if "eyJ" in cleaned:
        cleaned = _JWT_RE.sub(_REDACTED_SENTINEL, cleaned)
    cleaned = cleaned.replace(_REDACTED_SENTINEL, "")
    lines = [
        re.sub(r"[ \t]+", " ", line).strip()
        for line in cleaned.splitlines()
    ]
    return "\n".join(line for line in lines if line)


def _extract_appmsg_summary(node: ElementTree.Element) -> str | None:
    appmsg = (
        node
        if _xml_local_name(node) == "appmsg"
        else next(
            (candidate for candidate in node.iter() if _xml_local_name(candidate) == "appmsg"),
            None,
        )
    )
    if appmsg is None:
        return None

    def child_text(name: str) -> str | None:
        child = next(
            (candidate for candidate in appmsg if _xml_local_name(candidate) == name),
            None,
        )
        if child is None:
            return None
        value = _collect_safe_xml_text(child).strip()
        return value or None

    title = child_text("title")
    description = next(
        (
            value
            for name in ("des", "description", "digest")
            if (value := child_text(name)) is not None
        ),
        None,
    )
    parts = [value for value in (title, description) if value is not None]
    if len(parts) == 2 and parts[0] == parts[1]:
        parts.pop()
    return "\n".join(parts) or None


def _collect_safe_xml_text(node: ElementTree.Element) -> str:
    chunks: list[str] = []
    if node.text:
        safe_text = node.text.replace(_REDACTED_SENTINEL, "").strip()
        if safe_text:
            chunks.append(safe_text)
    for child in node:
        if _is_sensitive_xml_tag(_xml_local_name(child)):
            chunks.append(_REDACTED_SENTINEL)
        else:
            nested_text = _collect_safe_xml_text(child)
            if nested_text:
                chunks.append(nested_text)
        if child.tail:
            safe_tail = child.tail.replace(_REDACTED_SENTINEL, "").strip()
            if safe_tail:
                chunks.append(safe_tail)
    return " ".join(chunks)


def _extract_refer_field_text(element: ElementTree.Element | None) -> str:
    if element is None:
        return ""
    if len(element) > 0:
        summary = _extract_appmsg_summary(element)
        raw = summary if summary is not None else _collect_safe_xml_text(element)
        return _sanitize_text(raw, _allow_sentinel=True)

    raw = (element.text or "").strip()
    if not raw:
        return ""
    lowered = raw.lower()
    if raw.startswith("<") and ("<appmsg" in lowered or "<msg" in lowered):
        try:
            nested = ElementTree.fromstring(raw)
        except ElementTree.ParseError:
            return _sanitize_text(raw)
        summary = _extract_appmsg_summary(nested)
        raw = summary if summary is not None else _collect_safe_xml_text(nested)
        return _sanitize_text(raw, _allow_sentinel=True)
    return _sanitize_text(raw)


def _decode_image_message(
    message_content: Any,
    compress_content: Any,
    compression_type: Any,
    *,
    sender: str | None = None,
    is_group: bool = False,
) -> dict[str, Any] | None:
    """Extract safe non-secret image dimensions/size metadata from WeChat type=3 XML."""
    xml = _decode_text_message(message_content, compress_content, compression_type)
    if not xml or not xml.strip():
        return None
    if len(xml.encode("utf-8")) > MAX_DECOMPRESSED_BYTES:
        raise CompressionLimitExceeded
    if is_group and sender and xml.startswith(f"{sender}:\n"):
        xml = xml[len(sender) + 2 :]
    sanitized_xml = _strip_sensitive_xml_blocks(xml)
    try:
        root = ElementTree.fromstring(sanitized_xml)
    except ElementTree.ParseError:
        return None
    img_el = root if root.tag.lower() == "img" else root.find(".//img")
    if img_el is None:
        return None

    out: dict[str, Any] = {}
    for xml_key, out_key in (
        ("hdlength", "length"),
        ("length", "length"),
        ("cdnbigimgwidth", "width"),
        ("cdnmidimgwidth", "width"),
        ("cdnthumbwidth", "thumb_width"),
        ("cdnbigimgheight", "height"),
        ("cdnmidimgheight", "height"),
        ("cdnthumbheight", "thumb_height"),
    ):
        raw_val = str(img_el.attrib.get(xml_key) or "").strip()
        if raw_val.isdigit():
            val = int(raw_val)
            if val > 0 and out_key not in out:
                out[out_key] = val
    md5 = str(img_el.attrib.get("md5") or "").strip()
    if md5 and re.fullmatch(r"[0-9a-fA-F]{16,64}", md5):
        out["md5"] = md5.lower()
    return out or None


def _decode_app_message(
    message_content: Any,
    compress_content: Any,
    compression_type: Any,
    *,
    sender: str | None = None,
    is_group: bool = False,
) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
    xml = _decode_text_message(message_content, compress_content, compression_type)
    if len(xml.encode("utf-8")) > MAX_DECOMPRESSED_BYTES:
        raise CompressionLimitExceeded
    if is_group and sender and xml.startswith(f"{sender}:\n"):
        xml = xml[len(sender) + 2 :]

    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return None, None, {"parse_error": "invalid_appmsg_xml"}

    def text(
        element: ElementTree.Element | None,
        name: str,
    ) -> str | None:
        child = next(
            (candidate for candidate in element if _xml_local_name(candidate) == name),
            None,
        ) if element is not None else None
        if child is None or child.text is None or not child.text.strip():
            return None
        return child.text.strip()

    appmsg = root if _xml_local_name(root) == "appmsg" else next(
        (candidate for candidate in root.iter() if _xml_local_name(candidate) == "appmsg"),
        None,
    )
    if appmsg is None:
        return None, None, {"parse_error": "missing_appmsg"}

    app_type_text = text(appmsg, "type")
    app_type: int | str | None = None
    if app_type_text is not None:
        try:
            app_type = int(app_type_text)
        except ValueError:
            app_type = app_type_text
    title = text(appmsg, "title")
    description = next(
        (
            value
            for name in ("des", "description", "digest")
            if (value := text(appmsg, name)) is not None
        ),
        None,
    )
    text_parts = [value for value in (title, description) if value is not None]
    if len(text_parts) == 2 and text_parts[0] == text_parts[1]:
        text_parts.pop()

    metadata: dict[str, Any] | None = None
    refermsg = next(
        (candidate for candidate in appmsg.iter() if _xml_local_name(candidate) == "refermsg"),
        None,
    )
    if refermsg is None:
        refermsg = next(
            (candidate for candidate in root.iter() if _xml_local_name(candidate) == "refermsg"),
            None,
        )
    if refermsg is not None:
        refer = {
            field: _extract_refer_field_text(
                next(
                    (candidate for candidate in refermsg if _xml_local_name(candidate) == field),
                    None,
                )
            )
            for field in _REFER_FIELDS
        }
        metadata = {"refer": refer}

    app_message = {"type": app_type, "title": title, "description": description}
    wcpayinfo = next(
        (
            candidate
            for candidate in appmsg
            if _xml_local_name(candidate) == "wcpayinfo"
        ),
        None,
    )
    if app_type == 2000 and wcpayinfo is not None:
        transfer = {
            field: value
            for field in (
                "transferid",
                "transactionid",
                "paysubtype",
                "feedesc",
                "pay_memo",
                "receiver_username",
                "payer_username",
                "invalidtime",
                "begintransfertime",
                "effectivedate",
            )
            if (value := text(wcpayinfo, field)) is not None
        }
        app_message["transfer"] = transfer

    return "\n".join(text_parts) or None, app_message, metadata


class MessageStore:
    """Thread-safe, read-only target-scoped WeChat database queries.

    SQLite connections are created from fresh authenticated snapshots for each
    uncached query and are always closed before the method returns. The cache
    is keyed by database and WAL size/mtime, so unchanged inputs reuse data
    that has already passed cryptographic snapshot verification.
    """

    def __init__(
        self,
        db_storage: str | os.PathLike[str],
        self_username: str,
        keys: Mapping[str, KeyRecord],
        *,
        snapshot_reader: Callable[[Path, KeyRecord], sqlite3.Connection] = read_snapshot,
    ) -> None:
        try:
            # Preserve the /proc/PID/root mount-namespace handle.
            self.root = Path(os.path.abspath(db_storage))
        except OSError:
            raise InvalidRoot from None
        expected_self, self.account_directory = account_username(self.root)
        if not isinstance(self_username, str) or self_username != expected_self:
            raise SelfUsernameMismatch
        if not self.root.is_dir():
            raise InvalidRoot
        self.self_username = self_username
        self._keys = dict(keys)
        self._snapshot_reader = snapshot_reader
        self._cache: dict[tuple[Any, ...], Any] = {}
        self._lock = threading.RLock()

    def _relative_path(self, relative: str) -> Path:
        pure = PurePosixPath(relative)
        return self.root.joinpath(*pure.parts)

    def _signature(self, relatives: Sequence[str]) -> tuple[Any, ...]:
        signature: list[Any] = []
        for relative in relatives:
            path = self._relative_path(relative)
            for candidate in (path, Path(f"{path}-wal")):
                try:
                    stat = candidate.stat()
                    with candidate.open("rb") as stream:
                        header = stream.read(32)
                        if candidate.name.endswith("-wal") and stat.st_size >= 4120:
                            stream.seek(max(0, stat.st_size - 4120))
                            header += stream.read(24)
                    signature.append(
                        (
                            relative,
                            candidate.name,
                            stat.st_mtime_ns,
                            stat.st_size,
                            stat.st_ino,
                            stat.st_ctime_ns,
                            header,
                        )
                    )
                except FileNotFoundError:
                    signature.append((relative, candidate.name, None, None))
                except OSError:
                    signature.append((relative, candidate.name, "error", None))
        return tuple(signature)

    @contextmanager
    def _snapshot(self, relative: str) -> Iterator[sqlite3.Connection]:
        path = self._relative_path(relative)
        try:
            keyrecord = self._keys[relative]
        except KeyError:
            raise DatabaseKeyMissing(f"缺少 {relative} 的数据库密钥") from None
        if not path.is_file():
            raise DatabaseSnapshotError(f"数据库文件不存在：{relative}")
        try:
            for attempt in range(4):
                try:
                    connection = self._snapshot_reader(path, keyrecord)
                    break
                except CipherSnapshotError as error:
                    if not error.retryable or attempt == 3:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        except CipherSnapshotError as exc:
            if exc.code == "PAGE_HMAC_INVALID":
                raise DatabaseKeyExpired from None
            raise DatabaseSnapshotError(f"快照失败：{relative}") from None
        except FileNotFoundError:
            raise DatabaseSnapshotError(f"数据库文件不存在：{relative}") from None
        except OSError:
            raise DatabaseSnapshotError(f"无法读取数据库：{relative}") from None
        try:
            yield connection
        finally:
            connection.close()

    def _cached(
        self,
        cache_key: tuple[Any, ...],
        relatives: Sequence[str],
        builder: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        with self._lock:
            signature = self._signature(relatives)
            cached = self._cache.get(cache_key)
            if cached is not None and cached[0] == signature:
                return copy.deepcopy(cached[1])
            result = builder()
            self._cache[cache_key] = (signature, copy.deepcopy(result))
            return result

    @staticmethod
    def _contact(row: Mapping[str, Any]) -> dict[str, Any]:
        username = str(row["username"])
        return {
            "username": username,
            "nick_name": str(row["nick_name"] or ""),
            "remark": str(row["remark"] or ""),
            "alias": str(row["alias"] or ""),
            "display_name": _display_name(row),
        }

    def _resolve(
        self,
        connection: sqlite3.Connection,
        target: str,
    ) -> dict[str, str]:
        try:
            rows = connection.execute(
                "SELECT username, nick_name, remark, alias FROM contact"
            ).fetchall()
        except sqlite3.Error:
            raise DatabaseQueryError("无法查询联系人") from None
        contacts: list[dict[str, Any]] = []
        for row in rows:
            item = dict(zip(("username", "nick_name", "remark", "alias"), row))
            username = item.get("username")
            if username == target:
                contacts = [item]
                break
            if target in (item.get("nick_name"), item.get("remark")):
                contacts.append(item)
        usernames = {str(item["username"]) for item in contacts if item.get("username")}
        if not usernames:
            raise TargetNotFound
        if len(usernames) != 1:
            raise TargetAmbiguous
        item = contacts[0]
        return {
            "username": str(item["username"]),
            "display_name": _display_name(item),
        }

    def resolve(self, target: str) -> dict[str, Any]:
        if not isinstance(target, str) or not target or target != target.strip():
            raise TargetNotFound
        with self._snapshot(CONTACT_DB) as connection:
            return self._resolve(connection, target)

    def messages(self, target: str, limit: int = MAX_MESSAGE_LIMIT) -> dict[str, Any]:
        _validate_target_and_limit(target, limit)

        def build() -> dict[str, Any]:
            with self._snapshot(CONTACT_DB) as contact_connection:
                resolved = self._resolve(contact_connection, target)
            username = resolved["username"]
            table = "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()
            if _MESSAGE_TABLE.fullmatch(table) is None:
                raise DatabaseQueryError
            with self._snapshot(MESSAGE_DB) as connection:
                names: dict[int, str] = {}
                target_is_session = False
                try:
                    name_rows = connection.execute(
                        "SELECT rowid, user_name, is_session FROM Name2Id ORDER BY rowid"
                    ).fetchall()
                except sqlite3.Error:
                    raise DatabaseQueryError("无法查询发送者映射") from None
                for rowid, user_name, is_session in name_rows:
                    if isinstance(user_name, str):
                        names[int(rowid)] = user_name
                        if user_name == username:
                            target_is_session = is_session == 1
                if self.self_username not in names.values():
                    raise SelfUsernameMismatch
                try:
                    table_cols = {
                        row[1]
                        for row in connection.execute(
                            f'PRAGMA table_info("{table}")'
                        ).fetchall()
                    }
                    source_col = (
                        "source" if "source" in table_cols else "NULL AS source"
                    )
                    ct_source_col = (
                        "WCDB_CT_source"
                        if "WCDB_CT_source" in table_cols
                        else "NULL AS WCDB_CT_source"
                    )
                    rows = connection.execute(
                        f'''SELECT rowid, local_id, server_id, local_type, sort_seq,
                                   real_sender_id, create_time, status, message_content,
                                   compress_content, WCDB_CT_message_content,
                                   {source_col}, {ct_source_col}
                            FROM "{table}"
                            ORDER BY sort_seq DESC, local_id DESC, rowid DESC
                            LIMIT ?''',
                        (limit,),
                    ).fetchall()
                except sqlite3.Error:
                    raise DatabaseQueryError("无法查询消息") from None

            is_group = username.endswith("@chatroom") or target_is_session
            messages: list[dict[str, Any]] = []
            for row in reversed(rows):
                (
                    rowid,
                    local_id,
                    server_id,
                    local_type,
                    sort_seq,
                    real_sender_id,
                    create_time,
                    status,
                    message_content,
                    compress_content,
                    compression_type,
                    source_raw,
                    source_compression_type,
                ) = row
                local_type_value = int(local_type) if _stable_int(local_type) is not None else 0
                base_type = local_type_value & 0xFFFFFFFF
                sender = names.get(real_sender_id)
                if sender is None:
                    direction = "unknown"
                elif sender == self.self_username:
                    direction = "outgoing"
                else:
                    direction = "incoming"
                text: str | None = None
                app_message: dict[str, Any] | None = None
                metadata: dict[str, Any] | None = None
                img_meta: dict[str, Any] | None = None
                if base_type == TEXT_MESSAGE_TYPE:
                    text = _decode_text_message(
                        message_content,
                        compress_content,
                        compression_type,
                    )
                    if is_group and sender and text.startswith(f"{sender}:\n"):
                        text = text[len(sender) + 2 :]
                elif base_type == IMAGE_MESSAGE_TYPE:
                    img_meta = _decode_image_message(
                        message_content,
                        compress_content,
                        compression_type,
                        sender=sender,
                        is_group=is_group,
                    )
                elif base_type == APP_MESSAGE_TYPE:
                    text, app_message, metadata = _decode_app_message(
                        message_content,
                        compress_content,
                        compression_type,
                        sender=sender,
                        is_group=is_group,
                    )
                source_text = _decode_source(source_raw, source_compression_type)
                mentions = _parse_mentions(source_text, self.self_username)
                server_number = _stable_int(server_id)
                message_id = (
                    str(server_number)
                    if server_number is not None and server_number > 0
                    else f"{MESSAGE_DB}:{table}:{local_id}"
                )
                message = {
                    "id": message_id,
                    "local_id": local_id,
                    "server_id": server_number,
                    "sort_seq": sort_seq,
                    "created_at": create_time,
                    "type": base_type,
                    "sender": sender,
                    "direction": direction,
                    "text": text,
                    "status": status,
                    "mentions": mentions,
                }
                if app_message is not None:
                    message["app_message"] = app_message
                if metadata is not None:
                    message["metadata"] = metadata
                if img_meta is not None:
                    message["image"] = img_meta
                messages.append(message)
            return {
                "target": target,
                "username": username,
                "self_username": self.self_username,
                "resolve": resolved,
                "is_group": bool(is_group),
                "messages": messages,
            }

        return self._cached(
            ("messages", target, limit),
            (CONTACT_DB, MESSAGE_DB),
            build,
        )

    def snapshot(self, target: str, limit: int = MAX_MESSAGE_LIMIT) -> dict[str, Any]:
        return self.messages(target, limit)

    def payment_messages(
        self,
        cursors: Mapping[str, list[int]] | None = None,
        limit: int = MAX_MESSAGE_LIMIT,
    ) -> dict[str, Any]:
        try:
            from .payment_source import payment_messages
        except ImportError:
            from payment_source import payment_messages

        return payment_messages(self, cursors=cursors, limit=limit)

    def contacts(self, target: str, limit: int = MAX_MESSAGE_LIMIT) -> dict[str, Any]:
        _validate_target_and_limit(target, limit)

        def build() -> dict[str, Any]:
            with self._snapshot(CONTACT_DB) as connection:
                if target == "*":
                    rows = connection.execute(
                        "SELECT username,nick_name,remark,alias FROM contact ORDER BY id LIMIT ?", (limit,)
                    ).fetchall()
                    return {"contacts": [self._contact(dict(zip(
                        ("username", "nick_name", "remark", "alias"), row))) for row in rows]}
                resolved = self._resolve(connection, target)
                row = connection.execute(
                    "SELECT username, nick_name, remark, alias FROM contact "
                    "WHERE username = ? LIMIT 1",
                    (resolved["username"],),
                ).fetchone()
            if row is None:
                raise TargetNotFound
            item = dict(zip(("username", "nick_name", "remark", "alias"), row))
            return {
                "target": target,
                "resolve": resolved,
                "contacts": [self._contact(item)],
            }

        return self._cached(("contacts", target, limit), (CONTACT_DB,), build)

    def sessions(self, target: str, limit: int = MAX_MESSAGE_LIMIT) -> dict[str, Any]:
        _validate_target_and_limit(target, limit)

        def build() -> dict[str, Any]:
            display_names: dict[str, str] = {}
            with self._snapshot(CONTACT_DB) as contact_connection:
                if target != "*":
                    resolved = self._resolve(contact_connection, target)
                else:
                    resolved = None
                    try:
                        contact_rows = contact_connection.execute(
                            "SELECT username, nick_name, remark FROM contact"
                        ).fetchall()
                    except sqlite3.Error:
                        raise DatabaseQueryError("无法查询联系人") from None
                    for contact_username, nick_name, remark in contact_rows:
                        if isinstance(contact_username, str) and contact_username:
                            display_names[contact_username] = _display_name(
                                {
                                    "username": contact_username,
                                    "nick_name": nick_name,
                                    "remark": remark,
                                }
                            )
            with self._snapshot(SESSION_DB) as connection:
                try:
                    rows = connection.execute(
                        """SELECT username, summary, unread_count, last_timestamp,
                                  last_msg_locald_id, last_msg_sender
                           FROM SessionTable WHERE (? IS NULL OR username = ?)
                           ORDER BY last_timestamp DESC LIMIT ?""",
                        (resolved["username"] if resolved else None,
                         resolved["username"] if resolved else None, limit),
                    ).fetchall()
                except sqlite3.Error:
                    raise DatabaseQueryError("无法查询会话") from None
            fields = (
                "username",
                "summary",
                "unread_count",
                "last_timestamp",
                "last_msg_locald_id",
                "last_msg_sender",
            )
            sessions = [
                {
                    **dict(zip(fields, row)),
                    "display_name": (
                        resolved["display_name"]
                        if resolved
                        else display_names.get(row[0], row[0])
                    ),
                    "is_group": isinstance(row[0], str) and row[0].endswith("@chatroom"),
                }
                for row in rows
            ]
            return {"target": target, **({"resolve": resolved} if resolved else {}), "sessions": sessions}

        return self._cached(
            ("sessions", target, limit),
            (CONTACT_DB, SESSION_DB),
            build,
        )

    def moments(self, target: str, limit: int = MAX_MESSAGE_LIMIT) -> dict[str, Any]:
        _validate_target_and_limit(target, limit)

        def build() -> dict[str, Any]:
            with self._snapshot(CONTACT_DB) as contact_connection:
                resolved = self._resolve(contact_connection, target) if target != "*" else None
            with self._snapshot(SNS_DB) as connection:
                try:
                    rows = connection.execute(
                        """SELECT tid, user_name, content
                           FROM SnsTimeLine WHERE (? IS NULL OR user_name = ?)
                           ORDER BY tid DESC LIMIT ?""",
                        (resolved["username"] if resolved else None,
                         resolved["username"] if resolved else None, limit),
                    ).fetchall()
                except sqlite3.Error:
                    raise DatabaseQueryError("无法查询朋友圈") from None
            moments = []
            for storage_tid, user_name, content in reversed(rows):
                moments.append(
                    {
                        "tid": _sns_unsigned_tid(storage_tid),
                        "storage_tid": str(storage_tid),
                        "user_name": user_name,
                        "content": content,
                        **_timeline_metadata(content),
                    }
                )
            return {"target": target, **({"resolve": resolved} if resolved else {}), "moments": moments}

        return self._cached(
            ("moments", target, limit),
            (CONTACT_DB, SNS_DB),
            build,
        )

    def sns_errors(
        self,
        target: str = "*",
        limit: int = MAX_MESSAGE_LIMIT,
    ) -> dict[str, Any]:
        _validate_target_and_limit(target, limit)

        def build() -> dict[str, Any]:
            with self._snapshot(SNS_DB) as connection:
                try:
                    rows = connection.execute(
                        """SELECT local_id, error_type, creat_time, tid
                           FROM SnsErrorMessage
                           ORDER BY creat_time DESC, local_id DESC
                           LIMIT ?""",
                        (limit,),
                    ).fetchall()
                except sqlite3.Error:
                    raise DatabaseQueryError("无法查询朋友圈错误") from None
            errors = [
                {
                    "local_id": local_id,
                    "error_type": error_type,
                    "created_at": creat_time,
                    "tid": _sns_unsigned_tid(tid),
                    "detail": "SNS 错误详情为 protobuf 二进制，已安全省略",
                }
                for local_id, error_type, creat_time, tid in reversed(rows)
            ]
            return {"errors": errors}

        return self._cached(("sns_errors", target, limit), (SNS_DB,), build)


def _validate_target_and_limit(target: Any, limit: Any) -> None:
    if not isinstance(target, str) or not target or target != target.strip():
        raise TargetNotFound
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_MESSAGE_LIMIT
    ):
        raise DatabaseQueryError(f"limit 必须为 1 到 {MAX_MESSAGE_LIMIT}")
