"""Host-side unit tests for midi_control.py.

Mirrors test_midi_scene.py's approach: real mido.Message objects drive
dispatch, _open_port is exercised against a patched `mido` module (no real
MIDI hardware touched), and Playlist targets are MagicMock's satisfying only
what MidiControlListener reads (pause/resume/skip/cycle_event, scenes,
request_jump, current) — mirroring test_control_plane.py's _fake_playlist
helper. No FakeAPI/DMA fake needed anywhere here: this module never touches
hardware, only in-process Playlist Events and plain attribute writes.
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

try:
    import mido as _mido

    mido: Any = _mido
    HAVE_MIDI = True
except ImportError:
    mido = None
    HAVE_MIDI = False

from _fakes import (
    FakeMidiDevices,
    FakeMidiPort,
    frozen_throttles,
    logged_exception_type,
    wait_for,
)

from c64cast import _midi
from c64cast.app import config as cfgmod
from c64cast.app import scene_factory
from c64cast.control import midi_control
from c64cast.control.midi_control import (
    MidiControlListener,
    _PadAxis,
    _parse_cc_map,
    _parse_mmc_sysex,
)
from c64cast.control.performance import ClipEvent
from c64cast.control.transport import TransportEvent, TransportSession


def _fake_playlist(name: str, *, scene_count: int = 16) -> Any:
    """A MagicMock'd Playlist satisfying what MidiControlListener reads:
    .name, .scenes (list), .pause/resume/skip/cycle_event (real Events),
    .request_jump(), .current (a scene stand-in with .effect/.source)."""
    pl = mock.MagicMock(name=f"playlist-{name}")
    pl.name = name
    pl.scenes = [mock.MagicMock() for _ in range(scene_count)]
    pl.pause_event = threading.Event()
    pl.resume_event = threading.Event()
    pl.skip_event = threading.Event()
    pl.cycle_event = threading.Event()
    pl.current = mock.MagicMock()
    return pl


class _FakePort:
    """Minimal mido-input stand-in: never yields a message, closes cleanly."""

    def __init__(self) -> None:
        self.closed = False

    def poll(self):
        return None

    def close(self) -> None:
        self.closed = True


class _ScriptedPort:
    """Hands out one queued batch of messages, then nothing — mirrors
    test_midi_scene.py's _ScriptedPort."""

    def __init__(self, batch) -> None:
        self._batch = list(batch)
        self.closed = False

    def poll(self):
        return self._batch.pop(0) if self._batch else None

    def close(self) -> None:
        self.closed = True


class ParseCCMapTests(unittest.TestCase):
    def test_valid_entries_parse(self):
        m = _parse_cc_map(
            [
                {"type": "note", "number": 36, "action": "skip"},
                {"type": "pc", "number": 0, "action": "jump", "scene": 2},
                {"type": "cc", "number": 13, "action": "param", "target": "effect.decay"},
            ]
        )
        self.assertEqual(m[("note", 36)].action, "skip")
        self.assertEqual(m[("pc", 0)].scene, 2)
        self.assertEqual(m[("cc", 13)].target, "effect.decay")

    def test_later_entry_overwrites_earlier_same_key(self):
        m = _parse_cc_map(
            [
                {"type": "note", "number": 36, "action": "skip"},
                {"type": "note", "number": 36, "action": "cycle_style"},
            ]
        )
        self.assertEqual(m[("note", 36)].action, "cycle_style")

    def test_bad_type_rejected(self):
        with self.assertRaises(ValueError):
            _parse_cc_map([{"type": "bogus", "number": 1, "action": "skip"}])

    def test_bad_number_rejected(self):
        with self.assertRaises(ValueError):
            _parse_cc_map([{"type": "cc", "number": 999, "action": "skip"}])

    def test_bad_action_rejected(self):
        with self.assertRaises(ValueError):
            _parse_cc_map([{"type": "cc", "number": 1, "action": "bogus"}])

    def test_jump_without_scene_rejected(self):
        with self.assertRaises(ValueError):
            _parse_cc_map([{"type": "note", "number": 1, "action": "jump"}])

    def test_jump_to_a_negative_or_bool_scene_rejected(self):
        for scene in (-1, True, False):
            with self.subTest(scene=scene), self.assertRaises(ValueError):
                _parse_cc_map([{"type": "note", "number": 1, "action": "jump", "scene": scene}])

    def test_param_without_target_rejected(self):
        with self.assertRaises(ValueError):
            _parse_cc_map([{"type": "cc", "number": 1, "action": "param"}])

    def test_non_dict_entry_rejected(self):
        with self.assertRaises(ValueError):
            _parse_cc_map(["not a dict"])  # type: ignore[list-item]

    def test_mmc_entry_parses(self):
        m = _parse_cc_map([{"type": "mmc", "number": 0x02, "action": "transport.play_pause"}])
        self.assertEqual(m[("mmc", 0x02)].action, "transport.play_pause")

    def test_mmc_bad_command_byte_rejected(self):
        # A syntactically valid 0..127 number that isn't a recognized MMC
        # transport command (0x7F isn't stop/play/ff/rw/record/pause).
        with self.assertRaises(ValueError):
            _parse_cc_map([{"type": "mmc", "number": 0x7F, "action": "transport.stop"}])

    def test_transport_actions_parse(self):
        for action in (
            "transport.play_pause",
            "transport.stop",
            "transport.loop_toggle",
            "transport.rw",
            "transport.ff",
            "transport.jog",
            "transport.record",
        ):
            m = _parse_cc_map([{"type": "note", "number": 60, "action": action}])
            self.assertEqual(m[("note", 60)].action, action)

    def test_loop_slot_parses_with_slot(self):
        m = _parse_cc_map([{"type": "note", "number": 60, "action": "loop_slot", "slot": 3}])
        self.assertEqual(m[("note", 60)].action, "loop_slot")
        self.assertEqual(m[("note", 60)].slot, 3)

    def test_loop_slot_without_slot_rejected(self):
        with self.assertRaises(ValueError):
            _parse_cc_map([{"type": "note", "number": 60, "action": "loop_slot"}])

    def test_loop_slot_zero_rejected(self):
        with self.assertRaises(ValueError):
            _parse_cc_map([{"type": "note", "number": 60, "action": "loop_slot", "slot": 0}])

    def test_loop_slot_negative_rejected(self):
        with self.assertRaises(ValueError):
            _parse_cc_map([{"type": "note", "number": 60, "action": "loop_slot", "slot": -1}])

    def test_jog_mode_abs_and_rel_accepted(self):
        for mode in ("abs", "rel"):
            m = _parse_cc_map(
                [{"type": "cc", "number": 20, "action": "transport.jog", "mode": mode}]
            )
            self.assertEqual(m[("cc", 20)].mode, mode)

    def test_jog_omitted_mode_stored_as_none(self):
        # None -> "rel" default is applied at dispatch time, not parse time.
        m = _parse_cc_map([{"type": "cc", "number": 20, "action": "transport.jog"}])
        self.assertIsNone(m[("cc", 20)].mode)

    def test_jog_bad_mode_rejected(self):
        with self.assertRaises(ValueError):
            _parse_cc_map(
                [{"type": "cc", "number": 20, "action": "transport.jog", "mode": "sideways"}]
            )


class MmcSysexParseTests(unittest.TestCase):
    def test_recognized_command_returns_byte(self):
        self.assertEqual(_parse_mmc_sysex((0x7F, 0x7F, 0x06, 0x02)), 0x02)  # play

    def test_device_byte_is_wildcarded(self):
        # Any device byte (not just the 0x7F "all devices" broadcast) matches.
        self.assertEqual(_parse_mmc_sysex((0x7F, 0x05, 0x06, 0x01)), 0x01)  # stop

    def test_unrecognized_command_returns_none(self):
        self.assertIsNone(_parse_mmc_sysex((0x7F, 0x7F, 0x06, 0x7E)))

    def test_non_mmc_frame_returns_none(self):
        self.assertIsNone(_parse_mmc_sysex((0x41, 0x10, 0x42)))  # some other SysEx

    def test_wrong_length_returns_none(self):
        self.assertIsNone(_parse_mmc_sysex((0x7F, 0x7F, 0x06)))


class MidiActionChoicesDriftTest(unittest.TestCase):
    """midi_control.py's runtime vocabulary and config.py's cc_map validation
    vocabulary must agree (config stays import-light and keeps its own copy —
    see both modules' docstrings), so a new action/type added to one always
    gets added to the other."""

    def test_actions_match(self):
        self.assertEqual(set(midi_control._ACTIONS), set(cfgmod._MIDI_ACTION_CHOICES))

    def test_cc_types_match(self):
        self.assertEqual(set(midi_control._CC_TYPES), set(cfgmod._MIDI_CC_TYPE_CHOICES))

    def test_mmc_commands_match(self):
        self.assertEqual(midi_control._MMC_COMMANDS, set(cfgmod._MIDI_MMC_COMMAND_CHOICES))

    def test_actions_refusing_latching_match(self):
        self.assertEqual(
            set(midi_control._NO_LATCHING_ACTIONS), set(cfgmod._MIDI_NO_LATCHING_ACTION_CHOICES)
        )

    def test_mouse_move_scale_bounds_match(self):
        self.assertEqual(midi_control._PAD_MAX_SCALE, cfgmod._MIDI_MOUSE_MAX_SCALE)
        self.assertEqual(midi_control._PAD_DEFAULT_SCALE, cfgmod._MIDI_MOUSE_DEFAULT_SCALE)


@unittest.skipUnless(HAVE_MIDI, "mido not installed (midi extra)")
class _MidiControlTestCase(unittest.TestCase):
    pass


