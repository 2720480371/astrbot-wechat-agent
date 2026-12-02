from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

NATIVE_DATA = Path(__file__).resolve().parents[1]
if str(NATIVE_DATA) not in sys.path:
    sys.path.insert(0, str(NATIVE_DATA))

import key_discovery
import native_sender
import relay


class _FakeExports:
    def __init__(self) -> None:
        self.setup_calls: list[str] = []
        self.start_calls: list[tuple[str, str]] = []
        self.poll_count = 0
        self.mode = "ok"

    def setup(self, probe_path: str) -> dict:
        self.setup_calls.append(probe_path)
        return {"noopSubmitted": True}

    def noop_status(self) -> dict:
        return {
            "initialized": True,
            "idle": True,
            "noopRan": True,
            "noopError": "",
            "executorTid": 4868,
            "allocations": "1",
            "frees": "1",
            "live": "0",
        }

    def health(self) -> dict:
        return {"initialized": True, "executorTid": 4868, "noopRan": True, "idle": True}

    def start_send(self, call_id: str, json_payload: str) -> dict:
        self.start_calls.append((call_id, json_payload))
        self.poll_count = 0
        if self.mode == "reject_dispatch":
            return {"dispatched": False, "rc": -1}
        return {"dispatched": True, "rc": 0}

    def poll_send(self, call_id: str) -> dict:
        self.poll_count += 1
        if self.mode == "hang":
            return {"found": True, "invoked": True, "completed": False, "destroyed": False, "idle": False}
        if self.mode == "contact_not_found":
            return {
                "found": True,
                "invoked": True,
                "completed": True,
                "destroyed": True,
                "idle": True,
                "output": "",
                "error": "Contact not found: wxid_missing",
                "adapterError": "",
            }
        if self.mode == "output_contact_not_found":
            return {
                "found": True,
                "invoked": True,
                "completed": True,
                "destroyed": True,
                "idle": True,
                "output": json.dumps({"success": False, "error_message": "Contact not found"}),
                "error": "",
                "adapterError": "",
            }
        return {
            "found": True,
            "invoked": True,
            "completed": True,
            "destroyed": True,
            "idle": True,
            "output": json.dumps({"success": True, "local_id": 99}),
            "error": "",
            "adapterError": "",
        }


