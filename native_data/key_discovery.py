"""Read the logged-in Linux WeChat codec contexts without attaching or stopping it.

This layout is verified only for the pinned 4.1.13.29 ELF. Keys never leave the
host secret file; callers receive counts, not key material or process memory.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import struct
import subprocess

ELF_SHA256 = "a1ca2063839833af48b15f1f9042399c71425fa37a369a4b50d7010b70fe2018"
DEFAULT_CONTAINER = os.getenv("WECHAT_CONTAINER", "wechat-selkies").strip()
if not DEFAULT_CONTAINER:
    raise ValueError("WECHAT_CONTAINER 不能为空")
SHAPE = struct.pack("<11I", 0, 256000, 2, 16, 32, 16, 16, 4096, 99, 80, 64)


def locate_account(container: str = DEFAULT_CONTAINER) -> tuple[int, Path, str]:
    rows = subprocess.check_output(
        ["docker", "top", container, "-eo", "pid,comm,args"], text=True, timeout=10
    ).splitlines()[1:]
    matches = [int(parts[0]) for row in rows if len(parts := row.split()) >= 3
               and parts[1:3] == ["wechat", "/usr/bin/wechat"]]
    if len(matches) != 1:
        raise RuntimeError("ExpectedOneWeChatProcess")
    pid = matches[0]
    roots = list(Path(f"/proc/{pid}/root/config").glob("**/db_storage"))
    if len(roots) != 1:
        raise RuntimeError("ExpectedOneLoggedInAccount")
    name, separator, suffix = roots[0].parent.name.rpartition("_")
    if not separator or not suffix or not name.startswith("wxid_"):
        raise RuntimeError("UnrecognizedAccountDirectory")
    return pid, roots[0], name


def unmask_keyspec(masked: bytes, salt: bytes) -> bytes:
    if len(masked) != 99 or len(salt) != 16:
        raise ValueError("InvalidCodecMaterial")
    # The 32 salt hex characters cover every position of the repeating pad.
    pad = bytearray(32)
    for index, byte in enumerate(salt.hex().encode("ascii"), 66):
        pad[index % 32] = masked[index] ^ byte
    clear = bytes(byte ^ pad[index % 32] for index, byte in enumerate(masked))
    if clear[:2] != b"x'" or clear[-1:] != b"'" or clear[66:98] != salt.hex().encode():
        raise ValueError("InvalidCodecKeyspec")
    try:
        material = bytes.fromhex(clear[2:98].decode("ascii"))
    except (ValueError, UnicodeError) as error:
        raise ValueError("InvalidCodecKeyspec") from error
    if len(material) != 48 or material[32:] != salt:
        raise ValueError("InvalidCodecKeyspec")
    return material[:32]


def discover_keys(pid: int, root: Path, *, max_scan_bytes: int = 512 * 1024**2) -> dict:
    proc = Path(f"/proc/{pid}")
    with (proc / "exe").open("rb") as binary:
        digest = hashlib.file_digest(binary, "sha256").hexdigest()
    if digest != ELF_SHA256:
        raise RuntimeError("UnsupportedWeChatBinary")
    pages = {}
    for path in root.glob("**/*.db"):
        with path.open("rb") as stream:
            page = stream.read(4096)
        if len(page) == 4096 and not page.startswith(b"SQLite format 3\0"):
            pages.setdefault(page[:16], []).append((path.relative_to(root).as_posix(), page))
    found = {}
    scanned = 0
    with (proc / "mem").open("rb", buffering=0) as memory:
        def read(address: int, size: int) -> bytes:
            if not 0x10000 < address < 0x800000000000:
                return b""
            try:
                memory.seek(address)
                return memory.read(size)
            except (OSError, OverflowError, ValueError):
                return b""

        def pointer(address: int) -> int:
            return int.from_bytes(read(address, 8), "little")

        for line in (proc / "maps").read_text().splitlines():
            parts = line.split()
            start, end = (int(value, 16) for value in parts[0].split("-"))
            name = parts[-1] if len(parts) >= 6 else ""
            if parts[1] != "rw-p" or name not in ("", "[heap]") or end-start >= 128*1024**2:
                continue
            if scanned + end-start > max_scan_bytes:
                continue
            blob = read(start, end-start)
            scanned += len(blob)
            offset = 0
            while (offset := blob.find(SHAPE, offset)) >= 0:
                base = start + offset
                offset += 4
                salt = read(pointer(base + 72), 16)
                if salt not in pages:
                    continue
                for ctx_offset in (104, 112):
                    cipher = pointer(base + ctx_offset)
                    spec = read(pointer(cipher + 32), 99)
                    try:
                        key = unmask_keyspec(spec, salt)
                    except ValueError:
                        continue
                    mac_key = hashlib.pbkdf2_hmac("sha512", key, bytes(v ^ 0x3a for v in salt), 2, 32)
                    for relative, page in pages[salt]:
                        actual = hmac.new(mac_key, page[16:4032]+struct.pack("<I", 1), hashlib.sha512).digest()
                        if hmac.compare_digest(actual, page[4032:]):
                            found[relative] = {"relative": relative, "key": key.hex(),
                                               "hmac_key": mac_key.hex(), "salt": salt.hex()}
    if not all(name in found for name in ("contact/contact.db", "message/message_0.db", "session/session.db")):
        raise RuntimeError("RequiredDatabaseKeysNotFound")
    return {"version": 1, "binary_sha256": digest, "databases": list(found.values())}


def write_secret(path: Path, value: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    path.chmod(0o600)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", default=DEFAULT_CONTAINER)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reuse-verified", action="store_true")
    args = parser.parse_args()
    pid, root, _ = locate_account(args.container)
    if args.reuse_verified and args.output.exists():
        try:
            existing = json.loads(args.output.read_text(encoding="utf-8"))
            from cipher_snapshot import load_keys
            keys = load_keys(existing)
            with Path(f"/proc/{pid}/exe").open("rb") as binary:
                valid = hashlib.file_digest(binary, "sha256").hexdigest() == ELF_SHA256
            for name, record in keys.items():
                with (root/name).open("rb") as stream:
                    page = stream.read(4096)
                mac_key = record.hmac_key
                valid = valid and len(page) == 4096 and hmac.compare_digest(
                    hmac.new(mac_key, page[16:4032]+struct.pack("<I", 1), hashlib.sha512).digest(), page[4032:])
            if valid and all(name in keys for name in ("message/message_0.db", "contact/contact.db", "session/session.db")):
                print(json.dumps({"verified_databases": len(keys), "reused": True}))
                return
        except (OSError, ValueError, KeyError):
            pass
    result = discover_keys(pid, root)
    write_secret(args.output, result)
    print(json.dumps({"verified_databases": len(result["databases"]), "binary_sha256": ELF_SHA256}))


if __name__ == "__main__":
    main()
