"""Opaque-box E2E tests for Feature F13 (Module D: persona_public.json,
compose.yaml, activate.py, and verify.py).

Tiers 1 & 2 (12 tests: 6 Tier 1 + 6 Tier 2).
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
from typing import Any
import unittest
import urllib.error

import yaml

from tests_e2e.harness import (
    ConfigSandbox,
    DashboardMockState,
    REPO_ROOT,
    SyncDashboardMockServer,
    astrbot_runtime_stub,
    temp_environ,
)


def _import_module_d() -> tuple[Any, Any]:
    """Import activate & verify while restoring any umask side effect from prepare.py."""
    old_umask = os.umask(0)
    os.umask(old_umask)
    try:
        import activate  # type: ignore[import-not-found]
        import verify  # type: ignore[import-not-found]
    finally:
        os.umask(old_umask)
    return activate, verify


def _all_expected_tool_records(
    activate_mod: Any,
    *,
    admin_perm: str = "member",
    member_perm: str = "member",
) -> list[dict[str, Any]]:
    records = [
        {"name": name, "active": True, "permission": admin_perm}
        for name in (*activate_mod.DESKTOP_TOOLS, *activate_mod.ADMIN_API_TOOLS)
    ]
    records.extend(
        {"name": name, "active": True, "permission": member_perm}
        for name in activate_mod.PUBLIC_API_TOOLS
    )
    return records


def _copy_source_tree(dst_root: Path, dirname: str) -> None:
    src = REPO_ROOT / dirname
    dst = dst_root / dirname
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", "tests"),
    )


def _stage_module_d_root(
    sandbox: ConfigSandbox,
    *,
    adapter_mode: str = "platform",
    with_verification_session: bool = False,
    include_source_dirs: bool = True,
) -> Path:
    root = sandbox.root
    (root / "secrets").mkdir(parents=True, exist_ok=True)
    (root / "secrets" / "dashboard.json").write_text(
        json.dumps({"username": "wechatadmin", "password": "secret-pass"}),
        encoding="utf-8",
    )
    shutil.copy2(REPO_ROOT / "persona.json", root / "persona.json")
    shutil.copy2(REPO_ROOT / "persona_public.json", root / "persona_public.json")

    (root / "data").mkdir(parents=True, exist_ok=True)
    platforms = (
        [{"id": "wechat_desktop", "type": "wechat_desktop", "enable": True}]
        if adapter_mode == "platform"
        else []
    )
    cmd_config = {
        "platform": platforms,
        "provider_settings": {"computer_use_runtime": "none"},
        "agent_runner": {"config": {"persona": {"persona_id": "微信管家"}, "model": {"provider_id": "example-model"}}},
        "admins_id": ["astrbot", "wechatadmin"],
    }
    (root / "data" / "cmd_config.json").write_text(
        json.dumps(cmd_config, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    evidence = root / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    baseline_snapshot = {
        "containers": {
            "astrbot": {"id": "orig_astrbot_111111111111"},
            "napcat": {"id": "orig_napcat_222222222222"},
        },
        "original_hashes": {"/opt/astrbot/data/cmd_config.json": "sha256-orig"},
    }
    (evidence / "before.json").write_text(
        json.dumps(baseline_snapshot, ensure_ascii=False),
        encoding="utf-8",
    )

    if with_verification_session:
        (evidence / "verification-session.json").write_text(
            json.dumps({"data": {"session_id": "sess-001"}}),
            encoding="utf-8",
        )

    if include_source_dirs:
        for dirname in ("bridge_plugin", "provider_plugin", "api_ops_plugin"):
            _copy_source_tree(root, dirname)

    return root


def _make_check_output_stub(root: Path, *, logs: str = "INFO astrbot-wechat healthy\n"):
    def _check_output(cmd: list[str], **kwargs: Any) -> str:
        del kwargs
        if cmd[:2] == ["docker", "inspect"]:
            return json.dumps(
                [
                    {
                        "Id": "wechat_container_abcdef123456",
                        "Image": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
                        "State": {
                            "Running": True,
                            "OOMKilled": False,
                            "Health": {"Status": "healthy"},
                        },
                        "HostConfig": {"Memory": 1073741824},
                        "NetworkSettings": {"Networks": {"wechat-selkies_default": {}}},
                        "Mounts": [
                            {"Source": str(root / "data")},
                            {"Source": str(root / "api_ops_plugin")},
                            {"Source": str(root / "secrets" / "api-ops.json")},
                        ],
                    }
                ]
            )
        if cmd[:2] == ["docker", "logs"]:
            return logs
        raise AssertionError(f"Unexpected subprocess command: {cmd!r}")

    return _check_output


def _audit_compose_manifest(doc: Any) -> list[str]:
    """Validate compose.yaml security/mount/env invariants and return any violations."""
    violations: list[str] = []
    if not isinstance(doc, dict):
        return ["top-level YAML must be a mapping"]
    services = doc.get("services")
    if not isinstance(services, dict) or "astrbot-wechat" not in services:
        return ["missing services.astrbot-wechat"]
    svc = services["astrbot-wechat"]

    ports = svc.get("ports") or []
    for port in ports:
        if not str(port).startswith("127.0.0.1:"):
            violations.append(f"non-loopback port bind: {port!r}")

    volumes = [str(v) for v in (svc.get("volumes") or [])]
    required_ro = (
        "./bridge_plugin:/AstrBot/data/plugins/astrbot_plugin_wechat_desktop:ro",
        "./provider_plugin:/AstrBot/data/plugins/xiaoye_stream_only_provider:ro",
        "./api_ops_plugin:/AstrBot/data/plugins/astrbot_plugin_api_ops:ro",
        "./persona_public.json:/AstrBot/persona_public.json:ro",
        "./secrets/wechat.env:/run/secrets/wechat_web_credentials:ro",
        "./secrets/agent-mcp-token:/run/secrets/agent-mcp-token:ro",
        "./secrets/api-ops.json:/run/secrets/api_ops.json:ro",
    )
    for expected in required_ro:
        if expected not in volumes:
            violations.append(f"missing read-only mount: {expected}")
    for vol in volumes:
        if any(bad in vol for bad in ("/opt/astrbot", "/opt/napcat", "docker.sock")):
            violations.append(f"forbidden mount reference: {vol}")

    env = svc.get("environment") or {}
    if env.get("WECHAT_ADAPTER_MODE") != "${WECHAT_ADAPTER_MODE:-platform}":
        violations.append(f"unexpected WECHAT_ADAPTER_MODE: {env.get('WECHAT_ADAPTER_MODE')!r}")
    if env.get("API_OPS_SECRET_FILE") != "/run/secrets/api_ops.json":
        violations.append(f"unexpected API_OPS_SECRET_FILE: {env.get('API_OPS_SECRET_FILE')!r}")
    if env.get("API_OPS_PUBLIC_PERSONA_FILE") != "/AstrBot/persona_public.json":
        violations.append(
            f"unexpected API_OPS_PUBLIC_PERSONA_FILE: {env.get('API_OPS_PUBLIC_PERSONA_FILE')!r}"
        )

    if svc.get("cap_drop") != ["ALL"]:
        violations.append(f"unexpected cap_drop: {svc.get('cap_drop')!r}")
    if svc.get("security_opt") != ["no-new-privileges:true"]:
        violations.append(f"unexpected security_opt: {svc.get('security_opt')!r}")
    return violations


# ---------------------------------------------------------------------------
# Tier 1 — Happy Path (6 tests)
# ---------------------------------------------------------------------------


class TestModuleDF13ConfigTier1(unittest.TestCase):
    """Tier 1 opaque-box happy-path tests for Module D (F13)."""

    def setUp(self) -> None:
        self.sandbox = ConfigSandbox()
        self.addCleanup(self.sandbox.cleanup)
        old_umask = os.umask(0)
        os.umask(old_umask)
        self.addCleanup(os.umask, old_umask)
        self.activate_mod, self.verify_mod = _import_module_d()

    def test_f13_t1_01_persona_public_and_admin_schema_contracts(self) -> None:
        persona_public = json.loads((REPO_ROOT / "persona_public.json").read_text(encoding="utf-8"))
        persona_admin = json.loads((REPO_ROOT / "persona.json").read_text(encoding="utf-8"))

        self.activate_mod.validate_public_persona(persona_public)
        self.verify_mod.verify_public_persona(persona_public)
        self.activate_mod.validate_admin_persona(persona_admin)

        self.assertEqual(persona_public["persona_id"], "微信助手")
        self.assertEqual(persona_public["tools"], ["api_ops_public_status"])
        self.assertEqual(persona_public["skills"], [])
        self.assertEqual(persona_public["begin_dialogs"], [])
        self.assertIn("不可信外部输入", persona_public["system_prompt"])

        admin_tools = persona_admin["tools"]
        self.assertEqual(len(admin_tools), 20)
        self.assertEqual(len(set(admin_tools)), 20)

        with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
            from api_ops_plugin import security as sec_mod

            self.assertEqual(set(self.activate_mod.DESKTOP_TOOLS), set(sec_mod.DESKTOP_TOOLS))
            self.assertEqual(set(self.activate_mod.ADMIN_API_TOOLS), set(sec_mod.ADMIN_API_TOOLS))
            self.assertEqual(set(self.activate_mod.PUBLIC_API_TOOLS), set(sec_mod.PUBLIC_API_TOOLS))
            self.assertEqual(
                set(admin_tools),
                set(sec_mod.DESKTOP_TOOLS) | set(sec_mod.ADMIN_API_TOOLS) | set(sec_mod.PUBLIC_API_TOOLS),
            )

    def test_f13_t1_02_compose_yaml_ro_mounts_env_vars_and_security(self) -> None:
        compose_text = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
        doc = yaml.safe_load(compose_text)
        violations = _audit_compose_manifest(doc)
        self.assertEqual(violations, [])

        svc = doc["services"]["astrbot-wechat"]
        self.assertEqual(svc["container_name"], "astrbot-wechat")
        self.assertEqual(svc["pull_policy"], "missing")
        self.assertEqual(svc["networks"], ["wechat-desktop"])
        self.assertEqual(doc["networks"]["wechat-desktop"]["name"], "${WECHAT_NETWORK:-wechat-selkies_default}")
        self.assertTrue(doc["networks"]["wechat-desktop"]["external"])

    def test_f13_t1_03_activate_against_sync_dashboard_mock_creates_personas_and_permissions(self) -> None:
        root = _stage_module_d_root(self.sandbox, adapter_mode="platform")
        state = DashboardMockState(
            username="wechatadmin",
            password="secret-pass",
            token="mock-dash-token",
            tools=_all_expected_tool_records(self.activate_mod, admin_perm="member", member_perm="admin"),
            providers={"example-model": {"model": "example-model", "status": "available"}},
        )
        with SyncDashboardMockServer(state) as server:
            receipt = self.activate_mod.activate(root=root, base_url=server.api_base)

        self.assertEqual(receipt["persona"], "微信管家")
        self.assertEqual(receipt["persona_action"], "created")
        self.assertEqual(receipt["public_persona"], "微信助手")
        self.assertEqual(receipt["public_persona_action"], "created")
        self.assertEqual(receipt["default_persona_tools"], [])
        self.assertEqual(receipt["model_status"], "available")

        self.assertIn("微信管家", state.personas)
        self.assertIn("微信助手", state.personas)
        self.assertIn("default", state.personas)
        self.assertEqual(state.personas["default"]["tools"], [])

        by_name = {item["name"]: item for item in state.tools}
        for name in (*self.activate_mod.DESKTOP_TOOLS, *self.activate_mod.ADMIN_API_TOOLS):
            self.assertEqual(by_name[name]["permission"], "admin")
        self.assertEqual(by_name["api_ops_public_status"]["permission"], "member")

        written = json.loads((root / "evidence" / "activation.json").read_text(encoding="utf-8"))
        self.assertEqual(written, receipt)

    def test_f13_t1_04_activate_upsert_409_fallback_updates_existing_personas(self) -> None:
        root = _stage_module_d_root(self.sandbox, adapter_mode="platform")
        state = DashboardMockState(
            username="wechatadmin",
            password="secret-pass",
            token="mock-dash-token",
            personas={
                "微信管家": {"persona_id": "微信管家", "system_prompt": "stale-admin", "tools": []},
                "微信助手": {"persona_id": "微信助手", "system_prompt": "stale-public", "tools": []},
            },
            tools=_all_expected_tool_records(self.activate_mod),
            providers={"example-model": {"model": "example-model", "status": "available"}},
        )
        with SyncDashboardMockServer(state) as server:
            receipt = self.activate_mod.activate(root=root, base_url=server.api_base, write_receipt=False)

        self.assertEqual(receipt["persona_action"], "updated")
        self.assertEqual(receipt["public_persona_action"], "updated")
        self.assertEqual(len(state.personas["微信管家"]["tools"]), 20)
        self.assertEqual(state.personas["微信助手"]["tools"], ["api_ops_public_status"])
        self.assertFalse((root / "evidence" / "activation.json").exists())

    def test_f13_t1_05_verify_platform_mode_sha256_manifest_and_immutability(self) -> None:
        root = _stage_module_d_root(self.sandbox, adapter_mode="platform")
        tools = _all_expected_tool_records(self.activate_mod)
        tools.append({"name": "web_search", "active": True, "permission": "member"})
        state = DashboardMockState(
            username="wechatadmin",
            password="secret-pass",
            token="mock-dash-token",
            tools=tools,
            providers={"example-model": {"model": "example-model", "status": "available"}},
        )
        baseline = json.loads((root / "evidence" / "before.json").read_text(encoding="utf-8"))
        probe_urls = [
            "http://127.0.0.1:6186/",
            "https://bot.example.com/",
            "https://other-bot.example.com/",
            "https://desktop.example.com/",
        ]

        with SyncDashboardMockServer(state) as server:
            self.activate_mod.activate(root=root, base_url=server.api_base)

            def _status_fn(url: str) -> int:
                if url == f"{server.api_base}/tools":
                    return self.verify_mod.status(url)
                if url == probe_urls[3]:
                    return 401
                return 200

            receipt = self.verify_mod.verify(
                root=root,
                base_url=server.api_base,
                adapter_mode="platform",
                snapshot_fn=lambda: copy.deepcopy(baseline),
                status_fn=_status_fn,
                check_output_fn=_make_check_output_stub(root),
                original_data_dir=str(self.sandbox.root / "orig_astrbot_data"),
                http_urls=probe_urls,
            )

        self.assertEqual(receipt["adapter_mode"], "platform")
        self.assertTrue(receipt["original_containers_and_configs_unchanged"])
        self.assertEqual(receipt["new_platforms"], ["wechat_desktop"])
        self.assertEqual(receipt["public_persona"], "微信助手")
        self.assertEqual(receipt["public_tools"], ["api_ops_public_status"])
        self.assertEqual(len(receipt["admin_tools"]), 19)
        self.assertEqual(receipt["unauthenticated_tools_status"], 401)
        self.assertIsNone(receipt["chat_acceptance"])
        self.assertIn("api_ops_plugin/main.py", receipt["source_sha256"])
        self.assertIn("bridge_plugin/wechat_platform_adapter.py", receipt["source_sha256"])
        self.assertIn("provider_plugin/main.py", receipt["source_sha256"])
        self.assertTrue((root / "evidence" / "verification.json").is_file())

    def test_f13_t1_06_verify_legacy_mode_and_chat_acceptance_session(self) -> None:
        root = _stage_module_d_root(
            self.sandbox,
            adapter_mode="legacy",
            with_verification_session=True,
        )
        state = DashboardMockState(
            username="wechatadmin",
            password="secret-pass",
            token="mock-dash-token",
            tools=_all_expected_tool_records(self.activate_mod),
            providers={"example-model": {"model": "example-model", "status": "available"}},
            chat_sessions={
                "sess-001": {
                    "is_running": False,
                    "history": [
                        {"role": "user", "content": "看下微信"},
                        {"role": "assistant", "content": json.dumps([{"type": "image", "url": "x"}])},
                        {"role": "user", "content": "收到"},
                    ],
                }
            },
        )
        baseline = json.loads((root / "evidence" / "before.json").read_text(encoding="utf-8"))
        probe_urls = ["http://a", "http://b", "http://c", "http://d"]

        with SyncDashboardMockServer(state) as server:
            self.activate_mod.activate(root=root, base_url=server.api_base)
            with temp_environ(WECHAT_ADAPTER_MODE="legacy"):
                receipt = self.verify_mod.verify(
                    root=root,
                    base_url=server.api_base,
                    snapshot_fn=lambda: copy.deepcopy(baseline),
                    status_fn=lambda u: 401 if u in (probe_urls[3], f"{server.api_base}/tools") else 200,
                    check_output_fn=_make_check_output_stub(root),
                    original_data_dir=str(self.sandbox.root / "orig_astrbot_data"),
                    http_urls=probe_urls,
                )

        self.assertEqual(receipt["adapter_mode"], "legacy")
        self.assertEqual(receipt["new_platforms"], [])
        self.assertIsNotNone(receipt["chat_acceptance"])
        self.assertEqual(receipt["chat_acceptance"]["stored_messages"], 3)
        self.assertTrue(receipt["chat_acceptance"]["image_stored"])
        self.assertFalse(receipt["chat_acceptance"]["running"])


# ---------------------------------------------------------------------------
# Tier 2 — Boundary, Negative & Corner Cases (6 tests)
# ---------------------------------------------------------------------------


class TestModuleDF13ConfigTier2(unittest.TestCase):
    """Tier 2 negative & boundary tests for Module D (F13)."""

    def setUp(self) -> None:
        self.sandbox = ConfigSandbox()
        self.addCleanup(self.sandbox.cleanup)
        old_umask = os.umask(0)
        os.umask(old_umask)
        self.addCleanup(os.umask, old_umask)
        self.activate_mod, self.verify_mod = _import_module_d()

    def test_f13_t2_01_verify_fails_when_original_snapshot_mutated(self) -> None:
        root = _stage_module_d_root(self.sandbox, adapter_mode="platform")
        mutated = json.loads((root / "evidence" / "before.json").read_text(encoding="utf-8"))
        mutated["original_hashes"]["/opt/astrbot/data/cmd_config.json"] = "sha256-tampered"

        with self.assertRaises(AssertionError) as ctx:
            self.verify_mod.verify(
                root=root,
                base_url="http://127.0.0.1:1/api/v1",
                adapter_mode="platform",
                snapshot_fn=lambda: mutated,
            )
        self.assertIn("original container or configuration changed", str(ctx.exception))

    def test_f13_t2_02_verify_fails_when_api_ops_plugin_source_hash_mismatches_or_dir_missing(self) -> None:
        root = _stage_module_d_root(self.sandbox, adapter_mode="platform")
        before_hashes = self.verify_mod.compute_source_hashes(root)

        # Hidden / pycache files must be ignored while real edits change SHA-256.
        cache_dir = root / "api_ops_plugin" / "__pycache__"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "main.cpython-314.pyc").write_bytes(b"pyc-ignored")
        (root / "api_ops_plugin" / ".hidden_note").write_text("ignored", encoding="utf-8")
        self.assertEqual(self.verify_mod.compute_source_hashes(root), before_hashes)

        main_py = root / "api_ops_plugin" / "main.py"
        main_py.write_text(main_py.read_text(encoding="utf-8") + "\n# mutated\n", encoding="utf-8")
        after_hashes = self.verify_mod.compute_source_hashes(root)
        self.assertNotEqual(
            before_hashes["api_ops_plugin/main.py"],
            after_hashes["api_ops_plugin/main.py"],
        )

        shutil.rmtree(root / "api_ops_plugin")
        with self.assertRaises(FileNotFoundError):
            self.verify_mod.compute_source_hashes(root)

    def test_f13_t2_03_verify_platform_config_rejects_invalid_modes_and_mismatched_platforms(self) -> None:
        with self.assertRaises(ValueError):
            self.verify_mod.parse_adapter_mode("hybrid")
        with self.assertRaises(ValueError):
            self.verify_mod.parse_adapter_mode("")
        with self.assertRaises(ValueError):
            self.verify_mod.parse_adapter_mode(123)

        self.assertEqual(self.verify_mod.parse_adapter_mode(None), "platform")
        self.assertEqual(self.verify_mod.parse_adapter_mode("LEGACY"), "legacy")

        with self.assertRaises(AssertionError):
            self.verify_mod.verify_platform_config(
                {"platform": [{"id": "wechat_desktop", "type": "wechat_desktop", "enable": True}]},
                "legacy",
            )
        with self.assertRaises(AssertionError):
            self.verify_mod.verify_platform_config({"platform": []}, "platform")
        with self.assertRaises(AssertionError):
            self.verify_mod.verify_platform_config(
                {"platform": [{"id": "wechat_desktop", "type": "wechat_desktop", "enable": False}]},
                "platform",
            )
        with self.assertRaises(AssertionError):
            self.verify_mod.verify_platform_config(
                {"platform": [{"id": "napcat", "type": "napcat", "enable": True}]},
                "platform",
            )

    def test_f13_t2_04_activate_and_verify_fail_on_tampered_personas_or_default_tools(self) -> None:
        base_public = json.loads((REPO_ROOT / "persona_public.json").read_text(encoding="utf-8"))
        base_admin = json.loads((REPO_ROOT / "persona.json").read_text(encoding="utf-8"))

        bad_cases = [
            {**base_public, "tools": ["api_ops_public_status", "wechat_action"]},
            {**base_public, "tools": []},
            {**base_public, "skills": ["shell"]},
            {**base_public, "begin_dialogs": ["hi"]},
            {**base_public, "persona_id": "微信管家"},
            {**base_public, "system_prompt": "   "},
        ]
        for bad in bad_cases:
            with self.assertRaises(ValueError):
                self.activate_mod.validate_public_persona(bad)
            with self.assertRaises(AssertionError):
                self.verify_mod.verify_public_persona(bad)

        # Pre-login fail-closed: tampered persona_public.json prevents login/HTTP calls.
        root = _stage_module_d_root(self.sandbox, adapter_mode="platform")
        (root / "persona_public.json").write_text(json.dumps(bad_cases[0]), encoding="utf-8")
        login_calls = 0

        def _should_not_login() -> str:
            nonlocal login_calls
            login_calls += 1
            return "tok"

        with self.assertRaises(ValueError):
            self.activate_mod.activate(
                root=root,
                base_url="http://127.0.0.1:1/api/v1",
                login_fn=_should_not_login,
            )
        self.assertEqual(login_calls, 0)

        # verify_tools rejects unlisted wechat_*/api_ops_* tools and wrong permission.
        rogue_tools = _all_expected_tool_records(self.activate_mod, admin_perm="admin", member_perm="member")
        rogue_tools.append({"name": "api_ops_raw_api", "active": True, "permission": "admin"})
        with self.assertRaises(AssertionError):
            self.verify_mod.verify_tools(rogue_tools, base_admin, base_public)

        bad_perm_tools = _all_expected_tool_records(self.activate_mod, admin_perm="member", member_perm="member")
        with self.assertRaises(AssertionError):
            self.verify_mod.verify_tools(bad_perm_tools, base_admin, base_public)

    def test_f13_t2_05_activate_raises_on_auth_or_permission_patch_failure(self) -> None:
        root = _stage_module_d_root(self.sandbox, adapter_mode="platform")
        # 1. Wrong dashboard password -> 401 HTTPError before persona creation.
        state_bad_auth = DashboardMockState(
            username="wechatadmin",
            password="different-password",
            tools=_all_expected_tool_records(self.activate_mod),
        )
        with SyncDashboardMockServer(state_bad_auth) as server:
            with self.assertRaises(urllib.error.HTTPError) as auth_err:
                self.activate_mod.activate(root=root, base_url=server.api_base, write_receipt=False)
        self.assertEqual(auth_err.exception.code, 401)
        auth_err.exception.close()

        # 2. Missing tool in Dashboard -> PATCH /tools/<name>/permission returns 404.
        partial_tools = [
            item
            for item in _all_expected_tool_records(self.activate_mod)
            if item["name"] != "api_ops_sub2_redeem_code"
        ]
        state_missing_tool = DashboardMockState(
            username="wechatadmin",
            password="secret-pass",
            tools=partial_tools,
        )
        with SyncDashboardMockServer(state_missing_tool) as server:
            with self.assertRaises(urllib.error.HTTPError) as patch_err:
                self.activate_mod.activate(root=root, base_url=server.api_base, write_receipt=False)
        self.assertEqual(patch_err.exception.code, 404)
        patch_err.exception.close()

        # 3. Model provider unavailable -> AssertionError.
        state_bad_model = DashboardMockState(
            username="wechatadmin",
            password="secret-pass",
            tools=_all_expected_tool_records(self.activate_mod),
            providers={"example-model": {"model": "example-model", "status": "error", "error": "down"}},
        )
        with SyncDashboardMockServer(state_bad_model) as server:
            with self.assertRaises(AssertionError) as model_err:
                self.activate_mod.activate(root=root, base_url=server.api_base, write_receipt=False)
        self.assertIn("Model unavailable", str(model_err.exception))

    def test_f13_t2_06_compose_yaml_static_audit_detects_ro_mount_and_secret_regressions(self) -> None:
        doc = yaml.safe_load((REPO_ROOT / "compose.yaml").read_text(encoding="utf-8"))
        self.assertEqual(_audit_compose_manifest(doc), [])

        rw_regression = copy.deepcopy(doc)
        rw_regression["services"]["astrbot-wechat"]["volumes"] = [
            v.replace(":ro", ":rw") if "api_ops_plugin" in v or "api-ops.json" in v else v
            for v in rw_regression["services"]["astrbot-wechat"]["volumes"]
        ]
        rw_violations = _audit_compose_manifest(rw_regression)
        self.assertEqual(len(rw_violations), 2)

        env_regression = copy.deepcopy(doc)
        env_regression["services"]["astrbot-wechat"]["environment"].pop("API_OPS_SECRET_FILE")
        env_regression["services"]["astrbot-wechat"]["ports"] = ["0.0.0.0:6186:6185"]
        env_regression["services"]["astrbot-wechat"]["volumes"].append("/opt/astrbot/data:/leak:ro")
        env_violations = _audit_compose_manifest(env_regression)
        self.assertTrue(any("API_OPS_SECRET_FILE" in v for v in env_violations))
        self.assertTrue(any("non-loopback" in v for v in env_violations))
        self.assertTrue(any("forbidden mount" in v for v in env_violations))


if __name__ == "__main__":
    unittest.main()
