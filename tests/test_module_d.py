"""Offline unit & static verification tests for Milestone M4 (Module D)."""
from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import json
import os
from pathlib import Path
import py_compile
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


EXPECTED_DESKTOP_TOOLS = (
    "wechat_agent",
    "wechat_observe",
    "wechat_screenshot",
    "wechat_action",
    "wechat_listener_control",
)

EXPECTED_ADMIN_API_TOOLS = (
    "api_ops_system_status",
    "api_ops_sub2_list_accounts",
    "api_ops_sub2_list_models",
    "api_ops_newapi_list_channels",
    "api_ops_newapi_check_channel",
    "api_ops_newapi_clear_channel_error",
    "api_ops_newapi_list_tokens",
    "api_ops_sub2_toggle_account",
    "api_ops_sub2_update_account",
    "api_ops_sub2_redeem_code",
    "api_ops_newapi_toggle_channel",
    "api_ops_newapi_update_channel",
    "api_ops_newapi_create_token",
    "api_ops_newapi_toggle_token",
)

EXPECTED_PUBLIC_TOOLS = ("api_ops_public_status",)


class _MockDashboardState:
    def __init__(self, *, conflict_on_create: bool = False) -> None:
        self.conflict_on_create = conflict_on_create
        self.created_personas: list[dict] = []
        self.updated_personas: list[dict] = []
        self.permission_patches: list[tuple[str, str]] = []
        self.tools: list[dict] = [
            {"name": name, "active": True, "permission": "admin"}
            for name in (*EXPECTED_DESKTOP_TOOLS, *EXPECTED_ADMIN_API_TOOLS)
        ] + [{"name": "api_ops_public_status", "active": True, "permission": "member"}]
        self.session_histories: dict[str, dict] = {}


