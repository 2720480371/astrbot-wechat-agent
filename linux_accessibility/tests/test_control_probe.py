from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import control_probe


MAIN_PHYSICAL = (295, 0, 1100, 590)
MAIN_LOGICAL = (236, 0, 880, 472)
REAL_MAIN_PHYSICAL = (0, 0, 1910, 982)
REAL_MAIN_LOGICAL = (0, 0, 1528, 786)


def candidate(
    name: str,
    role: str,
    bounds: tuple[int, int, int, int],
    *,
    pid: int = 215,
    active: bool = False,
) -> control_probe.RootCandidate:
    return control_probe.RootCandidate(
        name=name,
        role=role,
        object_path="/org/a11y/atspi/accessible/root",
        owner=":1.215",
        bounds=bounds,
        pid=pid,
        active=active,
    )


class FakeClock:
    def __init__(self, now: float) -> None:
        self.now = now


class FakeBus:
    def __init__(
        self,
        clock: FakeClock,
        *,
        result: int = 215,
        delay: float = 0.0,
    ) -> None:
        self.clock = clock
        self.result = result
        self.delay = delay
        self.calls: list[dict[str, object]] = []
        self.closed = False

    def call_blocking(
        self,
        owner: str,
        path: str,
        interface: str,
        method: str,
        signature: str,
        arguments: tuple[object, ...],
        *,
        timeout: float,
    ) -> int:
        self.calls.append({
            "owner": owner,
            "path": path,
            "interface": interface,
            "method": method,
            "timeout": timeout,
        })
        self.clock.now += self.delay
        return self.result

    def close(self) -> None:
        self.closed = True


