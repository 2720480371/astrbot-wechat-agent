"""Read consistent, read-only snapshots of Linux WeChat SQLCipher databases.

The supported on-disk format is the Linux WeChat 4.1.13.29 layout: 4096-byte
pages, 80 reserved bytes, AES-256-CBC, and HMAC-SHA512.  A page consists of:

* page 1: 16-byte salt, 4000-byte ciphertext, 16-byte IV, 64-byte HMAC;
* later pages: 4016-byte ciphertext, 16-byte IV, 64-byte HMAC.

The page HMAC covers ``ciphertext || IV || uint32le(database_page_number)``.
The database is authenticated and decrypted into memory; source files are
only opened for reading.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import struct
from typing import Any, Iterator, Mapping

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

try:
    import fcntl
except ImportError:  # pragma: no cover - exercised on Windows
    fcntl = None  # type: ignore[assignment]


PAGE_SIZE = 4096
RESERVE_SIZE = 80
IV_OFFSET = PAGE_SIZE - RESERVE_SIZE
HMAC_OFFSET = PAGE_SIZE - 64
SQLITE_HEADER = b"SQLite format 3\x00"
WAL_HEADER_SIZE = 32
WAL_FRAME_HEADER_SIZE = 24
WAL_VERSION = 3_007_000
WAL_MAGIC_LE_CHECKSUM = 0x377F0682
WAL_MAGIC_BE_CHECKSUM = 0x377F0683
SQLITE_SHM_BASE = 120
SQLITE_SHM_LOCK_COUNT = 3


class CipherSnapshotError(RuntimeError):
    """Base class for snapshot failures safe to expose to orchestration."""

    retryable = False

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


class SnapshotLockError(CipherSnapshotError):
    """The shared WAL lock was busy or unavailable; retry the snapshot."""

    retryable = True


class SnapshotConsistencyError(CipherSnapshotError):
    """The database sidecars do not describe a safe, stable snapshot."""

    retryable = True


class SnapshotIntegrityError(CipherSnapshotError):
    """Authenticated database or committed WAL content failed validation."""


class KeyDataError(ValueError):
    """The key JSON is malformed or internally inconsistent."""


@dataclass(frozen=True, repr=False)
class KeyRecord:
    """Validated key material for one SQLCipher database.

    The custom ``repr`` prevents accidental key disclosure in logs.
    """

    relative: str
    key: bytes
    hmac_key: bytes
    salt: bytes

    def __repr__(self) -> str:
        return f"KeyRecord(relative={self.relative!r}, key=<redacted>)"


def _decode_hex(value: Any, field: str, size: int) -> bytes:
    if not isinstance(value, str):
        raise KeyDataError(f"{field} must be a hexadecimal string")
    try:
        decoded = bytes.fromhex(value)
    except ValueError:
        raise KeyDataError(f"{field} is not valid hexadecimal") from None
    if len(decoded) != size:
        raise KeyDataError(f"{field} must decode to exactly {size} bytes")
    return decoded


def _validate_relative(relative: Any) -> str:
    if not isinstance(relative, str) or not relative:
        raise KeyDataError("database relative path must be a non-empty string")
    normalized = relative.replace("\\", "/")
    path = PurePosixPath(normalized)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise KeyDataError("database relative path must stay below the data root")
    return normalized


def _derive_hmac_key(aes_key: bytes, salt: bytes) -> bytes:
    derived = PBKDF2HMAC(
        algorithm=hashes.SHA512(),
        length=32,
        salt=bytes(byte ^ 0x3A for byte in salt),
        iterations=2,
    ).derive(aes_key)
    return derived


def _parse_key_record(
    raw: Mapping[str, Any],
    *,
    relative_required: bool = True,
) -> KeyRecord:
    relative_value = raw.get("relative")
    if relative_value is None and not relative_required:
        relative = "<direct>"
    else:
        relative = _validate_relative(relative_value)
    key = _decode_hex(raw.get("key"), "key", 32)
    hmac_key = _decode_hex(raw.get("hmac_key"), "hmac_key", 32)
    salt = _decode_hex(raw.get("salt"), "salt", 16)
    derived_hmac_key = _derive_hmac_key(key, salt)
    if not hmac.compare_digest(hmac_key, derived_hmac_key):
        raise KeyDataError("hmac_key does not match the key and salt")
    return KeyRecord(relative=relative, key=key, hmac_key=hmac_key, salt=salt)


def load_keys(secret: str | bytes | os.PathLike[str] | Mapping[str, Any]) -> dict[str, KeyRecord]:
    """Load and validate a version-1 SQLCipher key document.

    ``secret`` may be a JSON object, JSON bytes/text, or a path to a UTF-8 JSON
    file.  The accepted document shape is::

        {
          "version": 1,
          "databases": [
            {
              "relative": "message/message_0.db",
              "key": "<64 hex characters>",
              "hmac_key": "<64 hex characters>",
              "salt": "<32 hex characters>"
            }
          ]
        }

    Returns:
        A mapping from each normalized ``relative`` path to a validated
        :class:`KeyRecord`.  Returned records redact key bytes from ``repr``.

    Raises:
        KeyDataError: The document, path, lengths, or derived HMAC key is
            invalid.  Error messages never include key material.
    """

    if isinstance(secret, Mapping):
        document: Any = dict(secret)
    else:
        if isinstance(secret, os.PathLike):
            try:
                text = Path(secret).read_text(encoding="utf-8")
            except OSError as exc:
                raise KeyDataError(f"cannot read key JSON: {exc.strerror}") from None
        elif isinstance(secret, bytes):
            try:
                text = secret.decode("utf-8")
            except UnicodeDecodeError:
                raise KeyDataError("key JSON bytes must be UTF-8") from None
        elif isinstance(secret, str):
            text = secret
            if not text.lstrip().startswith("{"):
                try:
                    text = Path(text).read_text(encoding="utf-8")
                except OSError as exc:
                    raise KeyDataError(f"cannot read key JSON: {exc.strerror}") from None
        else:
            raise KeyDataError("secret must be a JSON value or file path")

        try:
            document = json.loads(text)
        except json.JSONDecodeError:
            raise KeyDataError("key document is not valid JSON") from None

    if not isinstance(document, Mapping):
        raise KeyDataError("key document must be a JSON object")
    if document.get("version") != 1:
        raise KeyDataError("key document version must be 1")
    databases = document.get("databases")
    if not isinstance(databases, list):
        raise KeyDataError("key document databases must be a list")

    records: dict[str, KeyRecord] = {}
    for item in databases:
        if not isinstance(item, Mapping):
            raise KeyDataError("each database key entry must be an object")
        record = _parse_key_record(item)
        if record.relative in records:
            raise KeyDataError(f"duplicate database entry: {record.relative}")
        records[record.relative] = record
    return records


def _coerce_key_record(record: KeyRecord | Mapping[str, Any]) -> KeyRecord:
    if isinstance(record, KeyRecord):
        return record
    if isinstance(record, Mapping):
        return _parse_key_record(record, relative_required=False)
    raise KeyDataError("keyrecord must be a KeyRecord or key entry mapping")


def _split_database(data: bytes) -> list[bytes]:
    if not data or len(data) % PAGE_SIZE:
        raise SnapshotIntegrityError(
            "database size is not a non-empty multiple of 4096 bytes",
            code="DATABASE_SIZE_INVALID",
        )
    return [
        data[offset : offset + PAGE_SIZE]
        for offset in range(0, len(data), PAGE_SIZE)
    ]


def _page_parts(page: bytes, page_number: int) -> tuple[bytes, bytes, bytes]:
    if page_number == 1:
        return page[16:IV_OFFSET], page[IV_OFFSET:HMAC_OFFSET], page[HMAC_OFFSET:]
    return page[:IV_OFFSET], page[IV_OFFSET:HMAC_OFFSET], page[HMAC_OFFSET:]


def _verify_page_hmac(page: bytes, page_number: int, key: KeyRecord) -> None:
    if len(page) != PAGE_SIZE:
        raise SnapshotIntegrityError(
            f"page {page_number} is incomplete",
            code="PAGE_SIZE_INVALID",
        )
    if page_number == 1 and not hmac.compare_digest(page[:16], key.salt):
        raise SnapshotIntegrityError(
            "page 1 salt does not match the key record",
            code="PAGE_SALT_INVALID",
        )
    ciphertext, iv, stored_mac = _page_parts(page, page_number)
    message = ciphertext + iv + struct.pack("<I", page_number)
    expected_mac = hmac.new(key.hmac_key, message, hashlib.sha512).digest()
    if not hmac.compare_digest(stored_mac, expected_mac):
        raise SnapshotIntegrityError(
            f"page {page_number} failed HMAC authentication",
            code="PAGE_HMAC_INVALID",
        )


def _decrypt_page(page: bytes, page_number: int, key: KeyRecord) -> bytes:
    _verify_page_hmac(page, page_number, key)
    ciphertext, iv, _ = _page_parts(page, page_number)
    decryptor = Cipher(algorithms.AES(key.key), modes.CBC(iv)).decryptor()
    plaintext = decryptor.update(ciphertext) + decryptor.finalize()
    if page_number == 1:
        plaintext_page = SQLITE_HEADER + plaintext + bytes(RESERVE_SIZE)
    else:
        plaintext_page = plaintext + bytes(RESERVE_SIZE)
    if len(plaintext_page) != PAGE_SIZE:
        raise SnapshotIntegrityError(
            f"page {page_number} decrypted to an invalid size",
            code="PAGE_SIZE_INVALID",
        )
    return plaintext_page


def _decrypt_pages(pages: list[bytes], key: KeyRecord) -> list[bytes]:
    if not pages or len(pages[0]) != PAGE_SIZE:
        raise SnapshotIntegrityError(
            "database has no complete first page",
            code="DATABASE_HEADER_INVALID",
        )
    plaintext_pages = [
        _decrypt_page(page, page_number, key)
        for page_number, page in enumerate(pages, start=1)
    ]
    if not plaintext_pages[0].startswith(SQLITE_HEADER):
        raise SnapshotIntegrityError(
            "database header could not be reconstructed",
            code="DATABASE_HEADER_INVALID",
        )
    return plaintext_pages


def _wal_checksum(
    data: bytes,
    checksum: tuple[int, int] = (0, 0),
    *,
    byteorder: str,
) -> tuple[int, int]:
    if len(data) % 8:
        raise ValueError("WAL checksum input must contain 8-byte blocks")
    s0, s1 = checksum
    for offset in range(0, len(data), 8):
        x0, x1 = struct.unpack_from(f"{byteorder}II", data, offset)
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def _replay_wal_pages(
    base_pages: list[bytes],
    wal_data: bytes,
    key: KeyRecord,
) -> list[bytes]:
    """Replay valid committed WAL frames over encrypted database pages.

    This helper performs no file I/O.  It is the cross-platform core used for
    recovery tests and by :func:`read_snapshot` while the SHM lock is held.
    Invalid, incomplete, uncommitted, and stale-salt tails are ignored.  A
    committed frame with an invalid page HMAC raises
    :class:`SnapshotIntegrityError`.
    """

    if len(wal_data) < WAL_HEADER_SIZE:
        return list(base_pages)

    magic, version, page_size, _sequence, salt1, salt2 = struct.unpack(
        ">6I", wal_data[:24]
    )
    if magic not in (WAL_MAGIC_LE_CHECKSUM, WAL_MAGIC_BE_CHECKSUM):
        return list(base_pages)

    byteorder = "<" if magic == WAL_MAGIC_LE_CHECKSUM else ">"
    header_checksum = _wal_checksum(wal_data[:24], byteorder=byteorder)
    stored_header_checksum = struct.unpack(">II", wal_data[24:32])
    if header_checksum != stored_header_checksum:
        return list(base_pages)
    if version != WAL_VERSION:
        raise SnapshotIntegrityError(
            "WAL format version is unsupported",
            code="WAL_VERSION_INVALID",
        )
    if page_size != PAGE_SIZE:
        raise SnapshotIntegrityError(
            "WAL page size does not match the SQLCipher page size",
            code="WAL_PAGE_SIZE_INVALID",
        )

    checksum = header_checksum
    frames: list[tuple[int, int, bytes]] = []
    last_committed_frame = 0
    offset = WAL_HEADER_SIZE
    frame_size = WAL_FRAME_HEADER_SIZE + PAGE_SIZE

    while offset + frame_size <= len(wal_data):
        frame_header = wal_data[offset : offset + WAL_FRAME_HEADER_SIZE]
        page_number, database_pages, frame_salt1, frame_salt2 = struct.unpack(
            ">4I", frame_header[:16]
        )
        if (frame_salt1, frame_salt2) != (salt1, salt2) or page_number == 0:
            break
        page = wal_data[
            offset + WAL_FRAME_HEADER_SIZE : offset + frame_size
        ]
        checksum = _wal_checksum(
            frame_header[:8] + page,
            checksum,
            byteorder=byteorder,
        )
        if checksum != struct.unpack(">II", frame_header[16:24]):
            break
        if database_pages:
            if database_pages < 1:
                break
            last_committed_frame = len(frames) + 1
        frames.append((page_number, database_pages, page))
        offset += frame_size

    replayed = list(base_pages)
    for page_number, database_pages, page in frames[:last_committed_frame]:
        _verify_page_hmac(page, page_number, key)
        if page_number > len(replayed):
            replayed.extend([b""] * (page_number - len(replayed)))
        replayed[page_number - 1] = page
        if database_pages:
            del replayed[database_pages:]
    return replayed


def _journal_mode(first_page: bytes) -> str:
    if len(first_page) < 20:
        raise SnapshotIntegrityError(
            "SQLite header is incomplete",
            code="DATABASE_HEADER_INVALID",
        )
    write_version = first_page[18]
    read_version = first_page[19]
    if write_version == read_version == 1:
        return "rollback"
    if write_version == read_version == 2:
        return "wal"
    raise SnapshotIntegrityError(
        "SQLite journal mode header is invalid",
        code="DATABASE_HEADER_INVALID",
    )


def _reject_active_journal(journal_path: Path) -> None:
    try:
        if journal_path.stat().st_size > 0:
            raise SnapshotConsistencyError(
                "active rollback journal present; retry the snapshot",
                code="ROLLBACK_JOURNAL_ACTIVE",
            )
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SnapshotConsistencyError(
            f"cannot inspect rollback journal: {exc.strerror}",
            code="ROLLBACK_JOURNAL_UNREADABLE",
        ) from None


@contextmanager
def _lock_database_shared(path: Path) -> Iterator[None]:
    if fcntl is None:
        yield  # Offline fixture reads on Windows; the relay only runs on Linux.
        return
    fd = os.open(path, os.O_RDONLY)
    pending = 0x40000000
    try:
        try:
            fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, 1, pending, os.SEEK_SET)
            fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, 510, pending+2, os.SEEK_SET)
            fcntl.lockf(fd, fcntl.LOCK_UN, 1, pending, os.SEEK_SET)
        except OSError:
            raise SnapshotLockError("database writer is busy", code="DATABASE_LOCK_UNAVAILABLE") from None
        yield
    finally:
        os.close(fd)


@contextmanager
def _lock_wal_shm(shm_path: Path) -> Iterator[None]:
    if fcntl is None:
        raise SnapshotLockError(
            "WAL shared locking requires POSIX fcntl; retry on Linux",
            code="WAL_LOCK_UNSUPPORTED",
        )
    flags = os.O_RDONLY
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        fd = os.open(shm_path, flags)
    except OSError as exc:
        raise SnapshotLockError(
            f"cannot open WAL SHM for locking: {exc.strerror}",
            code="WAL_LOCK_OPEN_FAILED",
        ) from None
    try:
        try:
            fcntl.lockf(
                fd,
                fcntl.LOCK_SH | fcntl.LOCK_NB,
                SQLITE_SHM_LOCK_COUNT,
                SQLITE_SHM_BASE,
                os.SEEK_SET,
            )
        except OSError as exc:
            raise SnapshotLockError(
                f"WAL snapshot lock is busy or unavailable: {exc.strerror}",
                code="WAL_LOCK_UNAVAILABLE",
            ) from None
        yield
    finally:
        try:
            fcntl.lockf(
                fd,
                fcntl.LOCK_UN,
                SQLITE_SHM_LOCK_COUNT,
                SQLITE_SHM_BASE,
                os.SEEK_SET,
            )
        finally:
            os.close(fd)


def _deserialize_snapshot(pages: list[bytes]) -> sqlite3.Connection:
    serialized_pages = list(pages)
    memory_header = bytearray(serialized_pages[0])
    memory_header[18:20] = b"\x01\x01"
    serialized_pages[0] = bytes(memory_header)
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(f"PRAGMA reserve_size={RESERVE_SIZE}")
        connection.deserialize(b"".join(serialized_pages))
        connection.execute(f"PRAGMA reserve_size={RESERVE_SIZE}")
        connection.execute("PRAGMA query_only=ON")
        return connection
    except Exception:
        connection.close()
        raise


def read_snapshot(
    db_path: str | os.PathLike[str],
    keyrecord: KeyRecord | Mapping[str, Any],
) -> sqlite3.Connection:
    """Return an authenticated in-memory snapshot as a read-only connection.

    The source database, WAL, and SHM files are read without modification.  If
    a WAL exists, its SHM byte range 120..122 must be lockable with a
    nonblocking shared ``fcntl.lockf`` lock; that lock excludes writers,
    checkpoints, and WAL recovery until the files have been read into memory.
    A busy lock raises :class:`SnapshotLockError` with ``retryable == True``.

    For a rollback-journal database, a non-empty sibling ``-journal`` file
    raises :class:`SnapshotConsistencyError`.  A WAL without its required SHM
    file is also rejected.  The returned connection has ``query_only=ON`` and
    retains the SQLite reserved size of 80 bytes per page.

    Args:
        db_path: Path to the encrypted database file.
        keyrecord: A validated :class:`KeyRecord`, or a mapping containing the
            hexadecimal ``key``, ``hmac_key``, and ``salt`` fields.  A
            ``relative`` field is optional when calling this function.

    Raises:
        SnapshotLockError: The live WAL lock cannot be acquired.
        SnapshotConsistencyError: Sidecar files are unsafe or unstable.
        SnapshotIntegrityError: Authenticated committed content is invalid.
    """

    key = _coerce_key_record(keyrecord)
    database_path = Path(db_path)
    wal_path = Path(f"{database_path}-wal")
    shm_path = Path(f"{database_path}-shm")
    journal_path = Path(f"{database_path}-journal")

    wal_existed = wal_path.is_file()
    if wal_existed and not shm_path.is_file():
        raise SnapshotConsistencyError(
            "WAL exists without its required SHM sidecar; retry the snapshot",
            code="WAL_SHM_MISSING",
        )

    lock_context = _lock_wal_shm(shm_path) if wal_existed else nullcontext()
    with _lock_database_shared(database_path), lock_context:
        wal_now_exists = wal_path.is_file()
        if wal_existed and not wal_now_exists:
            raise SnapshotConsistencyError(
                "WAL changed while preparing the snapshot; retry",
                code="WAL_SIDECARS_CHANGED",
            )
        if not wal_existed and (wal_path.exists() or shm_path.exists()):
            raise SnapshotConsistencyError(
                "WAL mode changed while preparing the snapshot; retry",
                code="WAL_SIDECARS_CHANGED",
            )
        if wal_now_exists and not shm_path.is_file():
            raise SnapshotConsistencyError(
                "WAL is missing its required SHM sidecar; retry",
                code="WAL_SHM_MISSING",
            )

        try:
            if not wal_now_exists:
                _reject_active_journal(journal_path)
            database_bytes = database_path.read_bytes()
            wal_data = wal_path.read_bytes() if wal_now_exists else b""
        except OSError as exc:
            raise SnapshotConsistencyError(
                f"cannot read snapshot inputs: {exc.strerror}",
                code="SNAPSHOT_READ_FAILED",
            ) from None

    # The stable bytes are owned now; release WeChat's writer lock before
    # authentication, decryption and SQLite parsing.
    base_pages = _split_database(database_bytes)
    base_plain_pages = _decrypt_pages(base_pages, key)
    if _journal_mode(base_plain_pages[0]) == "rollback":
        _reject_active_journal(journal_path)

    replayed_pages = _replay_wal_pages(base_pages, wal_data, key)
    plaintext_pages = _decrypt_pages(replayed_pages, key)
    return _deserialize_snapshot(plaintext_pages)