class DispatchActionTests(_MidiControlTestCase):
    """Direct _dispatch() calls, no thread — mirrors test_midi_scene.py's
    ControlChangeTests / HandleMsgDispatchTests style."""

    def _listener(self, cc_map, **kwargs) -> tuple[MidiControlListener, Any]:
        pl = _fake_playlist("system")
        listener = MidiControlListener({"system": pl}, cc_map, **kwargs)
        return listener, pl

    def test_note_on_dispatches_skip(self):
        listener, pl = self._listener([{"type": "note", "number": 36, "action": "skip"}])
        listener._dispatch(mido.Message("note_on", note=36, velocity=100))
        self.assertTrue(pl.skip_event.is_set())

    def test_note_on_dispatches_cycle_style(self):
        listener, pl = self._listener([{"type": "note", "number": 37, "action": "cycle_style"}])
        listener._dispatch(mido.Message("note_on", note=37, velocity=100))
        self.assertTrue(pl.cycle_event.is_set())

    def test_toggle_pause_sets_pause_when_not_paused(self):
        listener, pl = self._listener([{"type": "note", "number": 38, "action": "toggle_pause"}])
        listener._dispatch(mido.Message("note_on", note=38, velocity=100))
        self.assertTrue(pl.pause_event.is_set())
        self.assertFalse(pl.resume_event.is_set())

    def test_toggle_pause_sets_resume_when_paused(self):
        listener, pl = self._listener([{"type": "note", "number": 38, "action": "toggle_pause"}])
        pl.pause_event.set()
        listener._dispatch(mido.Message("note_on", note=38, velocity=100))
        self.assertTrue(pl.resume_event.is_set())

    def test_note_on_dispatches_jump(self):
        listener, pl = self._listener(
            [{"type": "note", "number": 40, "action": "jump", "scene": 3}]
        )
        listener._dispatch(mido.Message("note_on", note=40, velocity=100))
        pl.request_jump.assert_called_once_with(3, skip_interstitial=True)

    def test_jump_transition_interstitial_passes_skip_interstitial_false(self):
        listener, pl = self._listener(
            [{"type": "note", "number": 40, "action": "jump", "scene": 3}],
            jump_transition="interstitial",
        )
        listener._dispatch(mido.Message("note_on", note=40, velocity=100))
        pl.request_jump.assert_called_once_with(3, skip_interstitial=False)

    def test_jump_out_of_range_scene_is_noop(self):
        listener, pl = self._listener(
            [{"type": "note", "number": 40, "action": "jump", "scene": 99}]
        )
        listener._dispatch(mido.Message("note_on", note=40, velocity=100))
        pl.request_jump.assert_not_called()

    def test_program_change_dispatches_jump(self):
        listener, pl = self._listener([{"type": "pc", "number": 5, "action": "jump", "scene": 5}])
        listener._dispatch(mido.Message("program_change", program=5))
        pl.request_jump.assert_called_once_with(5, skip_interstitial=True)

    def test_note_off_never_dispatches(self):
        listener, pl = self._listener([{"type": "note", "number": 36, "action": "skip"}])
        listener._dispatch(mido.Message("note_off", note=36))
        self.assertFalse(pl.skip_event.is_set())

    def test_note_on_velocity_zero_never_dispatches(self):
        listener, pl = self._listener([{"type": "note", "number": 36, "action": "skip"}])
        listener._dispatch(mido.Message("note_on", note=36, velocity=0))
        self.assertFalse(pl.skip_event.is_set())

    def test_unmapped_message_is_noop(self):
        listener, pl = self._listener([{"type": "note", "number": 36, "action": "skip"}])
        listener._dispatch(mido.Message("note_on", note=99, velocity=100))
        self.assertFalse(pl.skip_event.is_set())


class JoystickDispatchTests(_MidiControlTestCase):
    """The joystick action holds a direction while the note is down, on the
    current scene's inject_joystick, and is refused when malformed."""

    def _listener(self, entry) -> tuple[MidiControlListener, Any]:
        pl = _fake_playlist("system")
        return MidiControlListener({"system": pl}, [entry]), pl

    def test_note_on_presses_and_note_off_releases(self):
        listener, pl = self._listener(
            {"type": "note", "number": 50, "action": "joystick", "input": "fire"}
        )
        listener._dispatch(mido.Message("note_on", note=50, velocity=100))
        listener._dispatch(mido.Message("note_off", note=50))
        self.assertEqual(
            pl.current.inject_joystick.call_args_list,
            [mock.call(2, "fire", True), mock.call(2, "fire", False)],
        )

    def test_port_is_passed_through(self):
        listener, pl = self._listener(
            {"type": "note", "number": 50, "action": "joystick", "input": "up", "port": 1}
        )
        listener._dispatch(mido.Message("note_on", note=50, velocity=100))
        pl.current.inject_joystick.assert_called_once_with(1, "up", True)

    def test_scene_without_injection_is_a_noop(self):
        listener, pl = self._listener(
            {"type": "note", "number": 50, "action": "joystick", "input": "up"}
        )
        pl.current = object()
        listener._dispatch(mido.Message("note_on", note=50, velocity=100))  # must not raise

    def test_cc_presses_at_64_and_up_and_releases_below(self):
        listener, pl = self._listener(
            {"type": "cc", "number": 20, "action": "joystick", "input": "fire"}
        )
        for value in (127, 0, 64, 63):
            listener._dispatch(mido.Message("control_change", control=20, value=value))
        self.assertEqual(
            pl.current.inject_joystick.call_args_list,
            [
                mock.call(2, "fire", True),
                mock.call(2, "fire", False),
                mock.call(2, "fire", True),
                mock.call(2, "fire", False),
            ],
        )

    def test_malformed_entries_are_refused(self):
        for entry in (
            {"type": "note", "number": 50, "action": "joystick"},
            {"type": "note", "number": 50, "action": "joystick", "input": "up", "port": 0},
            {"type": "note", "number": 50, "action": "joystick", "input": "up", "port": True},
            {"type": "pc", "number": 50, "action": "joystick", "input": "up"},
            {"type": "mmc", "number": 2, "action": "joystick", "input": "up"},
        ):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                _parse_cc_map([entry])


class CcButtonTests(_MidiControlTestCase):
    """A cc on a button-style action: 64 and up is a press, anything lower a
    release, unless the entry is `latching`, where every message is a press."""

    def _listener(self, action, **extra) -> tuple[MidiControlListener, Any]:
        pl = _fake_playlist("system")
        entry = {"type": "cc", "number": 20, "action": action, **extra}
        return MidiControlListener({"system": pl}, [entry]), pl

    def _send(self, listener, *values) -> None:
        for value in values:
            listener._dispatch(mido.Message("control_change", control=20, value=value))

    def test_a_momentary_button_skips_once(self):
        listener, pl = self._listener("skip")
        self._send(listener, 127)
        self.assertTrue(pl.skip_event.is_set())
        pl.skip_event.clear()
        self._send(listener, 0)
        self.assertFalse(pl.skip_event.is_set())

    def test_the_press_threshold_is_64(self):
        listener, pl = self._listener("skip")
        self._send(listener, 63)
        self.assertFalse(pl.skip_event.is_set())
        self._send(listener, 64)
        self.assertTrue(pl.skip_event.is_set())

    def test_a_momentary_button_toggles_pause_once(self):
        listener, pl = self._listener("toggle_pause")
        self._send(listener, 127, 0)
        self.assertTrue(pl.pause_event.is_set())
        self.assertFalse(pl.resume_event.is_set())

    def test_letting_go_of_ff_or_rw_ends_the_scrub(self):
        for verb in ("ff", "rw"):
            with self.subTest(verb=verb):
                listener, pl = self._listener(f"transport.{verb}")
                pl.transport = TransportSession()
                pl.on_card = False
                pl.current.transport_position.return_value = 50.0
                self._send(listener, 127)
                pl.transport.tick(pl, 1.0)
                pl.transport.tick(pl, 1.1)
                pl.current.transport_scrub.assert_called_once()
                self._send(listener, 0)
                pl.transport.tick(pl, 1.2)
                pl.current.transport_scrub.assert_called_once()

    def test_record_and_stop_enqueue_their_release(self):
        for verb in ("record", "stop"):
            with self.subTest(verb=verb):
                listener, pl = self._listener(f"transport.{verb}")
                self._send(listener, 127, 0)
                self.assertEqual(
                    [c.args[0].pressed for c in pl.transport.enqueue.call_args_list],
                    [True, False],
                )

    def test_a_clip_button_enqueues_its_release(self):
        listener, pl = self._listener("clip_launch", slot=2)
        self._send(listener, 127, 0)
        self.assertEqual(
            [c.args[0] for c in pl.performance.enqueue.call_args_list],
            [ClipEvent(slot=2, pressed=True), ClipEvent(slot=2, pressed=False)],
        )

    def test_a_latching_button_acts_on_every_press(self):
        listener, pl = self._listener("jump", scene=3, latching=True)
        self._send(listener, 127, 0)
        self.assertEqual(pl.request_jump.call_count, 2)

    def test_a_latching_stop_or_clip_never_releases(self):
        listener, pl = self._listener("transport.stop", latching=True)
        self._send(listener, 127, 0)
        self.assertEqual(
            [c.args[0].pressed for c in pl.transport.enqueue.call_args_list], [True, True]
        )
        listener, pl = self._listener("clip_launch", slot=2, latching=True)
        self._send(listener, 127, 0)
        self.assertEqual(
            [c.args[0].pressed for c in pl.performance.enqueue.call_args_list], [True, True]
        )

    def test_a_jog_below_64_still_moves(self):
        listener, pl = self._listener("transport.jog")
        self._send(listener, 1)
        pl.transport.enqueue.assert_called_once_with(
            TransportEvent(action="jog", pressed=True, value=1, mode="rel")
        )


