from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock


NATIVE_DATA = Path(__file__).resolve().parents[1]
if str(NATIVE_DATA) not in sys.path:
    sys.path.insert(0, str(NATIVE_DATA))

import relay


CONTROL_REQUEST = {
    "method": "controls",
    "window_rect": [10, -20, 300, 400],
    "main_window_rect": [0, 0, 1100, 590],
    "application_pid": 215,
}
PROBE_RESULT = {
    "schema": 1,
    "application_pid": 215,
    "logical_bounds": [20, 40, 600, 800],
    "scale": 2.0,
    "tree": {"name": "", "role": "filler", "children": []},
    "truncated": False,
}
PROBE_SOURCE = b"# fixed control probe source\n"


class RelayControlsTests(unittest.TestCase):
    def test_rejects_invalid_control_requests(self) -> None:
        invalid = [
            {**CONTROL_REQUEST, "extra": True},
            {key: value for key, value in CONTROL_REQUEST.items() if key != "window_rect"},
            {**CONTROL_REQUEST, "window_rect": [0, 0, 100]},
            {**CONTROL_REQUEST, "window_rect": [0, 0, True, 10]},
            {**CONTROL_REQUEST, "window_rect": [0, 0, 0, 10]},
            {**CONTROL_REQUEST, "main_window_rect": [0, 0, relay.MAX_RECT_DIMENSION + 1, 10]},
            {**CONTROL_REQUEST, "application_pid": False},
            {**CONTROL_REQUEST, "application_pid": None},
            {**CONTROL_REQUEST, "application_pid": 0},
            {**CONTROL_REQUEST, "application_pid": relay.MAX_APPLICATION_PID + 1},
            {**CONTROL_REQUEST, "target": "*"},
        ]
        for request in invalid:
            with self.subTest(request=request):
                with self.assertRaises(relay.RelayProtocolError):
                    relay.dispatch_request(mock.Mock(), request)

    def test_control_probe_source_path_is_repository_relative(self) -> None:
        self.assertEqual(
            relay.CONTROL_PROBE_SOURCE_PATH,
            NATIVE_DATA.parent / "linux_accessibility" / "control_probe.py",
        )

    @mock.patch("relay._read_control_probe_source", return_value=PROBE_SOURCE)
    @mock.patch("relay.subprocess.run")
    def test_uses_fixed_docker_stdin_argv_and_wraps_original_result(
        self,
        run: mock.Mock,
        read_source: mock.Mock,
    ) -> None:
        run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=(json.dumps(PROBE_RESULT, ensure_ascii=False) + "\n").encode(),
        )

        response = relay.dispatch_request(mock.Mock(), CONTROL_REQUEST)

        self.assertEqual(response, {"ok": True, "result": PROBE_RESULT})
        run.assert_called_once_with(
            [
                "docker",
                "exec",
                "-i",
                "--user",
                "1000",
                "wechat-selkies",
                "/usr/bin/python3",
                "-",
                "--window-rect",
                "[10,-20,300,400]",
                "--main-window-rect",
                "[0,0,1100,590]",
                "--application-pid",
                "215",
            ],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10.0,
            input=PROBE_SOURCE,
        )
        read_source.assert_called_once_with()

    @mock.patch("relay._container_pid_from_host", return_value=215)
    @mock.patch("relay.locate_account", return_value=(219, Path("/unused"), "private-account"))
    @mock.patch("relay._read_control_probe_source", return_value=PROBE_SOURCE)
    @mock.patch("relay.subprocess.run")
    def test_resolves_missing_pid_without_using_process_environment(
        self,
        run: mock.Mock,
        read_source: mock.Mock,
        locate_account: mock.Mock,
        container_pid_from_host: mock.Mock,
    ) -> None:
        run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps(PROBE_RESULT).encode(),
        )
        request = {key: value for key, value in CONTROL_REQUEST.items() if key != "application_pid"}

        response = relay.dispatch_request(mock.Mock(), request)

        self.assertTrue(response["ok"])
        self.assertEqual(run.call_args.args[0][-1], "215")
        locate_account.assert_called_once_with("wechat-selkies")
        container_pid_from_host.assert_called_once_with(219)

    @mock.patch("relay.Path.read_text")
    def test_converts_host_pid_to_last_nspid(self, read_text: mock.Mock) -> None:
        read_text.return_value = "Name:\twechat\nNSpid:\t219\t215\n"

        self.assertEqual(relay._container_pid_from_host(219), 215)

    @mock.patch("relay.Path.read_text")
    def test_rejects_missing_or_nonpositive_nspid(self, read_text: mock.Mock) -> None:
        for status in ("Name:\twechat\n", "NSpid:\t219\t0\n", "NSpid:\t219\tnot-a-pid\n"):
            read_text.return_value = status
            with self.subTest(status=status):
                with self.assertRaises(relay.ControlProbeUnavailable):
                    relay._container_pid_from_host(219)

    @mock.patch("relay._read_control_probe_source", return_value=PROBE_SOURCE)
    @mock.patch("relay.subprocess.run")
    def test_reports_probe_timeout_size_and_failure(
        self,
        run: mock.Mock,
        read_source: mock.Mock,
    ) -> None:
        cases = [
            (
                subprocess.TimeoutExpired(["docker"], relay.CONTROL_PROBE_TIMEOUT_SECONDS),
                "ControlProbeTimeout",
            ),
            (
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout=b"x" * (relay.MAX_CONTROL_PROBE_OUTPUT_BYTES + 1),
                ),
                "ControlProbeOutputTooLarge",
            ),
            (
                subprocess.CompletedProcess(
                    args=[],
                    returncode=1,
                    stdout=b'{"schema":1,"error":"RootNotFound"}',
                ),
                "ControlProbeFailed",
            ),
        ]
        for result, expected in cases:
            run.side_effect = result if isinstance(result, Exception) else None
            run.return_value = None if isinstance(result, Exception) else result
            with self.subTest(expected=expected):
                response = relay.dispatch_request(mock.Mock(), CONTROL_REQUEST)
                self.assertEqual(response["error"], expected)

    def test_sns_errors_is_in_supported_method_whitelist(self) -> None:
        store = mock.Mock()
        store.sns_errors.return_value = {"errors": []}

        response = relay.dispatch_request(
            store,
            {"method": "sns_errors", "target": "*", "limit": 5},
        )

        self.assertEqual(response, {"ok": True, "result": {"errors": []}})
        store.sns_errors.assert_called_once_with("*", 5)


if __name__ == "__main__":
    unittest.main()