class NativeSenderAndRelayTests(unittest.TestCase):
    def _build_env(self, tmpdir: Path, *, exe_digest: str | None = None):
        pid = 3710
        proc_dir = tmpdir / "proc" / str(pid)
        (proc_dir / "root" / "tmp").mkdir(parents=True)
        (proc_dir / "exe").write_bytes(b"fake-wechat-elf")
        (proc_dir / "stat").write_text(
            "3710 (wechat) S " + " ".join(["0"] * 18) + " 123456 0",
            encoding="utf-8",
        )
        probe_bytes = b"fake-probe-so"
        probe_path = tmpdir / "libpelorus-executor-probe.so"
        probe_path.write_bytes(probe_bytes)
        agent_path = tmpdir / "native_send_agent.js"
        agent_path.write_text("// fake", encoding="utf-8")

        exports = _FakeExports()
        script = mock.Mock(exports_sync=exports)
        session = mock.Mock()
        session.create_script.return_value = script
        device = mock.Mock()
        device.attach.return_value = session
        fake_frida = mock.Mock()
        fake_frida.get_local_device.return_value = device

        exe_sha = exe_digest or key_discovery.ELF_SHA256
        probe_sha = hashlib.sha256(probe_bytes).hexdigest()

        class _Clock:
            def __init__(self) -> None:
                self.now = 100.0

            def __call__(self) -> float:
                return self.now

            def sleep(self, dt: float) -> None:
                self.now += dt

        clock = _Clock()
        sender = native_sender.NativeSender(
            probe_so_path=probe_path,
            agent_path=agent_path,
            proc_root=tmpdir / "proc",
            locate_fn=lambda _c: (pid, tmpdir / "db_storage", "wxid_self"),
            frida_loader=lambda _p: fake_frida,
            clock=clock,
            sleeper=clock.sleep,
        )
        return sender, exports, exe_sha, probe_sha, tmpdir / "proc" / str(pid) / "root" / "tmp"

    def test_send_text_happy_path_and_pre_post_send_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sender, exports, exe_sha, probe_sha, container_tmp = self._build_env(Path(td))
            with (
                mock.patch.object(native_sender, "PROBE_SO_SHA256", probe_sha),
                mock.patch.object(
                    native_sender,
                    "_file_sha256",
                    side_effect=lambda _p: exe_sha,
                ),
            ):
                res = sender.send_text("wxid_owner", "你好 🚀\n第二行", expected_self_username="wxid_self")
                self.assertTrue(res["ok"])
                self.assertTrue(res["dispatched"])
                self.assertEqual(res["transport"], "native_executor")
                self.assertEqual(res["executor_tid"], 4868)
                self.assertEqual(res["output"], {"success": True, "local_id": 99})
                self.assertTrue((container_tmp / native_sender.PROBE_CONTAINER_NAME).exists())

                _, payload = exports.start_calls[0]
                self.assertTrue(payload.isascii())
                self.assertEqual(json.loads(payload), {"chat_id": "wxid_owner", "content": "你好 🚀\n第二行"})

                # Pre-send Contact not found -> dispatched=False
                exports.mode = "contact_not_found"
                with self.assertRaises(native_sender.NativeSendError) as ctx_nf:
                    sender.send_text("wxid_missing", "hi", expected_self_username="wxid_self")
                self.assertFalse(ctx_nf.exception.dispatched)

                # Pre-send Contact not found via JSON output success=false -> dispatched=False
                exports.mode = "output_contact_not_found"
                with self.assertRaises(native_sender.NativeSendError) as ctx_onf:
                    sender.send_text("wxid_missing", "hi", expected_self_username="wxid_self")
                self.assertFalse(ctx_onf.exception.dispatched)
                self.assertEqual(ctx_onf.exception.error, "ContactNotFound")

                # Post-dispatch timeout -> dispatched=True (never double-send!)
                exports.mode = "hang"
                with self.assertRaises(native_sender.NativeSendError) as ctx_to:
                    sender.send_text("wxid_owner", "hi", expected_self_username="wxid_self", timeout=0.05)
                self.assertTrue(ctx_to.exception.dispatched)

                # Account mismatch -> dispatched=False
                exports.mode = "ok"
                with self.assertRaises(native_sender.NativeSendError) as ctx_acct:
                    sender.send_text("wxid_owner", "hi", expected_self_username="wxid_other")
                self.assertFalse(ctx_acct.exception.dispatched)

    def test_rejects_mismatched_binary_sha_and_invalid_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sender, _, _, probe_sha, _ = self._build_env(Path(td), exe_digest="0" * 64)
            with self.assertRaises(native_sender.NativeSendError):
                sender.send_text("", "hi")
            with self.assertRaises(native_sender.NativeSendError):
                sender.send_text("wxid_a", "   ")
            with self.assertRaises(native_sender.NativeSendError):
                sender.send_text("wxid_a", "a\x00b")

            with (
                mock.patch.object(native_sender, "PROBE_SO_SHA256", probe_sha),
                mock.patch.object(native_sender, "_file_sha256", return_value="deadbeef" * 8),
            ):
                with self.assertRaises(native_sender.NativeSendError) as ctx:
                    sender.send_text("wxid_a", "hello")
                self.assertFalse(ctx.exception.dispatched)
                self.assertEqual(ctx.exception.error, "UnsupportedWeChatBinary")

    def test_relay_dispatch_send_text_validation_and_forwarding(self) -> None:
        store = mock.Mock()
        store.self_username = "wxid_self"
        store.resolve.return_value = {"username": "wxid_owner", "display_name": "示例联系人"}
        sender = mock.Mock()
        sender.send_text.return_value = {"ok": True, "dispatched": True, "transport": "native_executor"}

        resp = relay.dispatch_request(
            store,
            {"method": "send_text", "target": "示例联系人", "text": "hello"},
            sender=sender,
        )
        self.assertEqual(resp["ok"], True)
        sender.send_text.assert_called_once_with(
            "wxid_owner", "hello", expected_self_username="wxid_self"
        )

        # Propagate NativeSendError with dispatched flag
        sender.send_text.side_effect = native_sender.NativeSendError("timeout", dispatched=True, error_code="NativeSendTimeout")
        err_resp = relay.dispatch_request(
            store,
            {"method": "send_text", "target": "示例联系人", "text": "hello"},
            sender=sender,
        )
        self.assertEqual(err_resp["ok"], False)
        self.assertEqual(err_resp["dispatched"], True)
        self.assertEqual(err_resp["error"], "NativeSendTimeout")


if __name__ == "__main__":
    unittest.main()