class LatchingValidationTests(unittest.TestCase):
    """The runtime parser and the config validator accept and refuse the same
    `latching` entries."""

    def _check_both(self, entry) -> None:
        _parse_cc_map([entry])
        scene_factory.validate_midi_control_cfg(cfgmod.MidiControlCfg(enabled=True, cc_map=[entry]))

    def _assert_both_refuse(self, entry, message) -> None:
        with self.assertRaisesRegex(ValueError, message):
            _parse_cc_map([entry])
        with self.assertRaisesRegex(cfgmod.ConfigError, message):
            scene_factory.validate_midi_control_cfg(
                cfgmod.MidiControlCfg(enabled=True, cc_map=[entry])
            )

    def test_accepted_on_a_cc_button_and_off_by_default(self):
        entry = {"type": "cc", "number": 20, "action": "skip"}
        self.assertFalse(_parse_cc_map([entry])[("cc", 20)].latching)
        self._check_both({**entry, "latching": True})
        self.assertTrue(_parse_cc_map([{**entry, "latching": True}])[("cc", 20)].latching)

    def test_false_is_the_default_and_goes_with_anything(self):
        self._check_both({"type": "note", "number": 20, "action": "skip", "latching": False})
        self._check_both({"type": "cc", "number": 20, "action": "transport.ff", "latching": False})

    def test_not_a_boolean_is_refused(self):
        for value in (1, "yes", None):
            with self.subTest(value=value):
                self._assert_both_refuse(
                    {"type": "cc", "number": 20, "action": "skip", "latching": value},
                    "latching must be true or false",
                )

    def test_only_a_cc_can_latch(self):
        for kind, number in (("note", 20), ("pc", 20), ("mmc", 1)):
            with self.subTest(kind=kind):
                self._assert_both_refuse(
                    {"type": kind, "number": number, "action": "skip", "latching": True},
                    "latching = true needs type 'cc'",
                )

    def test_actions_that_follow_the_value_or_need_a_release_are_refused(self):
        entries: tuple[dict[str, Any], ...] = (
            {"action": "param", "target": "effect.decay"},
            {"action": "transport.jog"},
            {"action": "mouse_move", "axis": "x"},
            {"action": "transport.rw"},
            {"action": "transport.ff"},
            {"action": "joystick", "input": "fire"},
            {"action": "mouse_button", "input": "left"},
        )
        self.assertEqual({e["action"] for e in entries}, set(midi_control._NO_LATCHING_ACTIONS))
        for entry in entries:
            with self.subTest(action=entry["action"]):
                self._assert_both_refuse(
                    {"type": "cc", "number": 20, "latching": True, **entry},
                    "does not take latching = true",
                )


class PadAxisTest(unittest.TestCase):
    """An XY pad axis reports absolute positions; the pointer follows their
    change, and a change no stroke makes re-anchors instead of moving."""

    def _steps(self, values_at):
        axis = _PadAxis()
        return [axis.step(value, at) for value, at in values_at]

    def test_a_stroke_moves_by_each_change(self):
        self.assertEqual(
            self._steps([(60, 0.0), (64, 0.01), (70, 0.02), (69, 0.03)]), [0, 4, 6, -1]
        )

    def test_the_first_touch_only_anchors(self):
        self.assertEqual(self._steps([(100, 5.0)]), [0])

    def test_a_jump_too_large_for_a_stroke_re_anchors(self):
        limit = midi_control._PAD_STROKE_MAX_STEP
        self.assertEqual(
            self._steps([(0, 0.0), (limit, 0.01), (limit * 2 + 1, 0.02), (limit * 2 + 3, 0.03)]),
            [0, limit, 0, 2],
        )

    def test_a_touch_down_elsewhere_after_a_lift_moves_nothing(self):
        quiet = midi_control._PAD_QUIET_S
        creep = midi_control._PAD_CREEP_MAX_STEP
        self.assertEqual(
            self._steps(
                [(60, 0.0), (61, 0.01), (61 + creep + 1, 0.01 + quiet), (70, 0.02 + quiet)]
            ),
            [0, 1, 0, 70 - (61 + creep + 1)],
        )

    def test_a_slow_drag_keeps_moving(self):
        quiet = midi_control._PAD_QUIET_S
        self.assertEqual(
            self._steps([(60, 0.0), (61, quiet), (62, 2 * quiet), (60, 3 * quiet)]), [0, 1, 1, -2]
        )


class MouseDispatchTests(_MidiControlTestCase):
    """mouse_button holds a button like joystick holds a direction;
    mouse_move turns an XY pad's cc into motion on the current scene."""

    X = {"type": "cc", "number": 12, "action": "mouse_move", "axis": "x"}
    Y = {"type": "cc", "number": 13, "action": "mouse_move", "axis": "y"}

    def _listener(self, *entries) -> tuple[MidiControlListener, Any]:
        pl = _fake_playlist("system")
        return MidiControlListener({"system": pl}, list(entries)), pl

    def _cc(self, listener, number, *values):
        for value in values:
            listener._dispatch(mido.Message("control_change", control=number, value=value))

    def test_note_on_presses_and_note_off_releases_a_button(self):
        listener, pl = self._listener(
            {"type": "note", "number": 50, "action": "mouse_button", "input": "left"}
        )
        listener._dispatch(mido.Message("note_on", note=50, velocity=100))
        listener._dispatch(mido.Message("note_off", note=50))
        self.assertEqual(
            pl.current.inject_mouse_button.call_args_list,
            [mock.call("left", True), mock.call("left", False)],
        )

    def test_a_cc_button_presses_at_64_and_up(self):
        listener, pl = self._listener(
            {"type": "cc", "number": 20, "action": "mouse_button", "input": "right"}
        )
        self._cc(listener, 20, 127, 0)
        self.assertEqual(
            pl.current.inject_mouse_button.call_args_list,
            [mock.call("right", True), mock.call("right", False)],
        )

    def test_x_moves_right_and_y_moves_up_the_screen_by_scale(self):
        listener, pl = self._listener(self.X, self.Y)
        self._cc(listener, 12, 60, 65)
        self._cc(listener, 13, 60, 65)
        self.assertEqual(
            pl.current.inject_mouse_motion.call_args_list,
            [mock.call(10.0, 0.0), mock.call(0.0, -10.0)],
        )

    def test_scale_and_invert_apply_per_axis(self):
        listener, pl = self._listener(
            {**self.X, "scale": 0.5, "invert": True}, {**self.Y, "invert": True}
        )
        self._cc(listener, 12, 60, 65)
        self._cc(listener, 13, 60, 65)
        self.assertEqual(
            pl.current.inject_mouse_motion.call_args_list,
            [mock.call(-2.5, 0.0), mock.call(0.0, 10.0)],
        )

    def test_the_axes_anchor_independently(self):
        listener, pl = self._listener(self.X, self.Y)
        self._cc(listener, 12, 60)
        self._cc(listener, 13, 10)
        self._cc(listener, 12, 61)
        pl.current.inject_mouse_motion.assert_called_once_with(2.0, 0.0)

    def test_a_scene_without_a_mouse_still_tracks_the_pad(self):
        listener, pl = self._listener(self.X)
        launcher = pl.current
        pl.current = object()
        self._cc(listener, 12, 60, 64)
        pl.current = launcher
        self._cc(listener, 12, 66)
        launcher.inject_mouse_motion.assert_called_once_with(4.0, 0.0)

    def test_a_held_button_is_released_when_the_port_disappears(self):
        listener, pl = self._listener(
            {"type": "note", "number": 50, "action": "mouse_button", "input": "left"}
        )
        listener._opened_port_name = "Pads MIDI 1"
        listener._dispatch(mido.Message("note_on", note=50, velocity=100))
        with (
            mock.patch.object(_midi, "mido") as fake,
            self.assertLogs("c64cast.control.midi_control", level="WARNING"),
        ):
            fake.get_input_names.return_value = []
            listener._port_watch.check()
        pl.current.inject_mouse_button.assert_called_with("left", False)

    def test_malformed_entries_are_refused(self):
        for entry in (
            {"type": "note", "number": 50, "action": "mouse_button"},
            {"type": "note", "number": 50, "action": "mouse_button", "input": "fire"},
            {"type": "pc", "number": 50, "action": "mouse_button", "input": "left"},
            {"type": "note", "number": 12, "action": "mouse_move", "axis": "x"},
            {"type": "cc", "number": 12, "action": "mouse_move"},
            {"type": "cc", "number": 12, "action": "mouse_move", "axis": "z"},
            {**self.X, "scale": 0},
            {**self.X, "scale": -1.0},
            {**self.X, "scale": 16.5},
            {**self.X, "scale": True},
            {**self.X, "scale": "2"},
            {**self.X, "invert": 1},
        ):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                _parse_cc_map([entry])

    def test_the_largest_scale_is_accepted(self):
        mapping = _parse_cc_map([{**self.X, "scale": 16}])[("cc", 12)]
        self.assertEqual(mapping.scale, 16.0)

    def test_a_joystick_on_port_1_cannot_be_mapped_with_the_mouse(self):
        joystick = {"type": "note", "number": 40, "action": "joystick", "input": "up"}
        for mouse in (
            self.X,
            {"type": "note", "number": 50, "action": "mouse_button", "input": "left"},
        ):
            with self.subTest(mouse=mouse):
                with self.assertRaises(ValueError):
                    _parse_cc_map([{**joystick, "port": 1}, mouse])
                _parse_cc_map([{**joystick, "port": 2}, mouse])
                _parse_cc_map([joystick, mouse])