class MatchRootTests(unittest.TestCase):
    def test_uses_main_frame_scale_and_selects_empty_filler(self) -> None:
        main = candidate("微信", "frame", MAIN_LOGICAL)
        popup = candidate("", "filler", (320, 80, 400, 240))
        match = control_probe.match_root(
            [main, popup],
            application_pid=215,
            expected_pid=215,
            window_rect=(400, 100, 500, 300),
            main_window_rect=MAIN_PHYSICAL,
        )
        self.assertEqual(match.candidate, popup)
        self.assertEqual(match.scale, 0.8)

    def test_accepts_deviation_of_three_physical_pixels(self) -> None:
        main = candidate("微信", "frame", MAIN_LOGICAL)
        popup = candidate("", "filler", (322, 80, 400, 240))
        match = control_probe.match_root(
            [main, popup],
            application_pid=215,
            expected_pid=None,
            window_rect=(400, 100, 500, 300),
            main_window_rect=MAIN_PHYSICAL,
        )
        self.assertEqual(match.candidate, popup)

    def test_rejects_deviation_above_three_physical_pixels(self) -> None:
        main = candidate("微信", "frame", MAIN_LOGICAL)
        popup = candidate("", "filler", (323, 80, 400, 240))
        with self.assertRaises(control_probe.RootDeviation):
            control_probe.match_root(
                [main, popup],
                application_pid=215,
                expected_pid=None,
                window_rect=(400, 100, 500, 300),
                main_window_rect=MAIN_PHYSICAL,
            )

    def test_rejects_multiple_roots_within_tolerance(self) -> None:
        main = candidate("微信", "frame", MAIN_LOGICAL)
        first = candidate("", "filler", (320, 80, 400, 240))
        second = candidate("弹层", "panel", (320, 80, 400, 240))
        with self.assertRaises(control_probe.RootAmbiguous):
            control_probe.match_root(
                [main, first, second],
                application_pid=215,
                expected_pid=None,
                window_rect=(400, 100, 500, 300),
                main_window_rect=MAIN_PHYSICAL,
            )

    def test_selects_main_frame_geometry_among_same_named_frames(self) -> None:
        main = candidate("微信", "frame", REAL_MAIN_LOGICAL)
        transfer = candidate("微信", "frame", (778, 170, 272, 479))
        match = control_probe.match_root(
            [main, transfer],
            application_pid=215,
            expected_pid=215,
            window_rect=(973, 213, 340, 599),
            main_window_rect=REAL_MAIN_PHYSICAL,
        )
        self.assertEqual(match.candidate, transfer)
        self.assertEqual(match.scale, 0.8)

    def test_rejects_similarly_placed_main_frame_candidates(self) -> None:
        main = candidate("微信", "frame", REAL_MAIN_LOGICAL)
        similar = candidate("微信", "frame", (1, 0, 1528, 786))
        with self.assertRaises(control_probe.MainFrameAmbiguous):
            control_probe.match_root(
                [main, similar],
                application_pid=215,
                expected_pid=215,
                window_rect=(0, 0, 1910, 982),
                main_window_rect=REAL_MAIN_PHYSICAL,
            )

    def test_rejects_wrong_pid_before_using_candidates(self) -> None:
        with self.assertRaises(control_probe.ApplicationPidMismatch):
            control_probe.match_root(
                [candidate("微信", "frame", MAIN_LOGICAL)],
                application_pid=215,
                expected_pid=216,
                window_rect=(400, 100, 500, 300),
                main_window_rect=MAIN_PHYSICAL,
            )

    def test_relogin_identical_main_frames_selects_unique_active_root(self) -> None:
        old = candidate("微信", "frame", REAL_MAIN_LOGICAL)
        current = candidate("微信", "frame", REAL_MAIN_LOGICAL, active=True)
        match = control_probe.match_root(
            [old, current], application_pid=215, expected_pid=215,
            window_rect=REAL_MAIN_PHYSICAL, main_window_rect=REAL_MAIN_PHYSICAL,
        )
        self.assertIs(match.candidate, current)
        self.assertEqual(match.scale, 0.8)

    def test_relogin_identical_inactive_main_frames_only_establish_detail_scale(self) -> None:
        old = candidate("微信", "frame", REAL_MAIN_LOGICAL)
        current = candidate("微信", "frame", REAL_MAIN_LOGICAL)
        detail = candidate("微信", "frame", (778, 170, 272, 479), active=True)
        match = control_probe.match_root(
            [old, current, detail], application_pid=215, expected_pid=215,
            window_rect=(973, 213, 340, 599), main_window_rect=REAL_MAIN_PHYSICAL,
        )
        self.assertIs(match.candidate, detail)

    def test_relogin_identical_main_frames_without_unique_active_root_fail_closed(self) -> None:
        for active in (False, True):
            with self.subTest(active=active), self.assertRaises(control_probe.RootAmbiguous):
                control_probe.match_root(
                    [candidate("微信", "frame", REAL_MAIN_LOGICAL, active=active),
                     candidate("微信", "frame", REAL_MAIN_LOGICAL, active=active)],
                    application_pid=215, expected_pid=215,
                    window_rect=REAL_MAIN_PHYSICAL, main_window_rect=REAL_MAIN_PHYSICAL,
                )


