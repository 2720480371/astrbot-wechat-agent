from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from native_data import cipher_snapshot as snapshot


PAGE_SIZE = 4096
RESERVE_SIZE = 80
IV_OFFSET = 4016
HMAC_OFFSET = 4032
WAL_FRAME_SIZE = 24 + PAGE_SIZE


def make_key_entry() -> dict[str, str]:
    aes_key = hashlib.sha256(b"cipher snapshot test AES key").digest()
    salt = hashlib.sha256(b"cipher snapshot test salt").digest()[:16]
    hmac_key = PBKDF2HMAC(
        algorithm=hashes.SHA512(),
        length=32,
        salt=bytes(byte ^ 0x3A for byte in salt),
        iterations=2,
    ).derive(aes_key)
    return {
        "relative": "message/message_0.db",
        "key": aes_key.hex(),
        "hmac_key": hmac_key.hex(),
        "salt": salt.hex(),
    }


def encrypt_page(
    plaintext: bytes,
    page_number: int,
    *,
    entry: dict[str, str],
    nonce_label: str,
    iv_override: bytes | None = None,
    corrupt_mac: bool = False,
) -> bytes:
    assert len(plaintext) == PAGE_SIZE
    plaintext = plaintext[:IV_OFFSET] + bytes(RESERVE_SIZE)
    aes_key = bytes.fromhex(entry["key"])
    hmac_key = bytes.fromhex(entry["hmac_key"])
    salt = bytes.fromhex(entry["salt"])
    iv = (
        iv_override
        if iv_override is not None
        else hashlib.sha256(
            f"{nonce_label}:{page_number}".encode("ascii")
        ).digest()[:16]
    )
    if page_number == 1:
        prefix = salt
        cleartext = plaintext[16:IV_OFFSET]
    else:
        prefix = b""
        cleartext = plaintext[:IV_OFFSET]
    encryptor = Cipher(algorithms.AES(aes_key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(cleartext) + encryptor.finalize()
    mac = hmac.new(
        hmac_key,
        ciphertext + iv + struct.pack("<I", page_number),
        hashlib.sha512,
    ).digest()
    if corrupt_mac:
        mac = mac[:-1] + bytes([mac[-1] ^ 0x01])
    page = prefix + ciphertext + iv + mac
    assert len(page) == PAGE_SIZE
    return page


def build_plain_database(root: Path, name: str, rows: list[str]) -> bytes:
    path = root / f"{name}.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA page_size=4096")
        connection.execute("PRAGMA reserve_size=80")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute(
            "CREATE TABLE messages(id INTEGER PRIMARY KEY, body TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO messages(body) VALUES (?)",
            [(row,) for row in rows],
        )
        connection.commit()
    finally:
        connection.close()
    data = path.read_bytes()
    assert len(data) % PAGE_SIZE == 0
    return data


def build_empty_database(root: Path, name: str, *, wal_header: bool) -> bytes:
    path = root / f"{name}.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA page_size=4096")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("VACUUM")
    finally:
        connection.close()
    data = bytearray(path.read_bytes())
    assert len(data) == PAGE_SIZE
    assert data[18:20] == b"\x01\x01"
    if wal_header:
        data[18:20] = b"\x02\x02"
    return bytes(data)


def encrypt_database(
    plaintext_database: bytes,
    *,
    entry: dict[str, str],
    nonce_label: str,
) -> list[bytes]:
    pages = [
        plaintext_database[offset : offset + PAGE_SIZE]
        for offset in range(0, len(plaintext_database), PAGE_SIZE)
    ]
    return [
        encrypt_page(
            page,
            page_number,
            entry=entry,
            nonce_label=nonce_label,
        )
        for page_number, page in enumerate(pages, start=1)
    ]


def changed_frame_bodies(source: list[bytes], target: list[bytes]) -> list[tuple[int, bytes]]:
    frames: list[tuple[int, bytes]] = []
    for index in range(max(len(source), len(target))):
        source_page = source[index] if index < len(source) else None
        target_page = target[index] if index < len(target) else None
        if target_page is not None and target_page != source_page:
            frames.append((index + 1, target_page))
    return frames


