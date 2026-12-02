"""Opaque-box E2E tests for Feature F1: Branch Hygiene & `.gitignore`."""

from __future__ import annotations

import ast
from pathlib import Path
import re
import subprocess
import unittest
import yaml

from tests_e2e.harness import REPO_ROOT, astrbot_runtime_stub


_FORBIDDEN_TRACKED_EXT_RE = re.compile(
    r"\.(?:db|sqlite|sqlite3|png|jpg|jpeg|jsonl|env|pyc)$",
    re.IGNORECASE,
)
_FORBIDDEN_TRACKED_DIR_RE = re.compile(
    r"^(?:secrets|data|evidence|plugin_data|backups)/"
)
_FORBIDDEN_API_OPS_FILE_RE = re.compile(r"api-ops\.json", re.IGNORECASE)

_TIER3_NAMES = frozenset(
    {
        "accounts_export",
        "export_accounts",
        "accounts/export",
        "batch_delete",
        "batch_clear",
        "raw_api",
        "raw api",
    }
)
_TIER3_FN_SUBSTRINGS = (
    "accounts_export",
    "export_accounts",
    "batch_delete",
    "batch_clear",
    "raw_api",
)
_TIER3_ROUTE_RE = re.compile(
    r"(?:accounts/export|/accounts_export|/batch_delete|/batch_clear|/raw_api)"
)
_GROUP_REPLY_DEFAULT_ON_RE = re.compile(
    r"group_reply_enabled(?:\s*:\s*[^=\n]+)?\s*[:=]\s*True\b"
)
_WATCHDOG_DEFAULT_ON_RE = re.compile(
    r"watchdog_enabled(?:\s*:\s*[^=\n]+)?\s*[:=]\s*True\b"
)


def _is_forbidden_tier3_fn(fn_name: str) -> bool:
    lowered = fn_name.lower()
    return lowered in _TIER3_NAMES or any(tok in lowered for tok in _TIER3_FN_SUBSTRINGS)
_REAL_TOKEN_RE = re.compile(
    r"(?:sk-[A-Za-z0-9]{20,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.)"
)
_IGNORED_SCAN_DIRS = frozenset(
    {".git", ".cache", "reference", "evidence", "tests_e2e", "__pycache__"}
)


def _run_git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _iter_repo_files(
    *,
    suffixes: set[str],
    include_tests: bool = False,
) -> list[Path]:
    files: list[Path] = []
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(REPO_ROOT).parts
        if any(part in _IGNORED_SCAN_DIRS for part in rel_parts):
            continue
        if not include_tests and "tests" in rel_parts:
            continue
        if path.suffix.lower() in suffixes:
            files.append(path)
    return sorted(files)


def _extract_decorator_names(node: ast.AST) -> list[str]:
    names: list[str] = []
    for dec in getattr(node, "decorator_list", []):
        if isinstance(dec, ast.Call):
            for arg in dec.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    names.append(arg.value)
            for kw in dec.keywords:
                if isinstance(kw.value, ast.Constant) and isinstance(kw.value, str):
                    names.append(kw.value)
    return names