class TimeoutTests(unittest.TestCase):
    def test_reader_caps_calls_at_one_second_and_uses_remaining_deadline(self) -> None:
        clock = FakeClock(100.0)
        bus = FakeBus(clock)
        with (
            mock.patch.object(control_probe, "dbus", object()),
            mock.patch.object(control_probe.time, "monotonic", side_effect=lambda: clock.now),
        ):
            reader = control_probe.AtspiReader(bus, deadline=101.75)
            reader.call(control_probe.NodeRef(":1.215", "/root"), "iface", "Method")
            clock.now = 101.5
            reader.call(control_probe.NodeRef(":1.215", "/root"), "iface", "Method")

        self.assertEqual([call["timeout"] for call in bus.calls], [1.0, 0.25])

    def test_application_pid_uses_the_shared_deadline(self) -> None:
        clock = FakeClock(100.0)
        bus = FakeBus(clock)
        with (
            mock.patch.object(control_probe, "dbus", object()),
            mock.patch.object(control_probe.time, "monotonic", side_effect=lambda: clock.now),
        ):
            reader = control_probe.AtspiReader(bus, deadline=100.4)
            pid = control_probe._application_pid(
                reader,
                control_probe.NodeRef(":1.215", "/root"),
            )

        self.assertEqual(pid, 215)
        self.assertAlmostEqual(float(bus.calls[0]["timeout"]), 0.4)
        self.assertEqual(bus.calls[0]["owner"], control_probe.DBUS_SERVICE)

    def test_first_root_probe_consumes_the_probe_wide_deadline(self) -> None:
        clock = FakeClock(100.0)
        first_bus = FakeBus(clock, delay=5.8)
        second_bus = FakeBus(clock)
        application = control_probe.NodeRef(":1.215", "/root")
        root = candidate("", "filler", (320, 80, 400, 240))
        traversals: list[object] = []

        def fake_select(address: str, **_: object) -> tuple[object, object, object, int, object]:
            deadline = float(_.pop("deadline"))
            reader = control_probe.AtspiReader(
                first_bus if address == "first" else second_bus,
                deadline=deadline,
            )
            reader.call(application, "iface", "ProbeRoot")
            if address == "first":
                first_bus.close()
                raise control_probe.ProbeFailure
            return (
                second_bus,
                reader,
                application,
                215,
                control_probe.RootMatch(root, 0.8),
            )

        class FakeTraversal:
            def __init__(
                self,
                reader: object,
                application_ref: object,
                deadline: float,
            ) -> None:
                self.deadline = deadline
                self.truncated = False
                traversals.append(self)

            def visit(self, reference: object, depth: int) -> dict[str, object]:
                return {"name": "root", "role": "filler"}

            def expired(self) -> bool:
                return False

        with (
            mock.patch.object(control_probe, "_bus_addresses", return_value=["first", "second"]),
            mock.patch.object(control_probe, "_select_on_bus", side_effect=fake_select),
            mock.patch.object(control_probe, "Traversal", FakeTraversal),
            mock.patch.object(control_probe, "dbus", object()),
            mock.patch.object(control_probe.time, "monotonic", side_effect=lambda: clock.now),
        ):
            result = control_probe.probe(
                window_rect=(400, 100, 500, 300),
                main_window_rect=MAIN_PHYSICAL,
                expected_pid=215,
            )

        self.assertEqual(result["schema"], control_probe.SCHEMA)
        self.assertEqual(first_bus.calls[0]["timeout"], 1.0)
        self.assertAlmostEqual(float(second_bus.calls[0]["timeout"]), 0.2)
        self.assertEqual(traversals[0].deadline, 106.0)
        self.assertTrue(first_bus.closed)
        self.assertTrue(second_bus.closed)

    def test_traversal_expiry_is_reported_as_probe_failure(self) -> None:
        with (
            mock.patch.object(control_probe, "_bus_addresses", return_value=["first"]),
            mock.patch.object(
                control_probe,
                "_select_on_bus",
                side_effect=control_probe.TraversalEnded("private detail"),
            ),
        ):
            with self.assertRaises(control_probe.ProbeFailure):
                control_probe.probe(
                    window_rect=(400, 100, 500, 300),
                    main_window_rect=MAIN_PHYSICAL,
                    expected_pid=215,
                )


class VisibilityTests(unittest.TestCase):
    class Reader:
        def __init__(self, states: list[str]) -> None:
            self._states = states

        def role(self, reference: object) -> str:
            return "panel"

        def name(self, reference: object) -> str:
            return "hidden"

        def interfaces(self, reference: object) -> list[str]:
            return [control_probe.COMPONENT_INTERFACE]

        def states(self, reference: object) -> list[str]:
            return self._states

        def bounds(self, reference: object) -> tuple[int, int, int, int]:
            return (10, 20, 30, 40)

        def children(self, reference: object) -> list[object]:
            return []

    def test_nonzero_bounds_do_not_make_a_hidden_node_visible(self) -> None:
        reference = control_probe.NodeRef(":1.215", "/root")
        hidden = self.Reader(["visible"])
        shown = self.Reader(["visible", "showing"])

        hidden_node = control_probe.Traversal(
            hidden,
            reference,
            control_probe.time.monotonic() + control_probe.MAX_SECONDS,
        ).visit(reference, 0)
        shown_node = control_probe.Traversal(
            shown,
            reference,
            control_probe.time.monotonic() + control_probe.MAX_SECONDS,
        ).visit(reference, 0)

        self.assertFalse(hidden_node["visible"])
        self.assertEqual(hidden_node["states"], ["visible"])
        self.assertTrue(shown_node["visible"])
        self.assertEqual(shown_node["states"], ["visible", "showing"])


if __name__ == "__main__":
    unittest.main()