class UnpluggedControllerTests(_MidiControlTestCase):
    """rtmidi reports an unplugged controller only by dropping its port from
    the input list: `poll()` reads a queue nothing fills any more, so it goes
    quiet rather than raising, and a held joystick pad never sends its
    release."""

    PORT = "Pads MIDI 1"
    FIRE = {"type": "note", "number": 50, "action": "joystick", "input": "fire"}

    def _listener(self, entry=None) -> tuple[MidiControlListener, Any]:
        pl = _fake_playlist("system")
        listener = MidiControlListener({"system": pl}, [entry or self.FIRE])
        listener._opened_port_name = self.PORT
        return listener, pl

    def _watch(self, listener, names) -> None:
        with mock.patch.object(_midi, "mido") as fake:
            fake.get_input_names.return_value = names
            listener._port_watch.check()

    def test_a_held_direction_is_released_when_the_port_disappears(self):
        listener, pl = self._listener()
        listener._dispatch(mido.Message("note_on", note=50, velocity=100))
        with self.assertLogs("c64cast.control.midi_control", level="WARNING") as logs:
            self._watch(listener, ["IAC Driver Bus 1"])
        self.assertEqual(
            pl.current.inject_joystick.call_args_list,
            [mock.call(2, "fire", True), mock.call(2, "fire", False)],
        )
        self.assertIn(self.PORT, logs.output[0])

    def test_a_held_cc_direction_is_released_too(self):
        listener, pl = self._listener(
            {"type": "cc", "number": 20, "action": "joystick", "input": "up", "port": 1}
        )
        listener._dispatch(mido.Message("control_change", control=20, value=127))
        with self.assertLogs("c64cast.control.midi_control", level="WARNING"):
            self._watch(listener, [])
        pl.current.inject_joystick.assert_called_with(1, "up", False)

    def test_a_held_scrub_stops_even_on_a_later_scene(self):
        for kind, press in (
            ("note", mido.Message("note_on", note=50, velocity=100)),
            ("cc", mido.Message("control_change", control=50, value=127)),
        ):
            with self.subTest(kind=kind):
                listener, pl = self._listener(
                    {"type": kind, "number": 50, "action": "transport.ff"}
                )
                pl.transport = TransportSession()
                pl.on_card = False
                listener._dispatch(press)
                pl.transport.tick(pl, 1.0)
                pl.current = mock.MagicMock()
                pl.current.transport_position.return_value = 50.0
                with self.assertLogs("c64cast.control.midi_control", level="WARNING"):
                    self._watch(listener, [])
                pl.transport.tick(pl, 1.1)
                pl.current.transport_scrub.assert_not_called()

    def test_a_held_clip_pad_is_released(self):
        listener, pl = self._listener(
            {"type": "note", "number": 50, "action": "clip_launch", "slot": 2}
        )
        listener._dispatch(mido.Message("note_on", note=50, velocity=100))
        with self.assertLogs("c64cast.control.midi_control", level="WARNING"):
            self._watch(listener, [])
        self.assertEqual(
            [c.args[0] for c in pl.performance.enqueue.call_args_list],
            [ClipEvent(slot=2, pressed=True), ClipEvent(slot=2, pressed=False)],
        )

    def test_a_present_port_releases_nothing(self):
        listener, pl = self._listener()
        listener._dispatch(mido.Message("note_on", note=50, velocity=100))
        self._watch(listener, [self.PORT])
        pl.current.inject_joystick.assert_called_once_with(2, "fire", True)

    def test_a_direction_already_let_go_is_not_released_again(self):
        listener, pl = self._listener()
        listener._dispatch(mido.Message("note_on", note=50, velocity=100))
        listener._dispatch(mido.Message("note_off", note=50))
        with self.assertLogs("c64cast.control.midi_control", level="WARNING"):
            self._watch(listener, [])
        self.assertEqual(pl.current.inject_joystick.call_count, 2)

    def test_a_scene_that_has_since_changed_is_left_alone(self):
        listener, pl = self._listener()
        listener._dispatch(mido.Message("note_on", note=50, velocity=100))
        torn_down = pl.current
        pl.current = mock.MagicMock()
        with self.assertLogs("c64cast.control.midi_control", level="WARNING"):
            self._watch(listener, [])
        torn_down.inject_joystick.assert_called_once_with(2, "fire", True)
        pl.current.inject_joystick.assert_not_called()

    def test_the_loss_is_reported_once(self):
        listener, _pl = self._listener()
        with self.assertLogs("c64cast.control.midi_control", level="WARNING") as logs:
            self._watch(listener, [])
            self._watch(listener, [])
        self.assertEqual(len(logs.output), 1)

    def test_the_running_listener_releases_on_its_own(self):
        names = [self.PORT]
        released = threading.Event()
        with (
            mock.patch.object(_midi, "mido") as fake,
            mock.patch.object(_midi, "PORT_WATCH_INTERVAL_S", 0.01),
            self.assertLogs("c64cast.control.midi_control", level="WARNING"),
        ):
            fake.get_input_names.side_effect = lambda: list(names)
            listener, pl = self._listener()
            pl.current.inject_joystick.side_effect = lambda _port, _inp, pressed: (
                None if pressed else released.set()
            )
            listener._open_port = lambda: setattr(listener, "_midi_port", _FakePort())
            listener.start()
            self.addCleanup(listener.stop)
            listener._dispatch(mido.Message("note_on", note=50, velocity=100))
            names.clear()
            self.assertTrue(released.wait(2.0))


class ReplugTests(_MidiControlTestCase):
    """A controller unplugged and plugged back in mid-performance must not need
    a restart, on any platform: the reader reopens its port when it comes back."""

    PORT = "Pads MIDI 1"
    LOG = "c64cast.control.midi_control"
    BEFORE = mido.Message("note_on", note=36, velocity=100) if HAVE_MIDI else None
    AFTER = mido.Message("note_on", note=37, velocity=100) if HAVE_MIDI else None

    def _running_reader(self, devices: FakeMidiDevices, old: FakeMidiPort):
        listener = MidiControlListener({"system": _fake_playlist("system")}, [])
        listener._opened_port_name = self.PORT
        listener._midi_port = old
        seen: list[Any] = []
        listener._dispatch = seen.append  # type: ignore[method-assign]
        patcher = devices.patch()
        patcher.start()
        self.addCleanup(patcher.stop)
        listener._reader_poll.start()
        self.addCleanup(listener.stop)
        self.assertTrue(wait_for(lambda: seen == [self.BEFORE]))
        return listener, seen

    def _replug(self, listener, devices: FakeMidiDevices) -> None:
        with self.assertLogs(self.LOG, level="WARNING"):
            devices.unplug(listener._port_watch)
        devices.replug(listener._port_watch)

    def test_the_reader_reads_the_reopened_port_and_closes_the_old_one(self):
        old, fresh = FakeMidiPort(self.BEFORE), FakeMidiPort(self.AFTER)
        devices = FakeMidiDevices(self.PORT, [fresh])
        listener, seen = self._running_reader(devices, old)
        with self.assertLogs(self.LOG, level="INFO") as logs:
            self._replug(listener, devices)
            self.assertTrue(wait_for(lambda: seen == [self.BEFORE, self.AFTER]), seen)
        self.assertIn("reconnected", logs.output[-1])
        self.assertEqual(devices.opened, [self.PORT])
        self.assertTrue(old.closed)
        self.assertFalse(old.polled_after_close)
        self.assertIs(listener._midi_port, fresh)
        listener.stop()
        self.assertTrue(fresh.closed)

    def test_a_failed_reopen_is_retried_on_the_next_return(self):
        old, fresh = FakeMidiPort(self.BEFORE), FakeMidiPort(self.AFTER)
        devices = FakeMidiDevices(self.PORT, [OSError("gone again"), fresh])
        listener, seen = self._running_reader(devices, old)
        with self.assertLogs(self.LOG, level="WARNING") as logs:
            self._replug(listener, devices)
            self.assertTrue(wait_for(lambda: len(logs.output) == 1))
        self.assertIn("plug it in again to retry", logs.output[0])
        self.assertIsNone(listener._midi_port)
        self.assertTrue(old.closed)

        with self.assertLogs(self.LOG, level="INFO"):
            self._replug(listener, devices)
            self.assertTrue(wait_for(lambda: seen == [self.BEFORE, self.AFTER]), seen)
        self.assertEqual(devices.opened, [self.PORT, self.PORT])
        self.assertIs(listener._midi_port, fresh)

    def test_the_led_output_is_reopened_on_the_feedback_thread(self):
        pl = _perf_playlist("a", clip_pads=[("note", 60, 1)], active=1)
        listener = MidiControlListener({"a": pl}, [], feedback_enabled=True)
        listener._opened_port_name = self.PORT
        listener._build_led_pad_lists()
        old, fresh = FakeMidiPort(), FakeMidiPort()
        listener._out_port, listener._out_port_name = old, "Pads Out"
        devices = FakeMidiDevices(self.PORT, [fresh])
        patcher = devices.patch()
        patcher.start()
        self.addCleanup(patcher.stop)
        listener._feedback_poll.start()
        self.addCleanup(listener.stop)
        self.assertTrue(wait_for(lambda: len(old.sent) == 1))
        with self.assertLogs(self.LOG, level="INFO") as logs:
            self._replug(listener, devices)
            self.assertTrue(wait_for(lambda: listener._out_port is fresh))
        self.assertIn("MIDI output 'Pads Out' is back; reconnected", logs.output[-1])
        self.assertEqual(devices.opened, ["Pads Out"])
        self.assertTrue(old.closed)
        pl.performance.active_slot = None
        self.assertTrue(wait_for(lambda: len(fresh.sent) == 1))
        self.assertEqual(len(old.sent), 1)

    PULSE = mido.Message("clock") if HAVE_MIDI else None
    START = mido.Message("start") if HAVE_MIDI else None

    def _running_clock_reader(self, devices: FakeMidiDevices, old: FakeMidiPort):
        listener = MidiControlListener({"system": _fake_playlist("system")}, [])
        listener._opened_port_name = self.PORT
        listener._clock_port, listener._clock_port_match = old, devices.name
        fed: list[Any] = []
        listener._feed_tempo = fed.append  # type: ignore[method-assign]
        patcher = devices.patch()
        patcher.start()
        self.addCleanup(patcher.stop)
        listener._clock_poll.start()
        self.addCleanup(listener.stop)
        self.assertTrue(wait_for(lambda: fed == [self.PULSE]))
        return listener, fed

    def test_the_clock_reader_reads_the_reopened_clock_port(self):
        pulse, start = self.PULSE, self.START
        old, fresh = FakeMidiPort(pulse), FakeMidiPort(start)
        devices = FakeMidiDevices("DAW Clock", [fresh])
        listener, fed = self._running_clock_reader(devices, old)
        watch = listener._clock_port_watch
        with self.assertLogs(self.LOG, level="WARNING") as gone:
            devices.unplug(watch)
        self.assertIn("MIDI port 'DAW Clock' is gone", gone.output[0])
        with self.assertLogs(self.LOG, level="INFO") as logs:
            devices.replug(watch)
            self.assertTrue(wait_for(lambda: fed == [pulse, start]), fed)
        self.assertIn("MIDI port 'DAW Clock' is back; reconnected", logs.output[-1])
        self.assertEqual(devices.opened, ["DAW Clock"])
        self.assertTrue(old.closed)
        self.assertFalse(old.polled_after_close)
        self.assertIs(listener._clock_port, fresh)
        listener.stop()
        self.assertTrue(fresh.closed)

    def test_a_failed_clock_port_reopen_is_retried_on_the_next_return(self):
        old, fresh = FakeMidiPort(self.PULSE), FakeMidiPort(self.START)
        devices = FakeMidiDevices("DAW Clock", [OSError("gone again"), fresh])
        listener, fed = self._running_clock_reader(devices, old)
        watch = listener._clock_port_watch
        with self.assertLogs(self.LOG, level="WARNING") as logs:
            devices.unplug(watch)
            devices.replug(watch)
            self.assertTrue(wait_for(lambda: len(logs.output) == 2))
        self.assertIn("plug it in again to retry", logs.output[1])
        self.assertIsNone(listener._clock_port)

        with self.assertLogs(self.LOG, level="INFO"):
            devices.unplug(watch)
            devices.replug(watch)
            self.assertTrue(wait_for(lambda: fed == [self.PULSE, self.START]), fed)
        self.assertEqual(devices.opened, ["DAW Clock", "DAW Clock"])
        self.assertIs(listener._clock_port, fresh)