class TestRepoHygieneTier1(unittest.TestCase):
    """Tier 1 happy-path repository & branch hygiene checks (F1)."""

    def test_t1_01_active_branch_is_independent_and_main_baseline_clean(self) -> None:
        head = _run_git("rev-parse", "--abbrev-ref", "HEAD")
        self.assertEqual(head.returncode, 0, head.stderr)
        branch = head.stdout.strip()
        self.assertEqual(branch, "feat/phase1-4-wechat-agent-apiops")
        self.assertNotEqual(branch, "main")

        main_sha = _run_git("rev-parse", "main")
        self.assertEqual(main_sha.returncode, 0, main_sha.stderr)
        merge_base = _run_git("merge-base", "main", branch)
        self.assertEqual(merge_base.returncode, 0, merge_base.stderr)
        self.assertEqual(main_sha.stdout.strip(), merge_base.stdout.strip())

    def test_t1_02_gitignore_rejects_runtime_and_secret_paths_via_check_ignore(self) -> None:
        synthetic_paths = [
            "secrets/api-ops.json",
            "data/astrbot.db",
            "foo.db",
            "bar.sqlite",
            "audit.jsonl",
            "shot.png",
            "my-api-ops.json",
            ".ruff_cache/x",
            "plugin_data/state.json",
        ]
        res = _run_git("check-ignore", "-v", "--no-index", "--", *synthetic_paths)
        self.assertEqual(res.returncode, 0, res.stderr)
        for path in synthetic_paths:
            self.assertIn(path, res.stdout)

    def test_t1_03_no_committed_secrets_databases_screenshots_or_jsonl(self) -> None:
        res = _run_git("ls-files")
        self.assertEqual(res.returncode, 0, res.stderr)
        violations = [
            line
            for line in res.stdout.splitlines()
            if line
            and (
                _FORBIDDEN_TRACKED_EXT_RE.search(line)
                or _FORBIDDEN_TRACKED_DIR_RE.search(line)
                or _FORBIDDEN_API_OPS_FILE_RE.search(line)
            )
        ]
        self.assertEqual(violations, [])

    def test_t1_04_no_tier3_forbidden_tools_or_endpoints_in_repo_source(self) -> None:
        for path in _iter_repo_files(suffixes={".yaml", ".yml", ".json"}):
            text = path.read_text(encoding="utf-8", errors="replace").lower()
            for name in _TIER3_NAMES:
                self.assertNotIn(name, text, f"Forbidden Tier 3 symbol {name!r} in {path}")

        for path in _iter_repo_files(suffixes={".py"}):
            source = path.read_text(encoding="utf-8", errors="replace")
            self.assertIsNone(
                _TIER3_ROUTE_RE.search(source),
                f"Forbidden Tier 3 route pattern in {path}",
            )
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertFalse(
                        _is_forbidden_tier3_fn(node.name),
                        f"Forbidden Tier 3 function {node.name} in {path}",
                    )
                    for dec_str in _extract_decorator_names(node):
                        self.assertFalse(
                            _is_forbidden_tier3_fn(dec_str),
                            f"Forbidden Tier 3 tool/command {dec_str!r} in {path}",
                        )

    def test_t1_05_main_branch_tree_contains_no_sensitive_or_runtime_files(self) -> None:
        res = _run_git("ls-tree", "-r", "--name-only", "main")
        self.assertEqual(res.returncode, 0, res.stderr)
        violations = [
            line
            for line in res.stdout.splitlines()
            if line
            and (
                _FORBIDDEN_TRACKED_EXT_RE.search(line)
                or _FORBIDDEN_TRACKED_DIR_RE.search(line)
                or _FORBIDDEN_API_OPS_FILE_RE.search(line)
            )
        ]
        self.assertEqual(violations, [])

    def test_t1_06_pelorus_wip_stash_preserved_and_compose_has_no_inline_secrets(self) -> None:
        stash = _run_git("stash", "list")
        self.assertEqual(stash.returncode, 0, stash.stderr)
        self.assertIn("feat/pelorus-native-profile", stash.stdout)

        compose_path = REPO_ROOT / "compose.yaml"
        compose_text = compose_path.read_text(encoding="utf-8")
        self.assertIsNone(_REAL_TOKEN_RE.search(compose_text))
        self.assertNotIn("Bearer ", compose_text)

        compose = yaml.safe_load(compose_text)
        service = compose["services"]["astrbot-wechat"]
        volumes = service["volumes"]
        self.assertTrue(any("/run/secrets/" in str(v) and str(v).endswith(":ro") for v in volumes))