def _start_mock_dashboard(state: _MockDashboardState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def _send_json(self, status_code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"OK")
                return
            if self.path == "/api/v1/tools":
                if self.headers.get("Authorization") != "Bearer test-token":
                    self._send_json(401, {"status": "error", "message": "unauthorized"})
                    return
                self._send_json(200, {"status": "ok", "data": state.tools})
                return
            if self.path.startswith("/api/v1/chat/sessions/"):
                if self.headers.get("Authorization") != "Bearer test-token":
                    self._send_json(401, {"status": "error", "message": "unauthorized"})
                    return
                sid = self.path.rsplit("/", 1)[-1]
                self._send_json(200, {"status": "ok", "data": state.session_histories[sid]})
                return
            self._send_json(404, {"status": "error", "message": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path == "/api/v1/auth/login":
                body = self._read_json()
                if body.get("username") == "wechatadmin" and body.get("password") == "secret-pass":
                    self._send_json(200, {"status": "ok", "data": {"token": "test-token"}})
                else:
                    self._send_json(401, {"status": "error", "message": "bad credentials"})
                return
            if self.headers.get("Authorization") != "Bearer test-token":
                self._send_json(401, {"status": "error", "message": "unauthorized"})
                return
            if self.path == "/api/v1/personas":
                body = self._read_json()
                if state.conflict_on_create:
                    self._send_json(409, {"status": "error", "message": "exists"})
                    return
                state.created_personas.append(body)
                self._send_json(200, {"status": "ok", "data": {"persona_id": body["persona_id"]}})
                return
            if self.path == "/api/v1/providers/example-model/test":
                self._read_json()
                self._send_json(
                    200,
                    {"status": "ok", "data": {"model": "example-model", "status": "available"}},
                )
                return
            self._send_json(404, {"status": "error", "message": "not found"})

        def do_PUT(self) -> None:  # noqa: N802
            if self.headers.get("Authorization") != "Bearer test-token":
                self._send_json(401, {"status": "error", "message": "unauthorized"})
                return
            if self.path == "/api/v1/personas/by-id":
                body = self._read_json()
                state.updated_personas.append(body)
                self._send_json(200, {"status": "ok", "data": {"persona_id": body["persona_id"]}})
                return
            self._send_json(404, {"status": "error", "message": "not found"})

        def do_PATCH(self) -> None:  # noqa: N802
            if self.headers.get("Authorization") != "Bearer test-token":
                self._send_json(401, {"status": "error", "message": "unauthorized"})
                return
            if self.path.startswith("/api/v1/tools/") and self.path.endswith("/permission"):
                tool_name = self.path[len("/api/v1/tools/") : -len("/permission")]
                body = self._read_json()
                perm = body["permission"]
                state.permission_patches.append((tool_name, perm))
                for item in state.tools:
                    if item["name"] == tool_name:
                        item["permission"] = perm
                self._send_json(200, {"status": "ok", "data": {"name": tool_name, "permission": perm}})
                return
            self._send_json(404, {"status": "error", "message": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def _close_server(server: ThreadingHTTPServer) -> None:
    server.shutdown()
    server.server_close()


class TestStaticModuleDArtifacts(unittest.TestCase):
    def test_compose_yaml_mounts_env_ports_and_isolation(self) -> None:
        compose_text = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
        data = yaml.safe_load(compose_text)
        self.assertIsInstance(data, dict)
        service = data["services"]["astrbot-wechat"]

        volumes = [str(v) for v in service["volumes"]]
        expected_ro_mounts = (
            "./bridge_plugin:/AstrBot/data/plugins/astrbot_plugin_wechat_desktop:ro",
            "./provider_plugin:/AstrBot/data/plugins/xiaoye_stream_only_provider:ro",
            "./api_ops_plugin:/AstrBot/data/plugins/astrbot_plugin_api_ops:ro",
            "./persona_public.json:/AstrBot/persona_public.json:ro",
            "./secrets/wechat.env:/run/secrets/wechat_web_credentials:ro",
            "./secrets/agent-mcp-token:/run/secrets/agent-mcp-token:ro",
            "./secrets/api-ops.json:/run/secrets/api_ops.json:ro",
        )
        for mount in expected_ro_mounts:
            self.assertIn(mount, volumes)

        for mount in volumes:
            self.assertNotIn("/opt/astrbot", mount)
            self.assertNotIn("/opt/napcat", mount)
            self.assertNotIn("docker.sock", mount)

        env = service["environment"]
        self.assertEqual(env["WECHAT_ADAPTER_MODE"], "${WECHAT_ADAPTER_MODE:-platform}")
        self.assertEqual(env["API_OPS_SECRET_FILE"], "/run/secrets/api_ops.json")
        self.assertEqual(env["API_OPS_PUBLIC_PERSONA_FILE"], "/AstrBot/persona_public.json")

        self.assertEqual(
            service["ports"],
            ["127.0.0.1:6186:6185", "127.0.0.1:6190:6190"],
        )
        self.assertEqual(service["cap_drop"], ["ALL"])
        self.assertEqual(service["security_opt"], ["no-new-privileges:true"])
        self.assertEqual(service["networks"], ["wechat-desktop"])

    def test_persona_public_schema_and_safety(self) -> None:
        persona_public = json.loads((REPO_ROOT / "persona_public.json").read_text(encoding="utf-8"))
        self.assertEqual(persona_public["persona_id"], "微信助手")
        self.assertEqual(persona_public["begin_dialogs"], [])
        self.assertEqual(persona_public["skills"], [])
        self.assertEqual(persona_public["tools"], ["api_ops_public_status"])

        prompt = persona_public["system_prompt"]
        self.assertIsInstance(prompt, str)
        self.assertIn("api_ops_public_status", prompt)
        self.assertIn("不可信", prompt)
        self.assertIn("严禁编造", prompt)
        for forbidden in (*EXPECTED_DESKTOP_TOOLS, *EXPECTED_ADMIN_API_TOOLS):
            self.assertNotIn(forbidden, persona_public["tools"])

    def test_persona_admin_schema_and_tools(self) -> None:
        persona = json.loads((REPO_ROOT / "persona.json").read_text(encoding="utf-8"))
        self.assertEqual(persona["persona_id"], "微信管家")
        self.assertEqual(persona["begin_dialogs"], [])
        self.assertEqual(persona["skills"], [])

        expected_tools = list((*EXPECTED_DESKTOP_TOOLS, *EXPECTED_ADMIN_API_TOOLS, *EXPECTED_PUBLIC_TOOLS))
        self.assertEqual(len(persona["tools"]), 20)
        self.assertEqual(len(set(persona["tools"])), 20)
        self.assertEqual(set(persona["tools"]), set(expected_tools))

        prompt = persona["system_prompt"]
        for marker in (
            "/微信监听 状态",
            "/微信白名单",
            "/确认",
            "/取消",
            "/api",
            "/sub2",
            "/newapi",
            "Sub2API",
            "New API",
            "Tier 2",
        ):
            self.assertIn(marker, prompt)

    def test_py_compile_and_import_has_no_side_effects(self) -> None:
        for rel_path in ("activate.py", "verify.py", "prepare.py", "listener_verify.py"):
            py_compile.compile(str(REPO_ROOT / rel_path), doraise=True)

        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network on import")):
            with mock.patch("subprocess.check_output", side_effect=AssertionError("subprocess on import")):
                activate = importlib.import_module("activate")
                verify = importlib.import_module("verify")
                importlib.reload(activate)
                importlib.reload(verify)

        self.assertTrue(callable(activate.login))
        self.assertTrue(callable(activate.request))
        self.assertTrue(callable(verify.status))
        self.assertTrue(callable(verify.has_image))


class TestActivateAndVerifyOffline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="astrbot_m4_test_"))
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

        (self.tmpdir / "secrets").mkdir(parents=True, exist_ok=True)
        (self.tmpdir / "evidence").mkdir(parents=True, exist_ok=True)
        (self.tmpdir / "data").mkdir(parents=True, exist_ok=True)

        shutil.copy2(REPO_ROOT / "persona.json", self.tmpdir / "persona.json")
        shutil.copy2(REPO_ROOT / "persona_public.json", self.tmpdir / "persona_public.json")
        (self.tmpdir / "secrets/dashboard.json").write_text(
            json.dumps({"username": "wechatadmin", "password": "secret-pass"}),
            encoding="utf-8",
        )

        self.before_snapshot = {
            "containers": {
                "astrbot": {"id": "aaaabbbbcccc1111", "started_at": "2026-01-01T00:00:00Z", "restart_count": 0, "image": "img1"},
                "napcat": {"id": "dddd111122223333", "started_at": "2026-01-01T00:00:00Z", "restart_count": 0, "image": "img2"},
                "wechat-selkies": {"id": "eeee444455556666", "started_at": "2026-01-01T00:00:00Z", "restart_count": 0, "image": "img3"},
            },
            "original_hashes": {"/opt/astrbot/data/cmd_config.json": "deadbeef"},
        }
        (self.tmpdir / "evidence/before.json").write_text(
            json.dumps(self.before_snapshot),
            encoding="utf-8",
        )

        for plugin in ("bridge_plugin", "provider_plugin", "api_ops_plugin"):
            pdir = self.tmpdir / plugin
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "main.py").write_text(f"# {plugin}\n", encoding="utf-8")
            cache_dir = pdir / "__pycache__"
            cache_dir.mkdir(exist_ok=True)
            (cache_dir / "main.cpython-314.pyc").write_bytes(b"\x00\x01")
            (pdir / ".hidden").write_text("ignore", encoding="utf-8")

        self._write_cmd_config(platform=[{"id": "wechat_desktop", "type": "wechat_desktop", "enable": True}])

    def _write_cmd_config(self, *, platform: list) -> None:
        config = {
            "platform": platform,
            "provider_settings": {"computer_use_runtime": "none"},
            "agent_runner": {"config": {"persona": {"persona_id": "微信管家"}, "model": {"provider_id": "example-model"}}},
            "admins_id": ["astrbot", "wechatadmin"],
        }
        (self.tmpdir / "data/cmd_config.json").write_text(
            json.dumps(config, ensure_ascii=False),
            encoding="utf-8",
        )

    def _mock_check_output(self, *, mounts=None, logs="INFO startup complete\n"):
        default_mounts = mounts or [
            {"Source": str(self.tmpdir / "data"), "Destination": "/AstrBot/data"},
            {"Source": str(self.tmpdir / "api_ops_plugin"), "Destination": "/AstrBot/data/plugins/astrbot_plugin_api_ops"},
        ]
        inspect_payload = [
            {
                "Id": "1234567890abcdef1234",
                "Image": "sha256:f7acb5ef",
                "State": {"Running": True, "OOMKilled": False, "Health": {"Status": "healthy"}},
                "HostConfig": {"Memory": 1073741824},
                "NetworkSettings": {"Networks": {"wechat-selkies_default": {}}},
                "Mounts": default_mounts,
            }
        ]

        def runner(cmd, **kwargs):
            if cmd[:2] == ["docker", "inspect"]:
                return json.dumps(inspect_payload)
            if cmd[:2] == ["docker", "logs"]:
                return logs
            raise AssertionError(f"Unexpected command: {cmd!r}")

        return runner

    def _mock_status(self, root_url: str):
        def fn(url: str) -> int:
            if url.endswith("/tools"):
                return 401
            if url == "https://desktop.example.com/":
                return 401
            if url == f"{root_url}/":
                return 200
            if url in ("https://bot.example.com/", "https://other-bot.example.com/"):
                return 200
            return 404

        return fn

    def test_activate_creates_personas_and_splits_permissions(self) -> None:
        import activate

        state = _MockDashboardState(conflict_on_create=False)
        server, root_url = _start_mock_dashboard(state)
        self.addCleanup(_close_server, server)

        receipt = activate.activate(root=self.tmpdir, base_url=f"{root_url}/api/v1")

        self.assertEqual(receipt["persona"], "微信管家")
        self.assertEqual(receipt["persona_action"], "created")
        self.assertEqual(receipt["public_persona"], "微信助手")
        self.assertEqual(receipt["public_persona_action"], "created")
        self.assertEqual(receipt["public_tools"], ["api_ops_public_status"])
        self.assertEqual(receipt["default_persona_tools"], [])
        self.assertEqual(receipt["model_status"], "available")

        created_ids = [p["persona_id"] for p in state.created_personas]
        self.assertEqual(created_ids, ["微信管家", "微信助手"])
        self.assertEqual(len(state.updated_personas), 1)
        self.assertEqual(state.updated_personas[0]["persona_id"], "default")
        self.assertEqual(state.updated_personas[0]["tools"], [])

        perm_map = dict(state.permission_patches)
        self.assertEqual(len(perm_map), 20)
        for tool in (*EXPECTED_DESKTOP_TOOLS, *EXPECTED_ADMIN_API_TOOLS):
            self.assertEqual(perm_map[tool], "admin")
        self.assertEqual(perm_map["api_ops_public_status"], "member")

        saved_receipt = json.loads((self.tmpdir / "evidence/activation.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_receipt, receipt)

    def test_activate_update_fallback_on_409(self) -> None:
        import activate

        state = _MockDashboardState(conflict_on_create=True)
        server, root_url = _start_mock_dashboard(state)
        self.addCleanup(_close_server, server)

        receipt = activate.activate(root=self.tmpdir, base_url=f"{root_url}/api/v1")
        self.assertEqual(receipt["persona_action"], "updated")
        self.assertEqual(receipt["public_persona_action"], "updated")
        updated_ids = [p["persona_id"] for p in state.updated_personas]
        self.assertEqual(updated_ids, ["微信管家", "微信助手", "default"])

    def test_activate_fails_closed_on_tampered_public_persona(self) -> None:
        import activate

        tampered = json.loads((self.tmpdir / "persona_public.json").read_text(encoding="utf-8"))
        tampered["tools"] = ["api_ops_public_status", "wechat_agent"]
        (self.tmpdir / "persona_public.json").write_text(json.dumps(tampered), encoding="utf-8")

        with self.assertRaises(ValueError):
            activate.activate(
                root=self.tmpdir,
                login_fn=lambda: "unused",
                request_fn=lambda *a, **kw: self.fail("must fail before network calls"),
                write_receipt=False,
            )

    def test_verify_platform_and_legacy_modes(self) -> None:
        import verify

        state = _MockDashboardState()
        server, root_url = _start_mock_dashboard(state)
        self.addCleanup(_close_server, server)

        # Platform mode (including default when WECHAT_ADAPTER_MODE is unset)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WECHAT_ADAPTER_MODE", None)
            receipt_platform = verify.verify(
                root=self.tmpdir,
                base_url=f"{root_url}/api/v1",
                snapshot_fn=lambda: self.before_snapshot,
                status_fn=self._mock_status(root_url),
                check_output_fn=self._mock_check_output(),
                http_urls=[
                    f"{root_url}/",
                    "https://bot.example.com/",
                    "https://other-bot.example.com/",
                    "https://desktop.example.com/",
                ],
            )
        self.assertEqual(receipt_platform["adapter_mode"], "platform")
        self.assertEqual(receipt_platform["new_platforms"], ["wechat_desktop"])
        self.assertEqual(receipt_platform["public_persona"], "微信助手")
        self.assertEqual(receipt_platform["public_tools"], ["api_ops_public_status"])
        self.assertEqual(len(receipt_platform["admin_tools"]), 19)
        self.assertIn("api_ops_plugin/main.py", receipt_platform["source_sha256"])
        self.assertIn("bridge_plugin/main.py", receipt_platform["source_sha256"])
        self.assertIn("provider_plugin/main.py", receipt_platform["source_sha256"])
        for key in receipt_platform["source_sha256"]:
            self.assertNotIn("__pycache__", key)
            self.assertNotIn(".pyc", key)
            self.assertNotIn(".hidden", key)

        expected_sha = hashlib.sha256((self.tmpdir / "api_ops_plugin/main.py").read_bytes()).hexdigest()
        self.assertEqual(receipt_platform["source_sha256"]["api_ops_plugin/main.py"], expected_sha)

        # Legacy mode
        self._write_cmd_config(platform=[])
        receipt_legacy = verify.verify(
            root=self.tmpdir,
            base_url=f"{root_url}/api/v1",
            adapter_mode="LEGACY",
            snapshot_fn=lambda: self.before_snapshot,
            status_fn=self._mock_status(root_url),
            check_output_fn=self._mock_check_output(),
            http_urls=[
                f"{root_url}/",
                "https://bot.example.com/",
                "https://other-bot.example.com/",
                "https://desktop.example.com/",
            ],
        )
        self.assertEqual(receipt_legacy["adapter_mode"], "legacy")
        self.assertEqual(receipt_legacy["new_platforms"], [])

    def test_verify_fail_closed_cases(self) -> None:
        import verify

        state = _MockDashboardState()
        server, root_url = _start_mock_dashboard(state)
        self.addCleanup(_close_server, server)

        common_kwargs = {
            "root": self.tmpdir,
            "base_url": f"{root_url}/api/v1",
            "snapshot_fn": lambda: self.before_snapshot,
            "status_fn": self._mock_status(root_url),
            "check_output_fn": self._mock_check_output(),
            "http_urls": [
                f"{root_url}/",
                "https://bot.example.com/",
                "https://other-bot.example.com/",
                "https://desktop.example.com/",
            ],
            "write_receipt": False,
        }

        # 1. Invalid WECHAT_ADAPTER_MODE
        with self.assertRaises(ValueError):
            verify.verify(**common_kwargs, adapter_mode="invalid")

        # 2. Platform mode with empty platform list
        self._write_cmd_config(platform=[])
        with self.assertRaises(AssertionError):
            verify.verify(**common_kwargs, adapter_mode="platform")

        # 3. Platform mode with unexpected non-wechat IM platform
        self._write_cmd_config(
            platform=[
                {"id": "wechat_desktop", "type": "wechat_desktop", "enable": True},
                {"id": "qq", "type": "aiocqhttp", "enable": True},
            ]
        )
        with self.assertRaises(AssertionError):
            verify.verify(**common_kwargs, adapter_mode="platform")

        # Restore valid platform config
        self._write_cmd_config(platform=[{"id": "wechat_desktop", "type": "wechat_desktop", "enable": True}])

        # 4. Legacy mode with platform configured
        with self.assertRaises(AssertionError):
            verify.verify(**common_kwargs, adapter_mode="legacy")

        # 5. Wrong permission on api_ops_public_status (admin instead of member)
        state.tools[-1]["permission"] = "admin"
        with self.assertRaises(AssertionError):
            verify.verify(**common_kwargs, adapter_mode="platform")
        state.tools[-1]["permission"] = "member"

        # 6. Wrong permission on admin tool (member instead of admin)
        state.tools[0]["permission"] = "member"
        with self.assertRaises(AssertionError):
            verify.verify(**common_kwargs, adapter_mode="platform")
        state.tools[0]["permission"] = "admin"

        # 7. Tampered persona_public.json
        (self.tmpdir / "persona_public.json").write_text(
            json.dumps(
                {
                    "persona_id": "微信助手",
                    "system_prompt": "ok",
                    "begin_dialogs": [],
                    "tools": ["api_ops_public_status", "wechat_agent"],
                    "skills": [],
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(AssertionError):
            verify.verify(**common_kwargs, adapter_mode="platform")
        shutil.copy2(REPO_ROOT / "persona_public.json", self.tmpdir / "persona_public.json")

        # 8. Original container/config snapshot drift (before != snapshot())
        drifted = json.loads(json.dumps(self.before_snapshot))
        drifted["original_hashes"]["/opt/astrbot/data/cmd_config.json"] = "changed"
        with self.assertRaises(AssertionError):
            verify.verify(
                **{**common_kwargs, "snapshot_fn": lambda: drifted},
                adapter_mode="platform",
            )

        # 9. Forbidden mount to original /opt/astrbot/data or docker.sock
        with self.assertRaises(AssertionError):
            verify.verify(
                **{
                    **common_kwargs,
                    "check_output_fn": self._mock_check_output(
                        mounts=[{"Source": "/opt/astrbot/data", "Destination": "/mnt/orig"}]
                    ),
                },
                adapter_mode="platform",
            )
        with self.assertRaises(AssertionError):
            verify.verify(
                **{
                    **common_kwargs,
                    "check_output_fn": self._mock_check_output(
                        mounts=[{"Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock"}]
                    ),
                },
                adapter_mode="platform",
            )

        # 10. Disabled wechat_desktop in platform mode
        self._write_cmd_config(platform=[{"id": "wechat_desktop", "type": "wechat_desktop", "enable": False}])
        with self.assertRaises(AssertionError):
            verify.verify(**common_kwargs, adapter_mode="platform")
        self._write_cmd_config(platform=[{"id": "wechat_desktop", "type": "wechat_desktop", "enable": True}])

        # 11. Runtime error in container logs
        with self.assertRaises(AssertionError):
            verify.verify(
                **{
                    **common_kwargs,
                    "check_output_fn": self._mock_check_output(logs="2026-12-01 [ERROR] crash\n"),
                },
                adapter_mode="platform",
            )

    def test_tool_constants_match_api_ops_security(self) -> None:
        import activate
        from api_ops_plugin import security

        self.assertEqual(set(activate.DESKTOP_TOOLS), set(security.DESKTOP_TOOLS))
        self.assertEqual(set(activate.ADMIN_API_TOOLS), set(security.ADMIN_API_TOOLS))
        self.assertEqual(set(activate.PUBLIC_API_TOOLS), set(security.PUBLIC_API_TOOLS))

    def test_activate_fails_closed_on_malformed_admin_persona_without_http(self) -> None:
        import activate

        base_persona = json.loads((REPO_ROOT / "persona.json").read_text(encoding="utf-8"))
        malformed_cases = [
            {**base_persona, "tools": None},
            {**base_persona, "tools": ["wechat_agent", 123]},
            {**base_persona, "tools": ["   "]},
            {**base_persona, "system_prompt": 123},
            {**base_persona, "system_prompt": "   "},
            {**base_persona, "persona_id": "wrong"},
            {**base_persona, "skills": None},
            {**base_persona, "begin_dialogs": {}},
        ]

        for payload in malformed_cases:
            (self.tmpdir / "persona.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )
            calls: list[str] = []

            def fail_login() -> str:
                calls.append("login")
                raise AssertionError("login must not be called for malformed persona.json")

            def fail_request(path, data=None, method=None, token=None):
                calls.append(f"{method or 'POST'} {path}")
                raise AssertionError(f"HTTP request {path} must not be called for malformed persona.json")

            with self.assertRaises(ValueError):
                activate.activate(
                    root=self.tmpdir,
                    login_fn=fail_login,
                    request_fn=fail_request,
                    write_receipt=False,
                )
            self.assertEqual(calls, [])

    def test_public_persona_validators_reject_empty_duplicate_tools_and_non_string_prompt(self) -> None:
        import activate
        import verify

        base_public = json.loads((REPO_ROOT / "persona_public.json").read_text(encoding="utf-8"))
        invalid_cases = [
            {**base_public, "tools": []},
            {**base_public, "tools": ["api_ops_public_status", "api_ops_public_status"]},
            {**base_public, "tools": ["api_ops_public_status", "wechat_agent"]},
            {**base_public, "system_prompt": 123},
            {**base_public, "system_prompt": True},
            {**base_public, "system_prompt": "   "},
        ]

        for payload in invalid_cases:
            with self.assertRaises(ValueError):
                activate.validate_public_persona(payload)
            with self.assertRaises(AssertionError):
                verify.verify_public_persona(payload)

    def test_verify_tools_rejects_unlisted_scoped_tools_and_allows_unrelated_builtins(self) -> None:
        import verify

        persona = json.loads((REPO_ROOT / "persona.json").read_text(encoding="utf-8"))
        persona_public = json.loads((REPO_ROOT / "persona_public.json").read_text(encoding="utf-8"))
        base_tools = [
            {"name": name, "active": True, "permission": "admin"}
            for name in (*EXPECTED_DESKTOP_TOOLS, *EXPECTED_ADMIN_API_TOOLS)
        ] + [{"name": "api_ops_public_status", "active": True, "permission": "member"}]

        # Unrelated AstrBot built-in tool must be allowed.
        selected, expected_admin, expected_member = verify.verify_tools(
            [*base_tools, {"name": "web_search", "active": True, "permission": "member"}],
            persona,
            persona_public,
        )
        self.assertEqual(len(selected), 20)
        self.assertEqual(len(expected_admin), 19)
        self.assertEqual(expected_member, ["api_ops_public_status"])

        # Unlisted api_ops_* or wechat_* tools must fail closed even when active/member.
        for rogue_name in ("api_ops_rogue_extra", "wechat_rogue"):
            with self.assertRaises(AssertionError):
                verify.verify_tools(
                    [*base_tools, {"name": rogue_name, "active": True, "permission": "member"}],
                    persona,
                    persona_public,
                )
            with self.assertRaises(AssertionError):
                verify.verify_tools(
                    [*base_tools, {"name": rogue_name, "active": True, "permission": "admin"}],
                    persona,
                    persona_public,
                )

        # Malformed admin persona.json tools must fail cleanly with AssertionError.
        for bad_tools in (None, ["wechat_agent", 123], ["  "]):
            with self.assertRaises(AssertionError):
                verify.verify_tools(base_tools, {**persona, "tools": bad_tools}, persona_public)

    def test_verify_status_and_upsert_http_error_emit_zero_resource_warnings(self) -> None:
        import gc
        import urllib.error
        import warnings
        import activate
        import verify

        state = _MockDashboardState(conflict_on_create=False)
        server, root_url = _start_mock_dashboard(state)
        self.addCleanup(_close_server, server)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            code_401 = verify.status(f"{root_url}/api/v1/tools")
            code_404 = verify.status(f"{root_url}/nonexistent")
            with self.assertRaises(urllib.error.HTTPError):
                activate.upsert_persona(
                    {"persona_id": "微信管家"},
                    token="bad-token",
                    base_url=f"{root_url}/api/v1",
                )
            gc.collect()

        self.assertEqual(code_401, 401)
        self.assertEqual(code_404, 404)
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])


if __name__ == "__main__":
    unittest.main()