class ClockPortWatchTests(_MidiControlTestCase):
    """The dedicated clock port is watched only when it is a port of its own."""

    def _start(self, names: list[str], clock_port: str) -> tuple[MidiControlListener, list[str]]:
        fake = self.fake = mock.MagicMock()
        fake.get_input_names.return_value = names
        opened: list[str] = []
        fake.open_input.side_effect = lambda n: opened.append(n) or FakeMidiPort()
        listener = MidiControlListener(
            {"system": _fake_playlist("system")}, [], port=names[0], clock_port=clock_port
        )
        self.addCleanup(listener.stop)
        with (
            mock.patch.object(_midi, "mido", fake),
            mock.patch.object(midi_control, "mido", fake),
            self.assertLogs("c64cast.control.midi_control", level="INFO"),
        ):
            listener.start()
        return listener, opened

    def test_a_clock_port_of_its_own_gets_its_own_watch(self):
        listener, opened = self._start(["Pads", "DAW Clock"], "clock")
        self.assertEqual(opened, ["Pads", "DAW Clock"])
        self.assertTrue(listener._clock_port_watch.is_running())
        with (
            mock.patch.object(_midi, "mido", self.fake),
            self.assertNoLogs("c64cast.control.midi_control", level="WARNING"),
        ):
            listener._clock_port_watch.check()

    def test_a_clock_port_that_is_the_control_port_is_neither_reopened_nor_watched(self):
        listener, opened = self._start(["Pads"], "pads")
        self.assertEqual(opened, ["Pads"])
        self.assertIsNone(listener._clock_port)
        self.assertFalse(listener._clock_port_watch.is_running())


class ScrubFromAControlWithNoReleaseTests(_MidiControlTestCase):
    """MMC and program change send one message per press and nothing on letting
    go, so the second press is the only thing that can end their rw/ff."""

    CC_MAP = [
        {"type": "mmc", "number": 0x05, "action": "transport.rw"},
        {"type": "mmc", "number": 0x04, "action": "transport.ff"},
        {"type": "pc", "number": 7, "action": "transport.ff"},
        {"type": "note", "number": 43, "action": "transport.ff"},
    ]
    MMC_RW = mido.Message("sysex", data=(0x7F, 0x7F, 0x06, 0x05))
    MMC_FF = mido.Message("sysex", data=(0x7F, 0x7F, 0x06, 0x04))
    PC_FF = mido.Message("program_change", program=7)
    NOTE_FF = mido.Message("note_on", note=43, velocity=100)
    NOTE_FF_UP = mido.Message("note_off", note=43)

    def setUp(self) -> None:
        super().setUp()
        self.pl = _fake_playlist("system")
        self.pl.transport = TransportSession()
        self.pl.on_card = False
        self.pl.current = self._scene()
        self.listener = MidiControlListener({"system": self.pl}, self.CC_MAP)
        self.now = 1.0
        self._tick()

    @staticmethod
    def _scene() -> Any:
        scene = mock.MagicMock()
        scene.transport_position.return_value = 50.0
        return scene

    def _tick(self) -> None:
        self.now += 0.1
        self.pl.transport.tick(self.pl, self.now)

    def _press(self, msg) -> None:
        self.listener._dispatch(msg)
        self._tick()

    def _direction(self) -> int:
        """-1 rewinding, 1 fast-forwarding, 0 still, over the next frame."""
        scrub = self.pl.current.transport_scrub
        scrub.reset_mock()
        self._tick()
        if not scrub.called:
            return 0
        self.assertEqual(scrub.call_count, 1)
        return 1 if scrub.call_args.args[0] > 50.0 else -1

    def test_the_second_press_stops_the_scrub_and_the_third_starts_it(self):
        for msg, direction in ((self.MMC_RW, -1), (self.MMC_FF, 1), (self.PC_FF, 1)):
            with self.subTest(msg=msg):
                self._press(msg)
                self.assertEqual(self._direction(), direction)
                self._press(msg)
                self.assertEqual(self._direction(), 0)
                self._press(msg)
                self.assertEqual(self._direction(), direction)
                self._press(msg)

    def test_the_stopped_scrub_settles_on_its_exact_position(self):
        self._press(self.MMC_FF)
        self._press(self.MMC_FF)
        self._tick()
        self._tick()
        self.pl.current.transport_settle.assert_called_once_with()

    def test_the_other_direction_switches_and_then_stops_on_its_own_second_press(self):
        for first, second, direction in (
            (self.MMC_FF, self.MMC_RW, -1),
            (self.MMC_RW, self.MMC_FF, 1),
        ):
            with self.subTest(second=second):
                self._press(first)
                self._press(second)
                self.assertEqual(self._direction(), direction)
                self._press(second)
                self.assertEqual(self._direction(), 0)

    def test_two_controls_on_one_action_share_the_scrub(self):
        self._press(self.MMC_FF)
        self._press(self.PC_FF)
        self.assertEqual(self._direction(), 0)

    def test_a_note_takes_over_the_scrub_and_its_release_ends_it(self):
        self._press(self.MMC_FF)
        self._press(self.NOTE_FF)
        self.assertEqual(self._direction(), 1)
        self._press(self.NOTE_FF_UP)
        self.assertEqual(self._direction(), 0)

    def test_a_note_that_took_over_the_scrub_keeps_it_across_a_scene_change(self):
        self._press(self.MMC_FF)
        self._press(self.NOTE_FF)
        self.pl.current = self._scene()
        self.assertEqual(self._direction(), 1)

    def test_a_held_note_direction_switches_a_scrub_the_other_way(self):
        self._press(self.MMC_RW)
        self._press(self.NOTE_FF)
        self.assertEqual(self._direction(), 1)

    def test_a_held_note_still_repeats_without_stopping(self):
        self._press(self.NOTE_FF)
        self._press(self.NOTE_FF)
        self.assertEqual(self._direction(), 1)

    def test_a_scene_change_ends_the_scrub_and_the_next_press_starts_one(self):
        self._press(self.MMC_FF)
        self.pl.current = self._scene()
        self.assertEqual(self._direction(), 0)
        self._press(self.MMC_FF)
        self.assertEqual(self._direction(), 1)

    def test_the_up_next_card_ends_the_scrub_even_when_the_same_scene_returns(self):
        scene = self.pl.current
        self._press(self.MMC_FF)
        self.pl.current, self.pl.on_card = mock.MagicMock(), True
        self._tick()
        self.pl.current, self.pl.on_card = scene, False
        self.assertEqual(self._direction(), 0)

    def test_a_press_with_no_video_on_screen_starts_nothing_later(self):
        scene = self.pl.current
        for current, on_card in ((None, False), (mock.MagicMock(), True)):
            with self.subTest(on_card=on_card):
                self.pl.current, self.pl.on_card = current, on_card
                self._press(self.MMC_FF)
                self.pl.current, self.pl.on_card = scene, False
                self.assertEqual(self._direction(), 0)

    def test_unplugging_ends_the_scrub_and_the_next_press_starts_one(self):
        self.listener._opened_port_name = "Deck MIDI 1"
        self._press(self.MMC_FF)
        with (
            mock.patch.object(_midi, "mido") as fake,
            self.assertLogs("c64cast.control.midi_control", level="WARNING"),
        ):
            fake.get_input_names.return_value = []
            self.listener._port_watch.check()
        self._tick()
        self.assertEqual(self._direction(), 0)
        self._press(self.MMC_FF)
        self.assertEqual(self._direction(), 1)

    def test_a_console_release_ends_the_scrub_and_the_next_press_starts_one(self):
        self._press(self.MMC_FF)
        self.pl.transport.enqueue(TransportEvent(action="ff", pressed=False))
        self._tick()
        self.assertEqual(self._direction(), 0)
        self._press(self.MMC_FF)
        self.assertEqual(self._direction(), 1)

    def test_a_lapsed_console_hold_leaves_the_next_press_starting_one(self):
        self._press(self.MMC_FF)
        self.pl.transport.enqueue(TransportEvent(action="ff", leased=True))
        self._tick()
        self.now += 5.0
        self._tick()
        self.assertEqual(self._direction(), 0)
        self._press(self.MMC_FF)
        self.assertEqual(self._direction(), 1)