class TestRepoHygieneTier2(unittest.TestCase):
    """Tier 2 boundary & corner repository hygiene checks (F1)."""

    def test_t2_01_gitignore_rejects_nested_and_wal_shm_journal_variants(self) -> None:
        nested_paths = [
            "nested/sub/msg.db-wal",
            "nested/sub/msg.db-shm",
            "nested/sub/msg.db-journal",
            "nested/sub/chat.sqlite3",
            "nested/sub/events.jsonl",
            "nested/sub/secret.env",
            "nested/sub/api-ops.json.bak",
            "img/a.jpg",
            "img/b.jpeg",
        ]
        res = _run_git("check-ignore", "-v", "--no-index", "--", *nested_paths)
        self.assertEqual(res.returncode, 0, res.stderr)
        for path in nested_paths:
            self.assertIn(path, res.stdout)

    def test_t2_02_secrets_directory_not_tracked_even_if_absent(self) -> None:
        tracked = _run_git("ls-files", "secrets/")
        self.assertEqual(tracked.returncode, 0, tracked.stderr)
        self.assertEqual(tracked.stdout.strip(), "")

        ignored = _run_git(
            "check-ignore", "--no-index", "secrets/wechat.env", "secrets/api-ops.json"
        )
        self.assertEqual(ignored.returncode, 0, ignored.stderr)

    def test_t2_03_ast_scan_confirms_zero_tier3_forbidden_functions_or_tool_names(self) -> None:
        for path in _iter_repo_files(suffixes={".py"}):
            source = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertFalse(_is_forbidden_tier3_fn(node.name), str(path))
                    for dec_val in _extract_decorator_names(node):
                        self.assertFalse(_is_forbidden_tier3_fn(dec_val), str(path))
                if isinstance(node, ast.Call):
                    func_name = ""
                    if isinstance(node.func, ast.Name):
                        func_name = node.func.id
                    elif isinstance(node.func, ast.Attribute):
                        func_name = node.func.attr
                    if func_name in {"FunctionTool", "ToolSchema", "add_tool", "llm_tool"}:
                        for arg in node.args:
                            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                                self.assertFalse(_is_forbidden_tier3_fn(arg.value), str(path))
                        for kw in node.keywords:
                            if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                                if isinstance(kw.value.value, str):
                                    self.assertFalse(
                                        _is_forbidden_tier3_fn(kw.value.value), str(path)
                                    )

    def test_t2_04_default_off_flags_group_reply_and_watchdog(self) -> None:
        for path in _iter_repo_files(suffixes={".py", ".yaml", ".yml", ".json"}):
            text = path.read_text(encoding="utf-8", errors="replace")
            self.assertIsNone(
                _GROUP_REPLY_DEFAULT_ON_RE.search(text),
                f"group_reply_enabled defaults to True in {path}",
            )
            self.assertIsNone(
                _WATCHDOG_DEFAULT_ON_RE.search(text),
                f"watchdog_enabled defaults to True in {path}",
            )

        watchdog_path = REPO_ROOT / "api_ops_plugin" / "watchdog.py"
        if watchdog_path.is_file():
            with astrbot_runtime_stub(clear_modules=("api_ops_plugin",)):
                from api_ops_plugin.watchdog import ApiOpsWatchdog

                wd = ApiOpsWatchdog(context=None)
                self.assertFalse(wd.enabled)
                self.assertFalse(wd.start())

        adapter_path = REPO_ROOT / "bridge_plugin" / "wechat_platform_adapter.py"
        if adapter_path.is_file():
            adapter_src = adapter_path.read_text(encoding="utf-8", errors="replace")
            self.assertIsNone(
                _GROUP_REPLY_DEFAULT_ON_RE.search(adapter_src),
                "WeChatDesktopAdapter must default group_reply_enabled to False",
            )

    def test_t2_05_main_branch_remains_at_deployment_baseline_and_unmodified(self) -> None:
        ahead_of_head = _run_git("rev-list", "--count", "HEAD..main")
        self.assertEqual(ahead_of_head.returncode, 0, ahead_of_head.stderr)
        self.assertEqual(ahead_of_head.stdout.strip(), "0")

        main_sha = _run_git("rev-parse", "main")
        self.assertEqual(main_sha.returncode, 0, main_sha.stderr)
        self.assertTrue(main_sha.stdout.strip().startswith("b2076b8"))

    def test_t2_06_no_production_host_paths_or_tokens_leaked_in_git_staged_or_tracked_files(self) -> None:
        tracked = _run_git("ls-files")
        self.assertEqual(tracked.returncode, 0, tracked.stderr)
        for rel in tracked.stdout.splitlines():
            if not rel:
                continue
            rel_path = Path(rel)
            if any(part in _IGNORED_SCAN_DIRS or part == "tests" for part in rel_path.parts):
                continue
            if rel_path.suffix.lower() not in {".py", ".yaml", ".yml", ".json"}:
                continue
            full_path = REPO_ROOT / rel_path
            if not full_path.is_file():
                continue
            content = full_path.read_text(encoding="utf-8", errors="replace")
            self.assertIsNone(
                _REAL_TOKEN_RE.search(content),
                f"Real secret/JWT token pattern matched in tracked file {rel}",
            )


if __name__ == "__main__":
    unittest.main()