def wal_checksum(
    data: bytes,
    previous: tuple[int, int],
    byteorder: str,
) -> tuple[int, int]:
    s0, s1 = previous
    for offset in range(0, len(data), 8):
        x0, x1 = struct.unpack_from(f"{byteorder}II", data, offset)
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def build_wal(
    frames: list[tuple[int, bytes, int, tuple[int, int] | None]],
    *,
    magic: int = snapshot.WAL_MAGIC_LE_CHECKSUM,
    salt: tuple[int, int] = (0x10203040, 0x50607080),
    corrupt_checksum_frames: frozenset[int] = frozenset(),
) -> bytes:
    byteorder = "<" if magic == snapshot.WAL_MAGIC_LE_CHECKSUM else ">"
    header_prefix = struct.pack(
        ">6I",
        magic,
        snapshot.WAL_VERSION,
        PAGE_SIZE,
        7,
        salt[0],
        salt[1],
    )
    checksum = wal_checksum(header_prefix, (0, 0), byteorder)
    result = bytearray(header_prefix + struct.pack(">II", *checksum))
    for frame_index, (page_number, page, database_pages, salt_override) in enumerate(frames):
        frame_salt = salt_override or salt
        frame_prefix = struct.pack(
            ">4I",
            page_number,
            database_pages,
            frame_salt[0],
            frame_salt[1],
        )
        checksum = wal_checksum(frame_prefix[:8] + page, checksum, byteorder)
        stored_checksum = bytearray(struct.pack(">II", *checksum))
        if frame_index in corrupt_checksum_frames:
            stored_checksum[-1] ^= 0x01
        result.extend(frame_prefix + stored_checksum + page)
    return bytes(result)


def replace_final_commit_dbsize(wal: bytes, database_pages: int) -> bytes:
    mutable = bytearray(wal)
    if len(mutable) < 32 + WAL_FRAME_SIZE:
        raise AssertionError("WAL has no frames")
    mutable[32 + 4 : 32 + 8] = struct.pack(">I", database_pages)
    return bytes(mutable)


class CipherSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.entry = make_key_entry()
        self.key = snapshot.load_keys(
            {"version": 1, "databases": [self.entry]}
        )[self.entry["relative"]]

        self.plain_base = build_plain_database(self.root, "plain-base", [])
        self.plain_one = build_plain_database(self.root, "plain-one", ["one"])
        self.plain_two = build_plain_database(self.root, "plain-two", ["one", "two"])
        self.plain_empty_wal = build_empty_database(
            self.root, "plain-empty-wal", wal_header=True
        )
        self.plain_empty_rollback = build_empty_database(
            self.root, "plain-empty-rollback", wal_header=False
        )
        self.pages_base = encrypt_database(
            self.plain_base, entry=self.entry, nonce_label="base"
        )
        self.pages_one = encrypt_database(
            self.plain_one, entry=self.entry, nonce_label="one"
        )
        self.pages_two = encrypt_database(
            self.plain_two, entry=self.entry, nonce_label="two"
        )
        self.pages_empty_wal = encrypt_database(
            self.plain_empty_wal, entry=self.entry, nonce_label="empty-wal"
        )
        self.pages_empty_rollback = encrypt_database(
            self.plain_empty_rollback,
            entry=self.entry,
            nonce_label="empty-rollback",
        )
        self.database_path = self.root / "message_0.db"
        self.database_path.write_bytes(b"".join(self.pages_empty_wal))

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_loads_keys_without_exposing_secret_material(self) -> None:
        key_path = self.root / "keys.json"
        key_path.write_text(
            json.dumps({"version": 1, "databases": [self.entry]}),
            encoding="utf-8",
        )
        loaded = snapshot.load_keys(key_path)
        record = loaded[self.entry["relative"]]
        self.assertEqual(record.key, bytes.fromhex(self.entry["key"]))
        self.assertNotIn(self.entry["key"], repr(record))
        self.assertNotIn(self.entry["hmac_key"], repr(record))

        invalid = dict(self.entry)
        invalid["hmac_key"] = "00" * 32
        with self.assertRaises(snapshot.KeyDataError) as caught:
            snapshot.load_keys({"version": 1, "databases": [invalid]})
        self.assertNotIn(invalid["key"], str(caught.exception))

    def test_snapshot_is_authenticated_read_only_and_uses_reserve_80(self) -> None:
        before = hashlib.sha256(self.database_path.read_bytes()).digest()
        direct_mapping = {
            field: self.entry[field] for field in ("key", "hmac_key", "salt")
        }
        connection = snapshot.read_snapshot(self.database_path, direct_mapping)
        try:
            self.assertEqual(connection.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertEqual(
                connection.execute("SELECT count(*) FROM sqlite_master").fetchone()[0],
                0,
            )
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("CREATE TABLE blocked(value)")
        finally:
            connection.close()
        after = hashlib.sha256(self.database_path.read_bytes()).digest()
        self.assertEqual(before, after)

    def test_page_salt_must_match_key_record(self) -> None:
        wrong_salt = snapshot.KeyRecord(
            relative=self.key.relative,
            key=self.key.key,
            hmac_key=self.key.hmac_key,
            salt=b"\xaa" * 16,
        )
        with self.assertRaises(snapshot.SnapshotIntegrityError) as caught:
            snapshot.read_snapshot(self.database_path, wrong_salt)
        self.assertEqual(caught.exception.code, "PAGE_SALT_INVALID")

    def test_tampered_page_hmac_is_rejected(self) -> None:
        tampered = bytearray(self.database_path.read_bytes())
        tampered[HMAC_OFFSET] ^= 0x01
        self.database_path.write_bytes(tampered)
        with self.assertRaises(snapshot.SnapshotIntegrityError) as caught:
            snapshot.read_snapshot(self.database_path, self.key)
        self.assertEqual(caught.exception.code, "PAGE_HMAC_INVALID")

    def test_replays_commit_and_ignores_uncommitted_tail(self) -> None:
        first_changes = changed_frame_bodies(self.pages_base, self.pages_one)
        frames = [
            (page_number, page, 0, None)
            for page_number, page in first_changes[:-1]
        ]
        frames.append((first_changes[-1][0], first_changes[-1][1], len(self.pages_one), None))
        frames.extend(
            (page_number, page, 0, None)
            for page_number, page in changed_frame_bodies(self.pages_one, self.pages_two)
        )
        replayed = snapshot._replay_wal_pages(
            self.pages_base,
            build_wal(frames),
            self.key,
        )
        self.assertEqual(replayed, self.pages_one)

    def test_ignores_incomplete_tail_after_last_commit(self) -> None:
        changes = changed_frame_bodies(self.pages_base, self.pages_one)
        commit_wal = build_wal(
            [
                (page_number, page, 0, None)
                for page_number, page in changes[:-1]
            ]
            + [(changes[-1][0], changes[-1][1], len(self.pages_one), None)]
        )
        replayed = snapshot._replay_wal_pages(
            self.pages_base,
            commit_wal + b"\x00" * 137,
            self.key,
        )
        self.assertEqual(replayed, self.pages_one)

    def test_bad_frame_checksum_cannot_commit(self) -> None:
        first_changes = changed_frame_bodies(self.pages_base, self.pages_one)
        second_changes = changed_frame_bodies(self.pages_one, self.pages_two)
        frames = [
            (page_number, page, 0, None)
            for page_number, page in first_changes[:-1]
        ]
        frames.append(
            (first_changes[-1][0], first_changes[-1][1], len(self.pages_one), None)
        )
        second_start = len(frames)
        frames.extend(
            (page_number, page, 0, None)
            for page_number, page in second_changes[:-1]
        )
        frames.append(
            (second_changes[-1][0], second_changes[-1][1], len(self.pages_two), None)
        )
        wal = build_wal(
            frames,
            corrupt_checksum_frames=frozenset({second_start + len(second_changes) - 1}),
        )
        replayed = snapshot._replay_wal_pages(self.pages_base, wal, self.key)
        self.assertEqual(replayed, self.pages_one)

    def test_checkpoint_salt_change_stops_old_tail_replay(self) -> None:
        first_changes = changed_frame_bodies(self.pages_base, self.pages_one)
        frames = [
            (page_number, page, 0, None)
            for page_number, page in first_changes[:-1]
        ]
        frames.append(
            (first_changes[-1][0], first_changes[-1][1], len(self.pages_one), None)
        )
        old_salt = (0x00112233, 0x44556677)
        second_changes = changed_frame_bodies(self.pages_one, self.pages_two)
        frames.extend(
            (page_number, page, 0, old_salt)
            for page_number, page in second_changes[:-1]
        )
        frames.append(
            (
                second_changes[-1][0],
                second_changes[-1][1],
                len(self.pages_two),
                old_salt,
            )
        )
        replayed = snapshot._replay_wal_pages(
            self.pages_base,
            build_wal(frames),
            self.key,
        )
        self.assertEqual(replayed, self.pages_one)

    def test_committed_wal_hmac_failure_is_explicit(self) -> None:
        changes = changed_frame_bodies(self.pages_base, self.pages_one)
        page_number, page = changes[-1]
        tampered_page = bytearray(page)
        tampered_page[HMAC_OFFSET] ^= 0x01
        frames = [
            (number, body, 0, None)
            for number, body in changes[:-1]
        ]
        frames.append((page_number, bytes(tampered_page), len(self.pages_one), None))
        with self.assertRaises(snapshot.SnapshotIntegrityError) as caught:
            snapshot._replay_wal_pages(
                self.pages_base,
                build_wal(frames),
                self.key,
            )
        self.assertEqual(caught.exception.code, "PAGE_HMAC_INVALID")

    def test_committed_dbsize_resizes_snapshot(self) -> None:
        changes = changed_frame_bodies(self.pages_base, self.pages_one)
        wal = build_wal(
            [
                (number, body, 0, None)
                for number, body in changes[:-1]
            ]
            + [(changes[-1][0], changes[-1][1], 1, None)]
        )
        replayed = snapshot._replay_wal_pages(self.pages_base, wal, self.key)
        self.assertEqual(len(replayed), 1)
        self.assertEqual(replayed[0], self.pages_one[0])

    def test_rejects_active_rollback_journal(self) -> None:
        rollback_path = self.root / "rollback.db"
        rollback_path.write_bytes(b"".join(self.pages_empty_rollback))
        Path(f"{rollback_path}-journal").write_bytes(b"hot journal")
        with self.assertRaises(snapshot.SnapshotConsistencyError) as caught:
            snapshot.read_snapshot(rollback_path, self.key)
        self.assertEqual(caught.exception.code, "ROLLBACK_JOURNAL_ACTIVE")
        self.assertTrue(caught.exception.retryable)

    def test_rejects_wal_without_shm(self) -> None:
        Path(f"{self.database_path}-wal").write_bytes(b"")
        with self.assertRaises(snapshot.SnapshotConsistencyError) as caught:
            snapshot.read_snapshot(self.database_path, self.key)
        self.assertEqual(caught.exception.code, "WAL_SHM_MISSING")

    @unittest.skipUnless(snapshot.fcntl is not None, "requires POSIX fcntl lockf")
    def test_live_wal_snapshot_locks_shm_and_keeps_sources_unchanged(self) -> None:
        wal = b""
        wal_path = Path(f"{self.database_path}-wal")
        shm_path = Path(f"{self.database_path}-shm")
        wal_path.write_bytes(wal)
        shm_path.write_bytes(bytes(136))
        database_before = hashlib.sha256(self.database_path.read_bytes()).digest()
        wal_before = hashlib.sha256(wal).digest()
        shm_before = hashlib.sha256(shm_path.read_bytes()).digest()

        connection = snapshot.read_snapshot(self.database_path, self.key)
        try:
            rows = connection.execute("SELECT count(*) FROM sqlite_master").fetchall()
            self.assertEqual(rows, [(0,)])
        finally:
            connection.close()

        self.assertEqual(
            database_before,
            hashlib.sha256(self.database_path.read_bytes()).digest(),
        )
        self.assertEqual(wal_before, hashlib.sha256(wal_path.read_bytes()).digest())
        self.assertEqual(shm_before, hashlib.sha256(shm_path.read_bytes()).digest())


if __name__ == "__main__":
    unittest.main()