class TransportDispatchTests(_MidiControlTestCase):
    """transport.* actions enqueue a TransportEvent on pl.transport instead
    of mutating scene state directly on the MIDI reader thread — see
    transport.TransportSession."""

    def _listener(self, cc_map, **kwargs) -> tuple[MidiControlListener, Any]:
        pl = _fake_playlist("system")
        listener = MidiControlListener({"system": pl}, cc_map, **kwargs)
        return listener, pl

    def test_note_on_enqueues_press(self):
        listener, pl = self._listener(
            [{"type": "note", "number": 41, "action": "transport.loop_toggle"}]
        )
        listener._dispatch(mido.Message("note_on", note=41, velocity=100))
        pl.transport.enqueue.assert_called_once_with(
            TransportEvent(action="loop_toggle", pressed=True, value=100, mode="rel")
        )

    def test_cc_enqueues_press_with_value(self):
        listener, pl = self._listener([{"type": "cc", "number": 20, "action": "transport.jog"}])
        listener._dispatch(mido.Message("control_change", control=20, value=65))
        pl.transport.enqueue.assert_called_once_with(
            TransportEvent(action="jog", pressed=True, value=65, mode="rel")
        )

    def test_jog_mode_abs_threaded_through(self):
        listener, pl = self._listener(
            [{"type": "cc", "number": 20, "action": "transport.jog", "mode": "abs"}]
        )
        listener._dispatch(mido.Message("control_change", control=20, value=64))
        pl.transport.enqueue.assert_called_once_with(
            TransportEvent(action="jog", pressed=True, value=64, mode="abs")
        )

    def test_rw_note_release_enqueues_pressed_false(self):
        listener, pl = self._listener([{"type": "note", "number": 42, "action": "transport.rw"}])
        listener._dispatch(mido.Message("note_on", note=42, velocity=100))
        listener._dispatch(mido.Message("note_off", note=42))
        self.assertEqual(pl.transport.enqueue.call_count, 2)
        release = pl.transport.enqueue.call_args_list[1].args[0]
        self.assertEqual(release, TransportEvent(action="rw", pressed=False, value=0, mode="rel"))

    def test_ff_note_release_via_velocity_zero_enqueues_pressed_false(self):
        listener, pl = self._listener([{"type": "note", "number": 43, "action": "transport.ff"}])
        listener._dispatch(mido.Message("note_on", note=43, velocity=100))
        listener._dispatch(mido.Message("note_on", note=43, velocity=0))
        release = pl.transport.enqueue.call_args_list[1].args[0]
        self.assertEqual(release, TransportEvent(action="ff", pressed=False, value=0, mode="rel"))

    def test_non_hold_action_release_is_discarded(self):
        # loop_toggle isn't hold-aware — a release for it carries no meaning
        # and must not reach TransportSession at all.
        listener, pl = self._listener(
            [{"type": "note", "number": 41, "action": "transport.loop_toggle"}]
        )
        listener._dispatch(mido.Message("note_off", note=41))
        pl.transport.enqueue.assert_not_called()

    def test_sysex_mmc_play_dispatches(self):
        listener, pl = self._listener(
            [{"type": "mmc", "number": 0x02, "action": "transport.play_pause"}]
        )
        listener._dispatch(mido.Message("sysex", data=(0x7F, 0x7F, 0x06, 0x02)))
        pl.transport.enqueue.assert_called_once_with(
            TransportEvent(action="play_pause", pressed=True, value=127, mode="rel")
        )

    def test_record_note_release_enqueues_pressed_false(self):
        # record is hold-aware too, like rw/ff: the loop_slot pad chords need
        # its release.
        listener, pl = self._listener(
            [{"type": "note", "number": 44, "action": "transport.record"}]
        )
        listener._dispatch(mido.Message("note_on", note=44, velocity=100))
        listener._dispatch(mido.Message("note_off", note=44))
        self.assertEqual(pl.transport.enqueue.call_count, 2)
        release = pl.transport.enqueue.call_args_list[1].args[0]
        self.assertEqual(
            release, TransportEvent(action="record", pressed=False, value=0, mode="rel")
        )

    def test_stop_note_release_enqueues_pressed_false(self):
        listener, pl = self._listener([{"type": "note", "number": 45, "action": "transport.stop"}])
        listener._dispatch(mido.Message("note_on", note=45, velocity=100))
        listener._dispatch(mido.Message("note_off", note=45))
        self.assertEqual(pl.transport.enqueue.call_count, 2)
        release = pl.transport.enqueue.call_args_list[1].args[0]
        self.assertEqual(release, TransportEvent(action="stop", pressed=False, value=0, mode="rel"))

    def test_sysex_mmc_record_dispatches(self):
        listener, pl = self._listener(
            [{"type": "mmc", "number": 0x06, "action": "transport.record"}]
        )
        listener._dispatch(mido.Message("sysex", data=(0x7F, 0x7F, 0x06, 0x06)))
        pl.transport.enqueue.assert_called_once_with(
            TransportEvent(action="record", pressed=True, value=127, mode="rel")
        )

    def test_loop_slot_enqueues_with_slot(self):
        listener, pl = self._listener(
            [{"type": "note", "number": 60, "action": "loop_slot", "slot": 3}]
        )
        listener._dispatch(mido.Message("note_on", note=60, velocity=100))
        pl.transport.enqueue.assert_called_once_with(
            TransportEvent(action="loop_slot", pressed=True, value=100, mode="rel", slot=3)
        )

    def test_loop_slot_release_is_discarded(self):
        # loop_slot is not hold-aware (only record/stop are), so a pad release
        # carries no meaning.
        listener, pl = self._listener(
            [{"type": "note", "number": 60, "action": "loop_slot", "slot": 3}]
        )
        listener._dispatch(mido.Message("note_off", note=60))
        pl.transport.enqueue.assert_not_called()

    def test_sysex_unrecognized_command_is_noop(self):
        listener, pl = self._listener(
            [{"type": "mmc", "number": 0x02, "action": "transport.play_pause"}]
        )
        listener._dispatch(mido.Message("sysex", data=(0x7F, 0x7F, 0x06, 0x7E)))
        pl.transport.enqueue.assert_not_called()

    def test_sysex_command_with_no_mapping_is_noop(self):
        listener, pl = self._listener(
            [{"type": "mmc", "number": 0x02, "action": "transport.play_pause"}]
        )
        # 0x01 (stop) is a recognized MMC command, but isn't in the cc_map.
        listener._dispatch(mido.Message("sysex", data=(0x7F, 0x7F, 0x06, 0x01)))
        pl.transport.enqueue.assert_not_called()


class ParamActionTests(_MidiControlTestCase):
    def _listener_with_effect(self, decay_range=(0.0, 0.96)):
        pl = _fake_playlist("system")
        effect = mock.MagicMock()
        type(effect).LIVE_PARAMS = {"decay": decay_range}
        pl.current.effect = effect
        listener = MidiControlListener(
            {"system": pl},
            [{"type": "cc", "number": 13, "action": "param", "target": "effect.decay"}],
        )
        return listener, pl, effect

    def test_cc_scales_and_sets_live_param(self):
        listener, pl, effect = self._listener_with_effect()
        listener._dispatch(mido.Message("control_change", control=13, value=127))
        self.assertAlmostEqual(effect.decay, 0.96, places=4)

    def test_cc_zero_maps_to_range_minimum(self):
        listener, pl, effect = self._listener_with_effect()
        listener._dispatch(mido.Message("control_change", control=13, value=0))
        self.assertAlmostEqual(effect.decay, 0.0, places=4)

    def test_cc_below_the_press_threshold_still_sweeps(self):
        listener, pl, effect = self._listener_with_effect(decay_range=(0.0, 1.0))
        listener._dispatch(mido.Message("control_change", control=13, value=20))
        self.assertAlmostEqual(effect.decay, 20 / 127.0, places=4)

    def test_cc_midpoint_scales_linearly(self):
        listener, pl, effect = self._listener_with_effect(decay_range=(0.0, 1.0))
        listener._dispatch(mido.Message("control_change", control=13, value=64))
        self.assertAlmostEqual(effect.decay, 64 / 127.0, places=4)

    def test_target_without_live_param_entry_is_noop(self):
        # effect declares LIVE_PARAMS but not the mapped name.
        pl = _fake_playlist("system")
        effect = mock.MagicMock()
        type(effect).LIVE_PARAMS = {"decay": (0.0, 0.96)}
        pl.current.effect = effect
        listener = MidiControlListener(
            {"system": pl},
            [{"type": "cc", "number": 13, "action": "param", "target": "effect.nonexistent"}],
        )
        before = effect.mock_calls
        listener._dispatch(mido.Message("control_change", control=13, value=64))
        # No new attribute assertion recorded beyond what MagicMock already had.
        self.assertEqual(effect.mock_calls, before)

    def test_holder_missing_is_noop(self):
        pl = _fake_playlist("system")
        pl.current = mock.MagicMock(spec=[])  # no .effect/.source attrs at all
        listener = MidiControlListener(
            {"system": pl},
            [{"type": "cc", "number": 13, "action": "param", "target": "effect.decay"}],
        )
        # Must not raise, and must not post the "param applied" OSD feedback
        # for a change that never landed.
        listener._dispatch(mido.Message("control_change", control=13, value=64))
        pl.post_osd.assert_not_called()

    def test_no_current_scene_is_noop(self):
        pl = _fake_playlist("system")
        pl.current = None
        listener = MidiControlListener(
            {"system": pl},
            [{"type": "cc", "number": 13, "action": "param", "target": "effect.decay"}],
        )
        listener._dispatch(mido.Message("control_change", control=13, value=64))
        pl.post_osd.assert_not_called()

    def test_scene_prefix_targets_the_scene_itself(self):
        # `scene.<name>` resolves the holder to the scene, not a source or
        # effect attribute — the scope-scene seam (VoiceScopeRenderer.gain),
        # mirroring wled_device._set_live_param's `scene.` case.
        pl = _fake_playlist("system")
        scene = mock.MagicMock()
        type(scene).LIVE_PARAMS = {"gain": (0.25, 3.0)}
        pl.current = scene
        listener = MidiControlListener(
            {"system": pl},
            [{"type": "cc", "number": 13, "action": "param", "target": "scene.gain"}],
        )
        listener._dispatch(mido.Message("control_change", control=13, value=127))
        self.assertAlmostEqual(scene.gain, 3.0, places=4)


class ChannelTargetingTests(_MidiControlTestCase):
    def test_single_system_ignores_channel(self):
        pl = _fake_playlist("only")
        listener = MidiControlListener(
            {"only": pl}, [{"type": "note", "number": 36, "action": "skip"}]
        )
        listener._dispatch(mido.Message("note_on", note=36, velocity=100, channel=7))
        self.assertTrue(pl.skip_event.is_set())

    def _ensemble(self, n=3):
        pls = {f"sys{i}": _fake_playlist(f"sys{i}") for i in range(n)}
        listener = MidiControlListener(
            pls,
            [{"type": "note", "number": 36, "action": "skip"}],
            broadcast_channel=16,
        )
        return listener, pls

    def test_channel_targets_nth_system(self):
        listener, pls = self._ensemble()
        listener._dispatch(mido.Message("note_on", note=36, velocity=100, channel=1))
        self.assertFalse(pls["sys0"].skip_event.is_set())
        self.assertTrue(pls["sys1"].skip_event.is_set())
        self.assertFalse(pls["sys2"].skip_event.is_set())

    def test_broadcast_channel_targets_all(self):
        listener, pls = self._ensemble()
        listener._dispatch(mido.Message("note_on", note=36, velocity=100, channel=15))
        for pl in pls.values():
            self.assertTrue(pl.skip_event.is_set())

    def test_out_of_range_channel_targets_nothing(self):
        listener, pls = self._ensemble()
        listener._dispatch(mido.Message("note_on", note=36, velocity=100, channel=10))
        for pl in pls.values():
            self.assertFalse(pl.skip_event.is_set())

    def test_mmc_sysex_targets_every_system(self):
        pls = {f"sys{i}": _fake_playlist(f"sys{i}") for i in range(3)}
        listener = MidiControlListener(
            pls, [{"type": "mmc", "number": 0x02, "action": "transport.play_pause"}]
        )
        listener._dispatch(mido.Message("sysex", data=(0x7F, 0x7F, 0x06, 0x02)))
        for name, pl in pls.items():
            with self.subTest(system=name):
                pl.transport.enqueue.assert_called_once_with(
                    TransportEvent(action="play_pause", pressed=True, value=127, mode="rel")
                )


