import subprocess
import unittest
from unittest.mock import patch

from desktop.control.domain import ConflictError, ControlLease, ValidationError
from desktop.control.input_controller import (
    RELEASE_ALL_COMMAND,
    InputController,
    SubprocessRunner,
)
from desktop.control.profiles import PROFILES


class FakeClock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class RecordingRunner:
    def __init__(self):
        self.commands = []
        self.cancel_calls = 0

    def run(self, command, cancelled=None):
        if cancelled is not None and cancelled():
            raise ConflictError("cancelled")
        self.commands.append(command)

    def cancel_current(self):
        self.cancel_calls += 1


class InputControllerTests(unittest.TestCase):
    def setUp(self):
        self.lease = ControlLease()
        self.lease.claim_agent("agent-1")
        self.runner = RecordingRunner()
        self.controller = InputController(
            width=1440, height=900, runner=self.runner, lease=self.lease
        )

    def test_reports_successful_pointer_activity_to_the_showcase_camera(self):
        activities = []
        self.controller.set_pointer_observer(
            lambda x, y: activities.append((x, y))
        )

        self.controller.apply(
            "agent-1",
            [
                {"type": "move", "x": 120, "y": 240},
                {"type": "click", "button": "left"},
                {"type": "text", "text": "not pointer activity"},
                {"type": "scroll", "direction": "down", "delta": -2},
                {"type": "drag", "x": 40, "y": 50, "toX": 400, "toY": 500},
                {"type": "wait", "durationMs": 50},
            ],
        )

        self.assertEqual(
            activities,
            [(120, 240), (None, None), (400, 500)],
        )

    def test_scroll_does_not_wake_the_showcase_camera(self):
        # Scrolling never moves the pointer, so letting it activate or
        # re-pivot the showcase camera zooms the observer view for no reason.
        activities = []
        self.controller.set_pointer_observer(
            lambda x, y: activities.append((x, y))
        )

        self.controller.apply(
            "agent-1",
            [{"type": "scroll", "direction": "down", "delta": -2}],
        )

        self.assertEqual(activities, [])
        self.assertEqual(
            self.runner.commands,
            [["xdotool", "click", "--repeat", "2", "--delay", "35", "5"]],
        )

    def test_text_typing_paces_each_character_for_a_human_viewer(self):
        # xdotool in the desktop image halves --delay across key-down and
        # key-up, so the wire value is doubled to keep the effective
        # inter-character delay at the user-facing target.
        self.controller.pace = lambda: PROFILES["demo"].pace
        self.controller.apply("agent-1", [{"type": "text", "text": "a"}])
        self.controller.apply("agent-1", [{"type": "text", "text": "b", "delayMs": 14}])
        self.assertEqual([command[4] for command in self.runner.commands], ["220", "28"])

    def test_text_delay_is_bounded(self):
        for delay in (0, 201, 1.5, True, "6"):
            with self.assertRaises(ValidationError):
                self.controller.apply("agent-1", [{"type": "text", "text": "a", "delayMs": delay}])

    def test_camera_failure_does_not_turn_a_completed_click_into_a_retryable_error(self):
        def broken_camera(_x, _y):
            raise RuntimeError("camera unavailable")

        self.controller.set_pointer_observer(broken_camera)

        self.controller.apply(
            "agent-1",
            [{"type": "click", "button": "left"}],
        )

        self.assertEqual(self.runner.commands, [["xdotool", "click", "1"]])

    def test_action_observer_logs_every_action_kind(self):
        logged = []
        self.controller.set_action_observer(
            lambda kind, start, end, x, y: logged.append((kind, start, end, x, y))
        )

        self.controller.apply(
            "agent-1",
            [
                {"type": "move", "x": 120, "y": 240},
                {"type": "click", "button": "left"},
                {"type": "drag", "x": 40, "y": 50, "toX": 400, "toY": 500},
                {"type": "button", "button": "right", "state": "down"},
                {"type": "text", "text": "secret text"},
                {"type": "key", "keys": ["ctrl", "L"]},
                {"type": "hold_key", "key": "alt", "durationMs": 50},
                {"type": "scroll", "direction": "down", "delta": -1},
                {"type": "wait", "durationMs": 10},
            ],
        )

        kinds = [entry[0] for entry in logged]
        # wait produces no call; everything else maps to the contract kinds.
        self.assertEqual(
            kinds,
            ["move", "click", "drag", "click", "type", "key", "key", "scroll"],
        )
        for kind, start, end, x, y in logged:
            self.assertLessEqual(start, end)
        self.assertEqual(logged[0][3:], (120, 240))
        self.assertEqual(logged[1][3:], (120, 240))  # last pointer position
        self.assertEqual(logged[2][3:], (400, 500))
        self.assertEqual(logged[3][3:], (400, 500))
        self.assertEqual(logged[4][3:], (None, None))
        # Typed text and key names never reach the observer payload.
        for entry in logged:
            self.assertNotIn("secret", repr(entry))
            self.assertNotIn("ctrl", repr(entry))

    def test_action_observer_uses_click_coordinates_when_present(self):
        logged = []
        self.controller.set_action_observer(
            lambda *args: logged.append(args)
        )
        self.controller.apply(
            "agent-1",
            [
                {"type": "click", "button": "left", "x": 33, "y": 44},
                {"type": "click", "button": "left"},
            ],
        )
        self.assertEqual(logged[0][3:], (33, 44))
        self.assertEqual(logged[1][3:], (33, 44))

    def test_action_observer_failure_does_not_change_the_result(self):
        def broken_observer(*_args):
            raise RuntimeError("recorder gone")

        self.controller.set_action_observer(broken_observer)

        self.controller.apply(
            "agent-1",
            [{"type": "click", "button": "left"}],
        )

        self.assertEqual(self.runner.commands, [["xdotool", "click", "1"]])

    def test_preempted_action_is_still_logged(self):
        logged = []
        self.controller.set_action_observer(
            lambda *args: logged.append(args)
        )
        controller = self.controller
        lease = self.lease

        class TakeoverRunner(RecordingRunner):
            def run(self, command, cancelled=None):
                super().run(command, cancelled)
                if command[:2] == ["xdotool", "mousemove"]:
                    lease.claim_human("browser-1")
                    controller.preempt()
                    raise subprocess.CalledProcessError(-15, command)

        runner = TakeoverRunner()
        controller.runner = runner

        with self.assertRaises(ConflictError):
            controller.apply(
                "agent-1",
                [{"type": "move", "x": 10, "y": 20}],
            )

        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][0], "move")
        self.assertEqual(logged[0][3:], (10, 20))

    def test_executes_validated_actions_without_a_shell(self):
        self.controller.apply(
            "agent-1",
            [
                {"type": "move", "x": 120, "y": 240},
                {"type": "click", "button": "left"},
                {"type": "text", "text": "hello; $(touch /tmp/nope)"},
                {"type": "key", "keys": ["ctrl", "L"]},
            ],
        )

        self.assertEqual(
            self.runner.commands,
            [
                ["xdotool", "mousemove", "120", "240"],
                ["xdotool", "click", "1"],
                [
                    "xdotool",
                    "type",
                    "--clearmodifiers",
                    "--delay",
                    "12",
                    "--",
                    "hello; $(touch /tmp/nope)",
                ],
                ["xdotool", "key", "--clearmodifiers", "ctrl+l"],
            ],
        )

    def test_rejects_coordinates_outside_the_desktop(self):
        with self.assertRaises(ValidationError):
            self.controller.apply("agent-1", [{"type": "move", "x": 1440, "y": 2}])

    def test_rejects_unknown_keys_before_running_any_action(self):
        with self.assertRaises(ValidationError):
            self.controller.apply(
                "agent-1",
                [
                    {"type": "click", "button": "left"},
                    {"type": "key", "keys": ["ctrl", "Not_A_Key_XYZ"]},
                ],
            )

        self.assertEqual(self.runner.commands, [])

    def test_rejects_invalid_keysym_names_despite_xdotool_silence(self):
        # xdotool exits 0 for unknown key names; the controller must not
        # trust that and reject invalid names up front.
        for bad in ("enterx", "Hyper_L", "NonExistentKey", "pg upp"):
            with self.assertRaises(ValidationError):
                self.controller.apply(
                    "agent-1",
                    [{"type": "key", "keys": [bad]}],
                )
        with self.assertRaises(ValidationError):
            self.controller.apply(
                "agent-1",
                [{"type": "hold_key", "key": "fake_key", "durationMs": 250}],
            )
        self.assertEqual(self.runner.commands, [])

    def test_accepts_common_natural_key_names(self):
        # The very names an LLM is most likely to send must all work:
        # "Enter" resolves through the alias table to the Return keysym.
        self.controller.apply(
            "agent-1",
            [
                {"type": "key", "keys": ["Enter"]},
                {"type": "key", "keys": ["Tab"]},
                {"type": "key", "keys": ["Escape"]},
            ],
        )

        self.assertEqual(
            self.runner.commands,
            [
                ["xdotool", "key", "--clearmodifiers", "Return"],
                ["xdotool", "key", "--clearmodifiers", "Tab"],
                ["xdotool", "key", "--clearmodifiers", "Escape"],
            ],
        )

    def test_resolves_llm_friendly_key_aliases_to_canonical_keysyms(self):
        self.controller.apply(
            "agent-1",
            [
                {"type": "key", "keys": ["enter"]},
                {"type": "key", "keys": ["esc"]},
                {"type": "key", "keys": ["ctrl", "L"]},
                {"type": "key", "keys": ["pgup"]},
                {"type": "key", "keys": ["shift", "insert"]},
                {"type": "hold_key", "key": "backspace", "durationMs": 100},
            ],
        )

        self.assertEqual(
            self.runner.commands,
            [
                ["xdotool", "key", "--clearmodifiers", "Return"],
                ["xdotool", "key", "--clearmodifiers", "Escape"],
                ["xdotool", "key", "--clearmodifiers", "ctrl+l"],
                ["xdotool", "key", "--clearmodifiers", "Prior"],
                ["xdotool", "key", "--clearmodifiers", "shift+Insert"],
                ["xdotool", "keydown", "BackSpace", "sleep", "0.100", "keyup", "BackSpace"],
            ],
        )

    def test_accepts_canonical_keysyms_case_insensitively(self):
        self.controller.apply(
            "agent-1",
            [
                {"type": "key", "keys": ["Return"]},
                {"type": "key", "keys": ["return"]},
                {"type": "key", "keys": ["KP_Enter"]},
                {"type": "key", "keys": ["f5"]},
                {"type": "key", "keys": ["caps_lock"]},
            ],
        )

        self.assertEqual(
            self.runner.commands,
            [
                ["xdotool", "key", "--clearmodifiers", "Return"],
                ["xdotool", "key", "--clearmodifiers", "Return"],
                ["xdotool", "key", "--clearmodifiers", "KP_Enter"],
                ["xdotool", "key", "--clearmodifiers", "F5"],
                ["xdotool", "key", "--clearmodifiers", "Caps_Lock"],
            ],
        )

    def test_folds_single_uppercase_letters_in_chords_to_the_base_key(self):
        # ctrl+L must act as ctrl+l, not ctrl+shift+l; the shifted keysym
        # stays expressible as ctrl+shift+l and a bare "L" keeps keysym case.
        self.controller.apply(
            "agent-1",
            [
                {"type": "key", "keys": ["ctrl", "L"]},
                {"type": "key", "keys": ["ctrl", "shift", "L"]},
                {"type": "key", "keys": ["L"]},
            ],
        )
        self.assertEqual(
            self.runner.commands,
            [
                ["xdotool", "key", "--clearmodifiers", "ctrl+l"],
                ["xdotool", "key", "--clearmodifiers", "ctrl+shift+l"],
                ["xdotool", "key", "--clearmodifiers", "L"],
            ],
        )

    def test_type_sends_non_ascii_through_unicode_keysyms(self):
        self.controller.apply(
            "agent-1",
            [{"type": "text", "text": "café日x"}],
        )
        self.assertEqual(
            self.runner.commands,
            [
                [
                    "xdotool", "type", "--clearmodifiers", "--delay", "12",
                    "--", "caf",
                ],
                [
                    "xdotool", "key", "--clearmodifiers", "--delay", "12",
                    "U00E9", "U65E5",
                ],
                [
                    "xdotool", "type", "--clearmodifiers", "--delay", "12",
                    "--", "x",
                ],
            ],
        )

    def test_type_batches_consecutive_unicode_and_supports_emoji(self):
        self.controller.apply(
            "agent-1",
            [{"type": "text", "text": "✓✓😀"}],
        )
        self.assertEqual(
            self.runner.commands,
            [
                [
                    "xdotool", "key", "--clearmodifiers", "--delay", "12",
                    "U2713", "U2713", "U1F600",
                ],
            ],
        )

    def test_rejects_more_than_fifty_actions(self):
        actions = [{"type": "click", "button": "left"}] * 51

        with self.assertRaises(ValidationError):
            self.controller.apply("agent-1", actions)

    def test_supports_drag_button_hold_key_and_wait_without_a_shell(self):
        self.controller.apply(
            "agent-1",
            [
                {"type": "drag", "x": 40, "y": 50, "toX": 400, "toY": 500},
                {"type": "button", "button": "left", "state": "down"},
                {"type": "button", "button": "left", "state": "up"},
                {"type": "hold_key", "key": "alt", "durationMs": 250},
                {"type": "wait", "durationMs": 125},
            ],
        )

        self.assertEqual(
            self.runner.commands,
            [
                [
                    "xdotool",
                    "mousemove",
                    "40",
                    "50",
                    "mousedown",
                    "1",
                    "mousemove",
                    "400",
                    "500",
                    "mouseup",
                    "1",
                ],
                ["xdotool", "mousedown", "1"],
                ["xdotool", "mouseup", "1"],
                ["xdotool", "keydown", "alt", "sleep", "0.250", "keyup", "alt"],
                ["xdotool", "sleep", "0.125"],
            ],
        )

    def test_validates_entire_extended_batch_before_executing(self):
        with self.assertRaises(ValidationError):
            self.controller.apply(
                "agent-1",
                [
                    {"type": "button", "button": "left", "state": "down"},
                    {"type": "hold_key", "key": "alt;touch", "durationMs": 10},
                ],
            )

        self.assertEqual(self.runner.commands, [])

    def test_scroll_supports_all_four_directions(self):
        self.controller.apply(
            "agent-1",
            [
                {"type": "scroll", "direction": "up", "delta": 2},
                {"type": "scroll", "direction": "down", "delta": 3},
                {"type": "scroll", "direction": "left", "delta": 1},
                {"type": "scroll", "direction": "right", "delta": 4},
            ],
        )

        self.assertEqual(
            self.runner.commands,
            [
                ["xdotool", "click", "--repeat", "2", "--delay", "35", "4"],
                ["xdotool", "click", "--repeat", "3", "--delay", "35", "5"],
                ["xdotool", "click", "--repeat", "1", "--delay", "35", "6"],
                ["xdotool", "click", "--repeat", "4", "--delay", "35", "7"],
            ],
        )

    def test_human_takeover_blocks_agent_input(self):
        self.lease.claim_human("browser-1")

        with self.assertRaises(Exception):
            self.controller.apply("agent-1", [{"type": "click", "button": "left"}])

        self.assertEqual(self.runner.commands, [])

    def test_human_takeover_between_batch_actions_stops_remaining_input(self):
        controller = self.controller
        lease = self.lease

        class TakeoverRunner(RecordingRunner):
            def run(self, command, cancelled=None):
                super().run(command, cancelled)
                if len(self.commands) == 1:
                    lease.claim_human("browser-1")
                    controller.preempt()

        runner = TakeoverRunner()
        controller.runner = runner

        with self.assertRaises(ConflictError):
            controller.apply(
                "agent-1",
                [
                    {"type": "move", "x": 100, "y": 100},
                    {"type": "click", "button": "left"},
                ],
            )

        self.assertEqual(
            runner.commands,
            [["xdotool", "mousemove", "100", "100"], RELEASE_ALL_COMMAND],
        )
        self.assertEqual(runner.cancel_calls, 1)

    def test_preemption_releases_held_mouse_and_key_state(self):
        controller = self.controller
        lease = self.lease

        class InFlightRunner(RecordingRunner):
            def run(self, command, cancelled=None):
                super().run(command, cancelled)
                if command[:3] == ["xdotool", "keydown", "alt"]:
                    lease.claim_human("browser-1")
                    controller.preempt()
                    raise ConflictError("preempted")

        runner = InFlightRunner()
        controller.runner = runner

        with self.assertRaises(ConflictError):
            controller.apply(
                "agent-1",
                [{"type": "hold_key", "key": "alt", "durationMs": 10_000}],
            )

        self.assertIn(["xdotool", "keyup", "alt"], runner.commands)
        self.assertEqual(runner.cancel_calls, 1)

    def test_takeover_during_typing_releases_every_key_before_the_claim_returns(self):
        controller = self.controller
        lease = self.lease
        after_claim = []

        class TypingRunner(RecordingRunner):
            def run(self, command, cancelled=None):
                super().run(command, cancelled)
                if command[:2] == ["xdotool", "type"]:
                    lease.claim_human("browser-1")
                    controller.preempt()
                    after_claim.append(len(self.commands))
                    raise subprocess.CalledProcessError(-15, command)

        runner = TypingRunner()
        controller.runner = runner

        with self.assertRaises(ConflictError):
            controller.apply("agent-1", [{"type": "text", "text": "Release Notes!"}])

        self.assertEqual(runner.commands[-1], RELEASE_ALL_COMMAND)
        # The agent's own thread must stay out of the way once the human owns
        # the keyboard: it would release the keys the human is pressing.
        self.assertEqual(after_claim, [len(runner.commands)])

    def test_preempt_keeps_keys_of_a_human_who_already_had_control(self):
        self.controller.preempt(release_all=False)

        self.assertNotIn(RELEASE_ALL_COMMAND, self.runner.commands)

    def test_failed_typing_without_takeover_releases_every_key(self):
        class FailingRunner(RecordingRunner):
            def run(self, command, cancelled=None):
                super().run(command, cancelled)
                if command[:2] == ["xdotool", "type"]:
                    raise subprocess.TimeoutExpired(command, 15)

        runner = FailingRunner()
        self.controller.runner = runner

        with self.assertRaises(subprocess.TimeoutExpired):
            self.controller.apply("agent-1", [{"type": "text", "text": "abc"}])

        self.assertEqual(runner.commands[-1], RELEASE_ALL_COMMAND)

    def test_drag_does_not_use_sync_for_same_position(self):
        self.controller.apply(
            "agent-1",
            [{"type": "drag", "x": 40, "y": 50, "toX": 40, "toY": 50}],
        )

        self.assertNotIn("--sync", self.runner.commands[0])

    def test_long_batch_renews_agent_lease_before_each_action(self):
        clock = FakeClock()
        lease = ControlLease(clock=clock, agent_ttl=12.0)
        lease.claim_agent("agent-1")

        class AdvancingRunner(RecordingRunner):
            def run(self, command, cancelled=None):
                super().run(command, cancelled)
                if len(self.commands) == 1:
                    clock.value = 15.0

        controller = InputController(
            width=1440, height=900, runner=AdvancingRunner(), lease=lease
        )

        controller.apply(
            "agent-1",
            [
                {"type": "click", "button": "left"},
                {"type": "click", "button": "left"},
            ],
        )

        self.assertEqual(len(controller.runner.commands), 2)
        self.assertEqual(lease.state()["owner"], "agent")


class SubprocessRunnerTests(unittest.TestCase):
    @patch("desktop.control.input_controller.subprocess.Popen")
    def test_runs_children_under_a_utf8_locale(self, popen):
        # xdotool drops non-ASCII input under a POSIX locale; the runner must
        # hand it a UTF-8 locale regardless of the daemon's environment.
        popen.return_value.wait.return_value = 0
        SubprocessRunner().run(["xdotool", "getmouselocation"])
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["LC_ALL"], "C.UTF-8")
        self.assertEqual(env["LANG"], "C.UTF-8")


if __name__ == "__main__":
    unittest.main()