class CrashGuardTests(_MidiControlTestCase):
    def test_one_target_raising_does_not_block_others(self):
        good = _fake_playlist("good")
        bad = _fake_playlist("bad")
        bad.skip_event = mock.MagicMock()
        bad.skip_event.set.side_effect = RuntimeError("boom")
        listener = MidiControlListener(
            {"bad": bad, "good": good},
            [{"type": "note", "number": 36, "action": "skip"}],
            broadcast_channel=16,
        )
        with self.assertLogs("c64cast.control.midi_control", level="ERROR"):
            listener._dispatch(mido.Message("note_on", note=36, velocity=100, channel=15))
        self.assertTrue(good.skip_event.is_set())

    def test_reader_thread_survives_dispatch_exception(self):
        pl = _fake_playlist("system")
        listener = MidiControlListener(
            {"system": pl}, [{"type": "note", "number": 36, "action": "skip"}]
        )
        with (
            mock.patch.object(listener, "_dispatch", side_effect=RuntimeError("boom")),
            self.assertLogs("c64cast.control.midi_control", level="ERROR"),
        ):
            listener._midi_port = _ScriptedPort([mido.Message("note_on", note=36, velocity=100)])
            stop = threading.Event()
            t = threading.Thread(target=listener._reader, args=(stop,), daemon=True)
            t.start()
            time.sleep(0.05)
            self.assertTrue(t.is_alive())
            stop.set()
            t.join(timeout=1.0)
            self.assertFalse(t.is_alive())


class WireTriggeredErrorThrottleTests(_MidiControlTestCase):
    """A dispatch failure, a clock-feed failure, and a mapped action failing are
    each per *message*, and the message comes off the wire. `log.exception`
    renders a full traceback — dearer than the WARNING `_wire_log.py` exists
    to bound, and at ERROR it is not something a level check would have rejected
    — on the thread a performer's next pad press waits behind. So all three sites report
    once per second per site, not once per message."""

    N_MESSAGES = 20

    def _run_reader(self, listener, reader, port_attr, batch) -> None:
        setattr(listener, port_attr, _ScriptedPort(batch))
        stop = threading.Event()
        t = threading.Thread(target=reader, args=(stop,), daemon=True)
        t.start()
        time.sleep(0.05)
        stop.set()
        t.join(timeout=1.0)

    def test_a_repeating_dispatch_failure_reports_once_not_once_per_message(self):
        with frozen_throttles(midi_control):
            listener = MidiControlListener(
                {"system": _fake_playlist("system")},
                [{"type": "note", "number": 36, "action": "skip"}],
            )
        batch = [mido.Message("note_on", note=36, velocity=100)] * self.N_MESSAGES
        with (
            mock.patch.object(listener, "_dispatch", side_effect=RuntimeError("boom")),
            self.assertLogs("c64cast.control.midi_control", level="ERROR") as cm,
        ):
            self._run_reader(listener, listener._reader, "_midi_port", batch)
        self.assertEqual(len(cm.records), 1)
        self.assertIs(logged_exception_type(cm.records[0]), RuntimeError)

    def test_a_repeating_clock_feed_failure_reports_once_not_once_per_message(self):
        with frozen_throttles(midi_control):
            listener = MidiControlListener({"system": _fake_playlist("system")}, [])
        batch = [mido.Message("clock")] * self.N_MESSAGES
        with (
            mock.patch.object(listener, "_feed_tempo", side_effect=RuntimeError("boom")),
            self.assertLogs("c64cast.control.midi_control", level="ERROR") as cm,
        ):
            self._run_reader(listener, listener._clock_reader, "_clock_port", batch)
        self.assertEqual(len(cm.records), 1)
        self.assertIs(logged_exception_type(cm.records[0]), RuntimeError)

    def test_a_repeating_action_failure_reports_once_not_once_per_message(self):
        # `_apply` raising is per message too, and a held pad repeats it at
        # the controller's rate.
        pl = _fake_playlist("system")
        pl.skip_event = mock.MagicMock()
        pl.skip_event.set.side_effect = RuntimeError("boom")
        with frozen_throttles(midi_control):
            listener = MidiControlListener(
                {"system": pl}, [{"type": "note", "number": 36, "action": "skip"}]
            )
        with self.assertLogs("c64cast.control.midi_control", level="ERROR") as cm:
            for _ in range(self.N_MESSAGES):
                listener._dispatch(mido.Message("note_on", note=36, velocity=100))
        self.assertEqual(len(cm.records), 1)
        self.assertIs(logged_exception_type(cm.records[0]), RuntimeError)

    def test_each_reader_holds_its_own_report_budget(self):
        # A jammed dispatch must not swallow the clock port's first report:
        # a shared throttle would spend one budget on three streams.
        listener = MidiControlListener({"system": _fake_playlist("system")}, [])
        throttles = (
            listener._dispatch_errors,
            listener._clock_feed_errors,
            listener._action_errors,
        )
        self.assertEqual(len({id(t) for t in throttles}), len(throttles))


class ReaderDrainBoundTests(_MidiControlTestCase):
    """rtmidi's input queue has no size limit, so a controller sending faster
    than the reader retires messages must not keep a reader inside one drain:
    the `stop` check lives outside it, and `PollThread`'s bounded join abandons
    a worker that never reaches that check."""

    BACKLOG = 5000

    def _flooded_port(self, msg):
        polls = {"n": 0}

        def poll():
            polls["n"] += 1
            return msg if polls["n"] <= self.BACKLOG else None

        return SimpleNamespace(poll=poll), polls

    def _assert_stop_ends_the_drain(self, reader, port_attr, consumer, msg):
        from c64cast._midi import MAX_MSGS_PER_DRAIN

        listener = MidiControlListener({"system": _fake_playlist("system")}, [])
        port, polls = self._flooded_port(msg)
        setattr(listener, port_attr, port)
        stop = threading.Event()
        with mock.patch.object(listener, consumer, side_effect=lambda _m: stop.set()):
            getattr(listener, reader)(stop)
        self.assertLessEqual(polls["n"], MAX_MSGS_PER_DRAIN)

    def test_control_reader_honors_stop_inside_a_flood(self):
        self._assert_stop_ends_the_drain(
            "_reader", "_midi_port", "_dispatch", mido.Message("note_on", note=36, velocity=1)
        )

    def test_clock_reader_honors_stop_inside_a_flood(self):
        self._assert_stop_ends_the_drain(
            "_clock_reader", "_clock_port", "_feed_tempo", mido.Message("clock")
        )


class PortSelectionTests(_MidiControlTestCase):
    """_open_port name resolution, exercised with mido patched so no real
    MIDI hardware is touched — mirrors test_midi_scene.py's
    PortSelectionTests."""

    def _patch_mido(self, names, opened):
        fake = mock.MagicMock()
        fake.get_input_names.return_value = names
        fake.open_input.side_effect = lambda n: opened.append(n) or _FakePort()
        # Port resolution lives in the shared c64cast._midi.open_input_port,
        # so the fake goes there, not on midi_control itself.
        return mock.patch("c64cast._midi.mido", fake)

    def _listener(self, port=None):
        pl = _fake_playlist("system")
        return MidiControlListener({"system": pl}, [], port=port)

    def test_empty_port_picks_first(self):
        listener = self._listener(port="")
        opened: list[str] = []
        with self._patch_mido(["Port A", "Port B"], opened):
            listener._open_port()
        self.assertEqual(opened, ["Port A"])

    def test_no_ports_raises(self):
        listener = self._listener(port="")
        with self._patch_mido([], []):
            with self.assertRaises(RuntimeError):
                listener._open_port()

    def test_substring_match(self):
        listener = self._listener(port="launch")
        opened: list[str] = []
        with self._patch_mido(["IAC Bus 1", "Launch Control XL"], opened):
            listener._open_port()
        self.assertEqual(opened, ["Launch Control XL"])

    def test_no_match_raises(self):
        listener = self._listener(port="nonexistent")
        with self._patch_mido(["IAC Bus 1"], []):
            with self.assertRaises(RuntimeError):
                listener._open_port()


class LifecycleTests(_MidiControlTestCase):
    def test_start_stop_lifecycle(self):
        pl = _fake_playlist("system")
        listener = MidiControlListener(
            {"system": pl}, [{"type": "note", "number": 36, "action": "skip"}]
        )
        with mock.patch.object(
            listener,
            "_open_port",
            side_effect=lambda: setattr(listener, "_midi_port", _FakePort()),
        ):
            listener.start()
        try:
            self.assertTrue(listener._reader_poll.is_running())
        finally:
            port = listener._midi_port
            listener.stop()
            self.assertTrue(port.closed)
            self.assertFalse(listener._reader_poll.is_running())

    def test_a_malformed_profile_keeps_the_clip_pads(self):
        profiles = Path(tempfile.mkdtemp())
        (profiles / "broken.json").write_text(
            json.dumps({"port": "Pads", "mappings": [{"type": "note", "number": 999}]})
        )
        pl = _fake_playlist("system")
        pl.performance.clip_pad_mappings.return_value = [("note", 60, 1)]
        listener = MidiControlListener(
            {"system": pl}, [], controller_profile="broken", profiles_dir=profiles
        )
        with (
            mock.patch.object(
                listener,
                "_open_port",
                side_effect=lambda: setattr(listener, "_midi_port", _FakePort()),
            ),
            self.assertLogs("c64cast.control.midi_control", level="WARNING"),
        ):
            listener.start()
        try:
            self.assertEqual(listener._mapping[("note", 60)].action, "clip_launch")
        finally:
            listener.stop()

    def test_empty_playlists_rejected(self):
        with self.assertRaises(ValueError):
            MidiControlListener({}, [])


class BuildListenerTests(unittest.TestCase):
    def test_raises_when_midi_unavailable(self):
        pl = _fake_playlist("system")
        fake_cfg = mock.MagicMock()
        fake_cfg.cc_map = []
        with mock.patch.object(midi_control, "MIDI_AVAILABLE", False):
            with self.assertRaises(RuntimeError):
                midi_control.build_midi_control_listener({"system": pl}, fake_cfg)


class _FakeOutPort:
    """mido-output stand-in: records every sent Message, closes cleanly."""

    def __init__(self) -> None:
        self.sent: list[Any] = []
        self.closed = False

    def send(self, msg: Any) -> None:
        self.sent.append(msg)

    def close(self) -> None:
        self.closed = True


class _FakePerf:
    def __init__(self, *, clip_pads=(), active=None, armed=None) -> None:
        self._clip_pads = list(clip_pads)  # (pad_type, number, slot)
        self.active_slot = active
        self.armed_slot = armed

    def clip_pad_mappings(self):
        return list(self._clip_pads)


class _FakeEffect:
    def __init__(self, enabled=True) -> None:
        self.enabled = enabled


class _FakeScene:
    def __init__(self, effects=()) -> None:
        self.effects = list(effects)


def _perf_playlist(name, *, clip_pads=(), active=None, armed=None, effects=()):
    pl = mock.MagicMock(name=name)
    pl.name = name
    pl.performance = _FakePerf(clip_pads=clip_pads, active=active, armed=armed)
    pl.current = _FakeScene(effects=effects)
    return pl


class ComputePadLedsTests(unittest.TestCase):
    """The pure state→velocity mapping (no mido, no threads)."""

    def setUp(self):
        self.fm = midi_control.FeedbackMap()  # Launchpad-X defaults

    def test_loaded_active_armed(self):
        out = midi_control.compute_pad_leds(
            [(60, 1), (61, 2), (62, 3)], [], {1}, {2}, set(), self.fm, blink_on=True
        )
        self.assertEqual(out[60], self.fm.active)  # slot 1 is live
        self.assertEqual(out[61], self.fm.armed)  # slot 2 arming, blink on-phase
        self.assertEqual(out[62], self.fm.loaded)  # slot 3 idle

    def test_armed_blink_off_phase_extinguishes(self):
        out = midi_control.compute_pad_leds(
            [(61, 2)], [], set(), {2}, set(), self.fm, blink_on=False
        )
        self.assertEqual(out[61], self.fm.off)

    def test_fx_pad_lit_when_layer_enabled(self):
        on = midi_control.compute_pad_leds([], [(70, 0)], set(), set(), {0}, self.fm, blink_on=True)
        off = midi_control.compute_pad_leds(
            [], [(70, 0)], set(), set(), set(), self.fm, blink_on=True
        )
        self.assertEqual(on[70], self.fm.fx_on)
        self.assertEqual(off[70], self.fm.off)

    def test_brighter_role_wins_on_shared_note(self):
        # A note claimed as both a loaded clip pad and a lit fx pad → the brighter.
        out = midi_control.compute_pad_leds(
            [(70, 9)], [(70, 0)], set(), set(), {0}, self.fm, blink_on=True
        )
        self.assertEqual(out[70], max(self.fm.loaded, self.fm.fx_on))


class FeedbackMapTests(unittest.TestCase):
    def test_none_and_empty_yield_defaults(self):
        self.assertEqual(midi_control.FeedbackMap.from_dict(None), midi_control.FeedbackMap())
        self.assertEqual(midi_control.FeedbackMap.from_dict({}), midi_control.FeedbackMap())

    def test_override_and_tolerant_parsing(self):
        fm = midi_control.FeedbackMap.from_dict(
            {"active": 5, "loaded": 200, "armed": True, "bogus": 1, "port": "X"}
        )
        d = midi_control.FeedbackMap()
        self.assertEqual(fm.active, 5)  # valid override
        self.assertEqual(fm.loaded, d.loaded)  # 200 out of range → default
        self.assertEqual(fm.armed, d.armed)  # bool rejected → default

    @unittest.skipUnless(HAVE_MIDI, "mido not installed (midi extra)")
    def test_a_channel_mido_rejects_falls_back_to_the_default(self):
        fm = midi_control.FeedbackMap.from_dict({"channel": 16})
        self.assertEqual(fm.channel, midi_control.FeedbackMap().channel)
        mido.Message("note_on", channel=fm.channel, note=60, velocity=fm.active)

    def test_round_trip_to_dict(self):
        fm = midi_control.FeedbackMap(channel=1, active=7)
        self.assertEqual(midi_control.FeedbackMap.from_dict(fm.to_dict()), fm)


class _FeedbackListenerTestCase(unittest.TestCase):
    def _listener(self, playlists, cc_map=None, **kw):
        return MidiControlListener(
            {pl.name: pl for pl in playlists}, cc_map or [], feedback_enabled=True, **kw
        )


class LedPadListTests(_FeedbackListenerTestCase):
    def test_build_led_pad_lists_from_clips_and_fx(self):
        pl = _perf_playlist("a", clip_pads=[("note", 60, 1), ("pc", 5, 2)])
        cc_map = [{"type": "note", "number": 70, "action": "fx_toggle", "slot": 2}]
        lis = self._listener([pl], cc_map)
        lis._build_led_pad_lists()
        self.assertEqual(lis._led_clip_pads, [(60, 1)])  # pc pad excluded (no note-on)
        self.assertEqual(lis._led_fx_pads, [(70, 2)])

    def test_compute_led_map_reads_playlist_state(self):
        fx = _FakeScene(effects=[_FakeEffect(True), _FakeEffect(False)])
        pl = _perf_playlist("a", clip_pads=[("note", 60, 1)], active=1)
        pl.current = fx
        cc_map = [
            {"type": "note", "number": 70, "action": "fx_toggle", "slot": 0},
            {"type": "note", "number": 71, "action": "fx_toggle", "slot": 1},
        ]
        lis = self._listener([pl], cc_map)
        lis._build_led_pad_lists()
        m = lis._compute_led_map(blink_on=True)
        fmap = lis._fmap
        self.assertEqual(m[60], fmap.active)  # clip slot 1 is live
        self.assertEqual(m[70], fmap.fx_on)  # layer 0 enabled
        self.assertEqual(m[71], fmap.off)  # layer 1 bypassed


class LedEmitTests(_FeedbackListenerTestCase):
    def test_emit_diff_only_sends_changes(self):
        lis = self._listener([_perf_playlist("a")])
        lis._out_port = _FakeOutPort()
        lis._emit_led_diff({60: 21, 61: 1})
        self.assertEqual(len(lis._out_port.sent), 2)
        lis._emit_led_diff({60: 21, 61: 1})  # unchanged → no sends
        self.assertEqual(len(lis._out_port.sent), 2)
        lis._emit_led_diff({60: 5, 61: 1})  # only 60 changed
        self.assertEqual(len(lis._out_port.sent), 3)
        last = lis._out_port.sent[-1]
        self.assertEqual((last.type, last.note, last.velocity), ("note_on", 60, 5))

    def test_extinguish_all_sends_off_for_managed_pads(self):
        lis = self._listener([_perf_playlist("a")])
        lis._out_port = _FakeOutPort()
        lis._led_clip_pads = [(60, 1)]
        lis._led_fx_pads = [(70, 0)]
        lis._led_state = {60: 21, 99: 1}
        lis._extinguish_all()
        offed = {m.note for m in lis._out_port.sent}
        self.assertEqual(offed, {60, 70, 99})
        self.assertTrue(all(m.velocity == lis._fmap.off for m in lis._out_port.sent))
        self.assertEqual(lis._led_state, {})


class FeedbackLifecycleTests(_FeedbackListenerTestCase):
    def test_start_opens_output_and_runs_thread_then_extinguishes(self):
        pl = _perf_playlist("a", clip_pads=[("note", 60, 1)])
        lis = self._listener([pl])
        out = _FakeOutPort()
        with (
            mock.patch.object(
                lis,
                "_open_port",
                side_effect=lambda: (
                    setattr(lis, "_midi_port", _FakePort()),
                    setattr(lis, "_opened_port_name", "Launchpad"),
                ),
            ),
            mock.patch.object(
                midi_control,
                "mido",
                SimpleNamespace(
                    Message=mido.Message,
                    get_output_names=lambda: ["Launchpad"],
                    open_output=lambda _name: out,
                ),
            ),
        ):
            lis.start()
        try:
            self.assertIs(lis._out_port, out)
            self.assertTrue(lis._feedback_poll.is_running())
            # The clip pad gets painted (loaded) within a couple of poll cycles.
            deadline = time.monotonic() + 1.0
            while not out.sent and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(any(m.note == 60 for m in out.sent))
        finally:
            lis.stop()
        self.assertFalse(lis._feedback_poll.is_running())
        self.assertTrue(out.closed)
        # stop() extinguished pad 60 last (off velocity).
        offs = [m for m in out.sent if m.note == 60 and m.velocity == lis._fmap.off]
        self.assertTrue(offs)

    def test_no_output_ports_disables_feedback_gracefully(self):
        pl = _perf_playlist("a", clip_pads=[("note", 60, 1)])
        lis = self._listener([pl])
        with (
            mock.patch.object(
                lis,
                "_open_port",
                side_effect=lambda: setattr(lis, "_midi_port", _FakePort()),
            ),
            mock.patch.object(
                midi_control, "mido", SimpleNamespace(Message=mido.Message, get_output_names=list)
            ),
            self.assertLogs("c64cast.control.midi_control", level="WARNING"),
        ):
            lis.start()
        try:
            self.assertIsNone(lis._out_port)
            self.assertFalse(lis._feedback_poll.is_running())
        finally:
            lis.stop()


if __name__ == "__main__":
    unittest.main()
