"""Phase 5 of the MIDI live-tune feature: the --midi-setup learn wizard,
controller profiles, the profile-merge precedence, introspect.live_targets(),
and the osd.position live action.

No hardware and no real MIDI port: the wizard's pure helpers are driven by
scripted (kind, number, value, pressed) tuples, and the profile store / merge
resolver take an injected tempdir.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from _fakes import FrozenClock

from c64cast.app import config as cfgmod
from c64cast.app import introspect, paths, scene_factory
from c64cast.app.config import _DEFAULT_MIDI_CC_MAP
from c64cast.app.playlist import Playlist
from c64cast.control import midi_control as mc
from c64cast.control import midi_setup
from c64cast.control.transport import (
    ControllerProfileStore,
    controller_profile_path,
    make_controller_profile_store,
    slugify_port,
)


def _defaults() -> list[dict]:
    return [dict(d) for d in _DEFAULT_MIDI_CC_MAP]


class ControllerProfileStoreTests(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "ctl.json"
            store = ControllerProfileStore(p)
            maps = [{"type": "note", "number": 36, "action": "skip"}]
            store.save("KeyLab mkII 49", maps)
            again = ControllerProfileStore(p)
            self.assertEqual(again.port(), "KeyLab mkII 49")
            self.assertEqual(again.mappings(), maps)

    def test_missing_file_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            store = ControllerProfileStore(Path(d) / "nope.json")
            self.assertEqual(store.port(), "")
            self.assertEqual(store.mappings(), [])

    def test_corrupt_file_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "bad.json"
            p.write_text("{ this is not json", encoding="utf-8")
            store = ControllerProfileStore(p)
            self.assertEqual(store.port(), "")
            self.assertEqual(store.mappings(), [])

    def test_malformed_mappings_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "m.json"
            p.write_text(
                json.dumps({"schema": 1, "port": "X", "mappings": [1, "no", {"ok": True}]}),
                encoding="utf-8",
            )
            self.assertEqual(ControllerProfileStore(p).mappings(), [{"ok": True}])

    def test_slug_stability(self):
        self.assertEqual(slugify_port("KeyLab mkII 49:MIDI 1"), "keylab-mkii-49-midi-1")
        self.assertEqual(slugify_port("!!!"), "controller")  # empty slug fallback
        self.assertEqual(
            controller_profile_path("KeyLab").name,
            make_controller_profile_store("KeyLab").path.name,
        )

    def test_ports_that_share_a_slug_keep_their_own_profiles(self):
        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.object(paths, "controllers_dir", return_value=Path(d)),
        ):
            first = make_controller_profile_store("マイク")
            first.save("マイク", [{"type": "note", "number": 1, "action": "skip"}])
            second = make_controller_profile_store("鍵盤")
            second.save("鍵盤", [{"type": "note", "number": 2, "action": "skip"}])
            self.assertEqual(make_controller_profile_store("マイク").mappings()[0]["number"], 1)
            self.assertEqual(make_controller_profile_store("鍵盤").mappings()[0]["number"], 2)
            self.assertEqual(second.path.name, "controller-2.json")

    def test_relearning_updates_the_numbered_file_after_the_first_is_deleted(self):
        with (
            tempfile.TemporaryDirectory() as d,
            mock.patch.object(paths, "controllers_dir", return_value=Path(d)),
        ):
            first = make_controller_profile_store("マイク")
            first.save("マイク", [{"type": "note", "number": 1, "action": "skip"}])
            make_controller_profile_store("鍵盤").save(
                "鍵盤", [{"type": "note", "number": 2, "action": "skip"}]
            )
            first.path.unlink()
            make_controller_profile_store("鍵盤").save(
                "鍵盤", [{"type": "note", "number": 3, "action": "skip"}]
            )
            loaded = mc._load_profile_mappings("auto", "鍵盤", Path(d))
            self.assertEqual([m["number"] for m in loaded], [3])

    def test_feedback_block_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "grid.json"
            store = ControllerProfileStore(p)
            fb = {"channel": 0, "active": 5, "port": "Launchpad OUT"}
            store.save("Launchpad", [{"type": "note", "number": 36, "action": "skip"}], feedback=fb)
            self.assertEqual(ControllerProfileStore(p).feedback(), fb)

    def test_feedback_absent_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "noled.json"
            ControllerProfileStore(p).save("X", [])  # no feedback arg
            self.assertEqual(ControllerProfileStore(p).feedback(), {})


class ProfileFeedbackLoaderTests(unittest.TestCase):
    """midi_control._load_profile_feedback resolves a profile's feedback block
    the same way the mapping loader resolves mappings."""

    def _dir_with_feedback(self, d: str, port: str, fb: dict) -> Path:
        base = Path(d)
        ControllerProfileStore(base / "ctl.json").save(port, [], feedback=fb)
        return base

    def test_auto_resolves_matching_profile(self):
        with tempfile.TemporaryDirectory() as d:
            base = self._dir_with_feedback(d, "MyPort", {"active": 9, "port": "MyPort OUT"})
            fb = mc._load_profile_feedback("auto", "USB MyPort 1", base)
            self.assertEqual(fb.get("active"), 9)
            # FeedbackMap picks it up (velocity override applied, defaults for the rest).
            fm = mc.FeedbackMap.from_dict(fb)
            self.assertEqual(fm.active, 9)
            self.assertEqual(fm.loaded, mc.FeedbackMap().loaded)

    def test_auto_prefers_the_ports_own_profile_to_a_longer_name(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            ControllerProfileStore(base / "one.json").save("Launchpad", [], feedback={"active": 1})
            ControllerProfileStore(base / "two.json").save(
                "Launchpad 2", [], feedback={"active": 2}
            )
            self.assertEqual(mc._load_profile_feedback("auto", "Launchpad", base), {"active": 1})
            self.assertEqual(mc._load_profile_feedback("auto", "Launchpad 2", base), {"active": 2})

    def test_off_ignores_profile(self):
        with tempfile.TemporaryDirectory() as d:
            base = self._dir_with_feedback(d, "MyPort", {"active": 9})
            self.assertEqual(mc._load_profile_feedback("off", "USB MyPort 1", base), {})

    def test_named_profile_loads(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            ControllerProfileStore(base / "grid.json").save("W", [], feedback={"fx_on": 7})
            self.assertEqual(mc._load_profile_feedback("grid", "Unrelated", base).get("fx_on"), 7)


class MergePrecedenceTests(unittest.TestCase):
    """The subtle bit: defaults < profile < explicit cc_map, while cc_map=[]
    still disables the shipped defaults. Table-driven over resolve_effective_cc_map."""

    def _dir_with_profile(self, d: str, port: str, mappings: list[dict]) -> Path:
        base = Path(d)
        ControllerProfileStore(base / "ctl.json").save(port, mappings)
        return base

    def _resolve(self, base_cc_map, is_default, profile_val, opened, base) -> dict:
        eff = mc.resolve_effective_cc_map(
            base_cc_map, is_default, profile_val, opened, profiles_dir=base
        )
        return mc._parse_cc_map(eff)

    def test_defaults_only_no_profile(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)  # empty dir, no profile
            m = self._resolve(_defaults(), True, "auto", "AnyPort", base)
            self.assertEqual(m[("note", 36)].action, "skip")  # shipped default intact

    def test_is_default_plus_profile_reclaims(self):
        # defaults+profile → later (profile) wins, so note 36 is reclaimed.
        prof = [{"type": "note", "number": 36, "action": "jump", "scene": 7}]
        with tempfile.TemporaryDirectory() as d:
            base = self._dir_with_profile(d, "MyPort", prof)
            m = self._resolve(_defaults(), True, "auto", "USB MyPort 1", base)
            self.assertEqual(m[("note", 36)].action, "jump")
            self.assertEqual(m[("note", 36)].scene, 7)
            self.assertEqual(m[("note", 37)].action, "cycle_style")

    def test_explicit_cc_map_wins_over_profile(self):
        explicit = [{"type": "note", "number": 36, "action": "skip"}]
        prof = [{"type": "note", "number": 36, "action": "jump", "scene": 7}]
        with tempfile.TemporaryDirectory() as d:
            base = self._dir_with_profile(d, "MyPort", prof)
            m = self._resolve(explicit, False, "auto", "USB MyPort 1", base)
            self.assertEqual(m[("note", 36)].action, "skip")  # explicit wins
            # shipped defaults are NOT re-injected under an explicit cc_map
            self.assertNotIn(("note", 37), m)

    def test_empty_cc_map_disables_defaults_profile_still_applies(self):
        prof = [{"type": "cc", "number": 20, "action": "param", "target": "mode.dither_strength"}]
        with tempfile.TemporaryDirectory() as d:
            base = self._dir_with_profile(d, "MyPort", prof)
            m = self._resolve([], False, "auto", "USB MyPort 1", base)
            self.assertNotIn(("note", 36), m)  # defaults stay disabled
            self.assertIn(("cc", 20), m)  # profile applies

    def test_off_ignores_profile(self):
        prof = [{"type": "note", "number": 36, "action": "jump", "scene": 7}]
        with tempfile.TemporaryDirectory() as d:
            base = self._dir_with_profile(d, "MyPort", prof)
            m = self._resolve(_defaults(), True, "off", "USB MyPort 1", base)
            self.assertEqual(m[("note", 36)].action, "skip")  # default, profile ignored

    def test_named_profile_loads_by_filename(self):
        prof = [{"type": "note", "number": 50, "action": "skip"}]
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            ControllerProfileStore(base / "myctl.json").save("Whatever", prof)
            m = self._resolve(_defaults(), True, "myctl", "UnrelatedPort", base)
            self.assertEqual(m[("note", 50)].action, "skip")

    def test_auto_no_port_yet_is_empty_profile(self):
        prof = [{"type": "note", "number": 36, "action": "jump", "scene": 7}]
        with tempfile.TemporaryDirectory() as d:
            base = self._dir_with_profile(d, "MyPort", prof)
            m = self._resolve(_defaults(), True, "auto", None, base)
            self.assertEqual(m[("note", 36)].action, "skip")  # no match → defaults


class WizardHelperTests(unittest.TestCase):
    def test_detect_encoder_relative(self):
        self.assertTrue(midi_setup.detect_encoder([1, 2, 1, 3, 2]))
        self.assertTrue(midi_setup.detect_encoder([127, 126, 125, 127]))

    def test_detect_encoder_absolute(self):
        self.assertFalse(midi_setup.detect_encoder([0, 20, 40, 60, 90, 127]))
        self.assertFalse(midi_setup.detect_encoder([1, 2]))  # too few

    def test_dominant_control_picks_most_frequent_pressed(self):
        evs = [
            ("cc", 13, 0, True),
            ("cc", 13, 5, True),
            ("cc", 13, 9, True),
            ("note", 36, 100, True),
        ]
        self.assertEqual(midi_setup.dominant_control(evs), ("cc", 13))

    def test_dominant_control_ignores_releases(self):
        evs = [("note", 40, 0, False), ("note", 40, 0, False)]
        self.assertIsNone(midi_setup.dominant_control(evs))

    def test_values_for(self):
        evs = [("cc", 13, 3, True), ("cc", 14, 9, True), ("cc", 13, 5, True)]
        self.assertEqual(midi_setup.values_for(evs, "cc", 13), [3, 5])

    def test_mmc_entry_from_sysex_classification(self):
        # An MMC transport button classifies as ("mmc", cmd) and builds a "mmc" entry.
        msg = types.SimpleNamespace(type="sysex", data=(0x7F, 0x7F, 0x06, 0x02))
        c = mc.classify_message(msg)
        self.assertEqual(c, ("mmc", 0x02, 127, True))
        assert c is not None
        entry = midi_setup.build_transport_entry("transport.play_pause", c[0], c[1])
        self.assertEqual(entry, {"type": "mmc", "number": 2, "action": "transport.play_pause"})

    def test_a_hold_action_is_never_marked_latching(self):
        self.assertNotIn(
            "latching", midi_setup.build_transport_entry("transport.rw", "cc", 1, True)
        )

    def test_the_review_line_shows_the_latching_setting(self):
        for latching, word in ((True, "latching"), (False, "momentary")):
            entry = midi_setup.build_jump_entry("cc", 20, 3, latching)
            self.assertEqual(midi_setup.describe_mapping(entry), f"cc 20 → jump scene=3 ({word})")
        self.assertEqual(
            midi_setup.describe_mapping(midi_setup.build_jump_entry("note", 40, 3)),
            "note 40 → jump scene=3",
        )

    def test_dedupe_last_wins(self):
        maps = [
            {"type": "note", "number": 60, "action": "skip"},
            {"type": "note", "number": 60, "action": "cycle_style"},
        ]
        out = midi_setup.dedupe_mappings(maps)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["action"], "cycle_style")

    def test_build_feedback_block_defaults_and_overrides(self):
        # Defaults come from FeedbackMap; a valid override wins, a bad one is dropped.
        block = midi_setup.build_feedback_block(
            port="Launchpad OUT", overrides={"active": 5, "loaded": 999, "bogus": 1}
        )
        default = mc.FeedbackMap().to_dict()
        self.assertEqual(block["active"], 5)
        self.assertEqual(block["loaded"], default["loaded"])  # out-of-range dropped
        self.assertNotIn("bogus", block)
        self.assertEqual(block["port"], "Launchpad OUT")
        # Round-trips through the runtime reader without loss.
        self.assertEqual(mc.FeedbackMap.from_dict(block).active, 5)

    def test_build_feedback_block_refuses_a_channel_the_listener_cannot_send_on(self):
        block = midi_setup.build_feedback_block(overrides={"channel": 16})
        self.assertEqual(block["channel"], mc.FeedbackMap().channel)

    def test_build_feedback_block_no_port(self):
        block = midi_setup.build_feedback_block()
        self.assertNotIn("port", block)

    def test_learned_entries_validate(self):
        # Everything the wizard can build must pass the config validator, so a
        # saved profile can't produce an invalid cc_map at load time.
        maps = [
            midi_setup.build_transport_entry("transport.stop", "note", 60),
            midi_setup.build_transport_entry("osd.position", "cc", 80, True),
            midi_setup.build_transport_entry("transport.rw", "cc", 81, True),
            midi_setup.build_transport_entry("transport.record", "cc", 82, False),
            midi_setup.build_param_entry(13, "mode.dither_strength"),
            midi_setup.build_jog_entry(20),
            midi_setup.build_jump_entry("pc", 3, 5),
            midi_setup.build_jump_entry("cc", 83, 6, True),
        ]
        cfg = cfgmod.MidiControlCfg(enabled=True, cc_map=maps)
        scene_factory.validate_midi_control_cfg(cfg)  # must not raise
        mc._parse_cc_map(maps)  # runtime parser must accept them too


class ReadBurstTests(unittest.TestCase):
    def test_a_control_that_never_stops_sending_still_ends_the_burst(self):
        # A jittery fader or an expression pedal keeps a CC arriving on every
        # pass, so the settle window after the last message never opens.
        calls = {"n": 0}

        def iter_pending():
            calls["n"] += 1
            if calls["n"] > 100_000:
                raise RuntimeError("the burst never ended")
            return iter([types.SimpleNamespace(type="control_change", control=7, value=64)])

        port = types.SimpleNamespace(iter_pending=iter_pending)
        with mock.patch.object(midi_setup, "time", FrozenClock(0.0, "monotonic", 0.01, sleep=None)):
            events = midi_setup._read_burst(port)
        self.assertEqual(midi_setup.dominant_control(events), ("cc", 7))

    def test_a_pad_press_and_release_settle_into_one_burst(self):
        press = [types.SimpleNamespace(type="note_on", note=36, velocity=100)]
        release = [types.SimpleNamespace(type="note_off", note=36, velocity=0)]
        batches = iter([press, *[[]] * 20, release])
        port = types.SimpleNamespace(iter_pending=lambda: iter(next(batches, [])))
        clock = FrozenClock(0.0, "monotonic", 0.01, sleep=None)
        with mock.patch.object(midi_setup, "time", clock):
            events = midi_setup._read_burst(port, settle_s=0.6, max_burst_s=5.0)
        self.assertEqual(events, [("note", 36, 100, True), ("note", 36, 0, False)])
        self.assertLess(clock.monotonic(), 1.0)


class ReviewTests(unittest.TestCase):
    def test_canceling_the_remove_prompt_returns_to_the_review(self):
        # questionary's ask() answers None when the user presses Ctrl-C.
        q = mock.MagicMock()
        q.select.return_value.ask.side_effect = ["Remove one", "Save these"]
        q.text.return_value.ask.return_value = None
        mappings = [midi_setup.build_jump_entry("note", 40, 0)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reviewed = midi_setup._review(q, mappings)
        self.assertEqual(reviewed, [midi_setup.build_jump_entry("note", 40, 0)])
        self.assertEqual(out.getvalue().count("Learned mappings:"), 2)

    def test_a_negative_index_is_reported_and_removes_nothing(self):
        q = mock.MagicMock()
        q.select.return_value.ask.side_effect = ["Remove one", "Save these"]
        q.text.return_value.ask.return_value = "-1"
        mappings = [
            midi_setup.build_jump_entry("note", 40, 0),
            midi_setup.build_jump_entry("note", 41, 1),
        ]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reviewed = midi_setup._review(q, mappings)
        self.assertEqual(
            reviewed,
            [
                midi_setup.build_jump_entry("note", 40, 0),
                midi_setup.build_jump_entry("note", 41, 1),
            ],
        )
        self.assertIn("(bad index)", out.getvalue())

    def test_an_index_past_the_end_or_not_a_number_removes_nothing(self):
        for answer in ("1", "first"):
            with self.subTest(answer=answer):
                q = mock.MagicMock()
                q.select.return_value.ask.side_effect = ["Remove one", "Save these"]
                q.text.return_value.ask.return_value = answer
                mappings = [midi_setup.build_jump_entry("note", 40, 0)]
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    reviewed = midi_setup._review(q, mappings)
                self.assertEqual(reviewed, [midi_setup.build_jump_entry("note", 40, 0)])
                self.assertIn("(bad index)", out.getvalue())


class _FakeController:
    """An input port on virtual time. Each `press` is a list of (seconds after
    the prompt to press it, cc value); a burst that is told to press starts the
    next one, and `let_go` runs the clock past the end of the current press."""

    def __init__(self, *presses: list[tuple[float, int]], number: int = 20) -> None:
        self.now = 0.0
        self._number = number
        self._presses = list(presses)
        self._queued: list[tuple[float, int]] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def start_press(self) -> None:
        press = self._presses.pop(0) if self._presses else []
        self._queued += [(self.now + after, value) for after, value in press]

    def let_go(self) -> None:
        if self._queued:
            self.now = max(self.now, *(at for at, _ in self._queued))

    def iter_pending(self):
        due = [value for at, value in self._queued if at <= self.now]
        self._queued = [(at, value) for at, value in self._queued if at > self.now]
        return iter(
            [
                types.SimpleNamespace(type="control_change", control=self._number, value=value)
                for value in due
            ]
        )


class LearnButtonTests(unittest.TestCase):
    def _learn(self, controller, let_go_answers=(True,)):
        q = mock.MagicMock()
        answers = list(let_go_answers)

        def answer():
            released = answers.pop(0) if answers else True
            if released:
                controller.let_go()
            return released

        q.confirm.return_value.ask.side_effect = answer
        real_drain = midi_setup._drain

        def drain_then_press(port):
            real_drain(port)
            controller.start_press()

        out = io.StringIO()
        with (
            mock.patch.object(midi_setup, "time", controller),
            mock.patch.object(midi_setup, "_drain", drain_then_press),
            contextlib.redirect_stdout(out),
        ):
            button = midi_setup._learn_button(q, controller)
        return button, q.confirm.return_value.ask.call_count, out.getvalue()

    def test_a_tapped_momentary_button_is_not_latching_and_asks_nothing(self):
        button, asked, _ = self._learn(_FakeController([(1.0, 127), (1.2, 0)]))
        self.assertEqual(button, ("cc", 20, False))
        self.assertEqual(asked, 0)

    def test_a_momentary_button_held_past_the_burst_is_not_latching(self):
        button, asked, _ = self._learn(_FakeController([(1.0, 127), (9.0, 0)]))
        self.assertEqual(button, ("cc", 20, False))
        self.assertEqual(asked, 1)

    def test_answering_that_the_button_is_still_down_asks_again(self):
        button, asked, _ = self._learn(_FakeController([(1.0, 127), (9.0, 0)]), (False, True))
        self.assertEqual(button, ("cc", 20, False))
        self.assertEqual(asked, 2)

    def test_the_let_go_prompt_defaults_to_no(self):
        q = mock.MagicMock()
        midi_setup._wait_until_let_go(q)
        self.assertIs(q.confirm.call_args.kwargs["default"], False)

    def test_a_button_silent_on_letting_go_is_latching(self):
        button, asked, _ = self._learn(_FakeController([(1.0, 127)]))
        self.assertEqual(button, ("cc", 20, True))
        self.assertEqual(asked, 1)

    def test_a_latching_button_learned_on_its_off_press_is_latching(self):
        button, _, out = self._learn(_FakeController([(1.0, 0)], [(1.0, 127)]))
        self.assertEqual(button, ("cc", 20, True))
        self.assertIn("press it once more", out)

    def test_a_momentary_button_already_down_at_the_prompt_is_not_latching(self):
        button, _, _ = self._learn(_FakeController([(1.0, 0)], [(1.0, 127), (1.2, 0)]))
        self.assertEqual(button, ("cc", 20, False))

    def test_a_lone_zero_with_no_second_press_is_skipped_rather_than_guessed(self):
        button, _, _ = self._learn(_FakeController([(1.0, 0)]))
        self.assertIsNone(button)

    def test_a_note_pad_has_no_latching_setting(self):
        q = mock.MagicMock()
        with (
            mock.patch.object(midi_setup, "_drain"),
            mock.patch.object(midi_setup, "_read_burst", return_value=[("note", 40, 100, True)]),
        ):
            self.assertEqual(midi_setup._learn_button(q, mock.Mock()), ("note", 40, None))
        q.confirm.assert_not_called()


class LearnTransportTests(unittest.TestCase):
    def test_a_latching_button_is_saved_latching_except_on_a_hold(self):
        q = mock.MagicMock()
        q.confirm.return_value.ask.return_value = True
        out = io.StringIO()
        with (
            mock.patch.object(
                midi_setup, "_learn_button", return_value=midi_setup.LearnedButton("cc", 20, True)
            ),
            contextlib.redirect_stdout(out),
        ):
            learned = midi_setup._learn_transport(q, mock.Mock())
        self.assertEqual(
            {m["action"]: m.get("latching") for m in learned},
            {
                "transport.play_pause": True,
                "transport.stop": True,
                "transport.record": True,
                "transport.rw": None,
                "transport.ff": None,
                "transport.loop_toggle": True,
                "osd.position": True,
            },
        )
        self.assertIn("learned cc 20 → transport.stop (latching)", out.getvalue())

    def test_the_hint_names_the_key_that_skips(self):
        q = mock.MagicMock()
        q.confirm.return_value.ask.return_value = False
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            midi_setup._learn_transport(q, mock.Mock())
        self.assertIn("n skips it", out.getvalue())


class CtrlCTests(unittest.TestCase):
    """questionary's ask() answers None on Ctrl-C rather than raising."""

    def _assert_cancels(self, step, q: mock.MagicMock) -> None:
        with (
            mock.patch.object(midi_setup, "_drain"),
            mock.patch.object(midi_setup, "_read_burst", return_value=[("note", 40, 100, True)]),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(KeyboardInterrupt),
        ):
            step(q)

    def test_at_the_first_question_of_each_learn_step(self):
        for step in (
            midi_setup._learn_transport,
            midi_setup._learn_knobs,
            midi_setup._learn_scene_jumps,
        ):
            with self.subTest(step=step.__name__):
                q = mock.MagicMock()
                q.confirm.return_value.ask.return_value = None
                self._assert_cancels(lambda q, step=step: step(q, mock.Mock()), q)

    def test_at_the_repeat_question_for_a_scene_jump(self):
        q = mock.MagicMock()
        q.confirm.return_value.ask.side_effect = [True, None]
        self._assert_cancels(lambda q: midi_setup._learn_scene_jumps(q, mock.Mock()), q)

    def test_at_the_question_whether_the_button_is_up(self):
        q = mock.MagicMock()
        q.confirm.return_value.ask.return_value = None
        self._assert_cancels(midi_setup._wait_until_let_go, q)

    def test_at_the_scene_index(self):
        q = mock.MagicMock()
        q.confirm.return_value.ask.side_effect = [True, True, False]
        q.text.return_value.ask.return_value = None
        self._assert_cancels(lambda q: midi_setup._learn_scene_jumps(q, mock.Mock()), q)

    def test_at_a_knob_target(self):
        q = mock.MagicMock()
        q.select.return_value.ask.return_value = None
        self._assert_cancels(lambda q: midi_setup._bind_knobs(q, [(21, False)]), q)

    def test_at_each_feedback_question_the_saved_feedback_is_kept(self):
        saved = {"port": "Launchpad", "loaded": 7}
        mappings = [midi_setup.build_jump_entry("note", 40, 0)]
        for confirms, port, velocity in (
            ([None], "Launchpad", "1"),
            ([True, None], "Launchpad", "1"),
            ([True, False], None, "1"),
            ([True, True], "Launchpad", None),
        ):
            with self.subTest(confirms=confirms, port=port, velocity=velocity):
                q = mock.MagicMock()
                q.confirm.return_value.ask.side_effect = confirms
                q.select.return_value.ask.return_value = port
                q.text.return_value.ask.return_value = velocity
                store = mock.Mock()
                store.feedback.return_value = saved
                fake_mido = mock.Mock()
                fake_mido.get_output_names.return_value = ["Launchpad"]
                with (
                    mock.patch.object(midi_setup, "MIDI_AVAILABLE", True),
                    mock.patch.object(midi_setup, "mido", fake_mido),
                    mock.patch.object(midi_setup, "_ensure_questionary", return_value=q),
                    mock.patch.object(midi_setup, "_pick_port", return_value="Launchpad"),
                    mock.patch.object(
                        midi_setup, "make_controller_profile_store", return_value=store
                    ),
                    mock.patch.object(midi_setup, "_learn_transport", return_value=mappings),
                    mock.patch.object(midi_setup, "_learn_knobs", return_value=[]),
                    mock.patch.object(midi_setup, "_learn_scene_jumps", return_value=[]),
                    mock.patch.object(midi_setup, "_review", return_value=mappings),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(midi_setup.run_setup(), 0)
                store.save.assert_called_once_with("Launchpad", mappings, feedback=saved)


class LearnSceneJumpsTests(unittest.TestCase):
    def test_a_latching_pad_is_saved_latching(self):
        q = mock.MagicMock()
        q.confirm.return_value.ask.side_effect = [True, True, False]
        q.text.return_value.ask.return_value = "4"
        with (
            mock.patch.object(
                midi_setup, "_learn_button", return_value=midi_setup.LearnedButton("cc", 20, True)
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            learned = midi_setup._learn_scene_jumps(q, mock.Mock())
        self.assertEqual(learned, [midi_setup.build_jump_entry("cc", 20, 4, True)])
        self.assertIs(learned[0]["latching"], True)

    def test_a_negative_scene_index_is_reported_and_not_learned(self):
        q = mock.MagicMock()
        q.confirm.return_value.ask.side_effect = [True, True, False]
        q.text.return_value.ask.return_value = "-1"
        out = io.StringIO()
        with (
            mock.patch.object(midi_setup, "_drain"),
            mock.patch.object(midi_setup, "_read_burst", return_value=[("note", 40, 100, True)]),
            contextlib.redirect_stdout(out),
        ):
            learned = midi_setup._learn_scene_jumps(q, mock.Mock())
        self.assertEqual(learned, [])
        self.assertIn("not a scene index — skipped", out.getvalue())


class LearnFeedbackTests(unittest.TestCase):
    def test_an_out_of_range_channel_is_reported_and_not_saved(self):
        q = mock.MagicMock()
        q.confirm.return_value.ask.return_value = True
        answers = {"LED MIDI channel": "16"}
        q.text.side_effect = lambda label, default: mock.Mock(
            ask=mock.Mock(return_value=next((v for k, v in answers.items() if k in label), default))
        )
        out = io.StringIO()
        with (
            mock.patch.object(midi_setup, "_pick_output_port", return_value=None),
            contextlib.redirect_stdout(out),
        ):
            block = midi_setup._learn_feedback(q, None)
        assert block is not None
        self.assertEqual(block["channel"], mc.FeedbackMap().channel)
        self.assertIn("out of range — keeping 0", out.getvalue())

    def test_a_non_number_keeps_the_default_rather_than_the_previous_answer(self):
        q = mock.MagicMock()
        q.confirm.return_value.ask.return_value = True
        q.text.return_value.ask.side_effect = ["5", "not a number", "21", "21", "0"]
        out = io.StringIO()
        with (
            mock.patch.object(midi_setup, "_pick_output_port", return_value=None),
            contextlib.redirect_stdout(out),
        ):
            block = midi_setup._learn_feedback(q, None)
        assert block is not None
        self.assertEqual(block["loaded"], 5)
        self.assertEqual(block["armed"], mc.FeedbackMap().armed)
        self.assertIn("not a number — keeping 13", out.getvalue())

    def test_only_the_velocity_prompts_say_velocity(self):
        q = mock.MagicMock()
        q.confirm.return_value.ask.return_value = True
        q.text.return_value.ask.return_value = "0"
        out = io.StringIO()
        with (
            mock.patch.object(midi_setup, "_pick_output_port", return_value=None),
            contextlib.redirect_stdout(out),
        ):
            midi_setup._learn_feedback(q, None)
        self.assertIn("LED feedback lights your controller's pads", out.getvalue())
        labels = [c.args[0].strip() for c in q.text.call_args_list]
        self.assertEqual(
            labels,
            [
                "loaded clip (dim) velocity",
                "arming clip (blinks) velocity",
                "live clip (bright) velocity",
                "enabled effect layer velocity",
                "LED MIDI channel (0-based)",
            ],
        )


class LiveTargetsDriftTests(unittest.TestCase):
    """live_targets() must expose exactly the LIVE_PARAMS/LIVE_CHOICES declared
    across the effect/generator/mode/scope registries — same spirit as the
    LIVE_CHOICES ↔ [color] metadata pin in test_live_tune.py."""

    def _declared(self) -> set[str]:
        from c64cast.scenes import effects, generators
        from c64cast.sid import voice_scope
        from c64cast.video import modes as modesmod

        declared: set[str] = set()

        def add(holder, cls):
            for pname in getattr(cls, "LIVE_PARAMS", {}) or {}:
                declared.add(f"{holder}.{pname}")
            for pname in getattr(cls, "LIVE_CHOICES", {}) or {}:
                declared.add(f"{holder}.{pname}")

        def walk(cls):
            for sub in cls.__subclasses__():
                if getattr(sub, "name", ""):
                    add("mode", sub)
                walk(sub)

        walk(modesmod.DisplayMode)
        for cls in effects.REGISTRY.values():
            add("effect", cls)
        for cls in generators.REGISTRY.values():
            add("source", cls)
        add("scene", voice_scope.VoiceScopeRenderer)
        return declared

    def test_live_targets_matches_registries(self):
        exposed = {t.target for t in introspect.live_targets()}
        self.assertEqual(exposed, self._declared())

    def test_scalar_vs_choice_kind(self):
        for t in introspect.live_targets():
            if t.kind == "scalar":
                self.assertIsNotNone(t.lo)
                self.assertIsNotNone(t.hi)
                self.assertFalse(t.choices)
            else:
                self.assertEqual(t.kind, "choice")
                self.assertTrue(t.choices)

    def test_groups_present(self):
        groups = {t.group for t in introspect.live_targets()}
        self.assertEqual(groups, {"Color pipeline", "Effect", "Generator", "Scope"})


class _OsdScene:
    def __init__(self):
        from c64cast.scenes import scenes

        self.osd = scenes.OsdState()


class PlaylistCycleOsdTests(unittest.TestCase):
    """The real Playlist.cycle_osd logic, driven on a minimal stand-in self.
    It reaches self.current, self.performance_mode and self.log, since the
    double-tap hide now goes through set_performance_mode."""

    def _call(self, ns, *, double_tap):
        Playlist.cycle_osd(ns, double_tap=double_tap)  # type: ignore[arg-type]

    def _stand_in(self, scene):
        ns = types.SimpleNamespace(
            current=scene,
            performance_mode=False,
            log=logging.getLogger("c64cast.app.playlist"),
        )
        ns.set_performance_mode = lambda on, _ns=ns: Playlist.set_performance_mode(_ns, on)  # type: ignore[arg-type]
        return ns

    def test_tap_toggles_corner(self):
        s = _OsdScene()
        ns = self._stand_in(s)
        self.assertEqual(s.osd.position, "bottom")
        self._call(ns, double_tap=False)
        self.assertEqual(s.osd.position, "top")
        self._call(ns, double_tap=False)
        self.assertEqual(s.osd.position, "bottom")

    def test_double_tap_hides_at_the_run_level_not_just_this_scene(self):
        # It used to write osd.enabled, which safe_setup does not re-stamp, so
        # the hide came undone on the next auto-advance.
        s = _OsdScene()
        ns = self._stand_in(s)
        with self.assertLogs("c64cast.app.playlist", level="INFO"):
            self._call(ns, double_tap=True)
        self.assertTrue(ns.performance_mode)
        self.assertTrue(s.osd.suppressed)
        self.assertFalse(s.osd.visible)
        self.assertTrue(s.osd.enabled, "the static config gate must be left alone")

    def test_tap_while_config_disabled_reenables(self):
        # Re-pointing the hide at `suppressed` alone would have cost this: one tap
        # brings up an OSD that [midi_control].osd = "off" had disabled.
        s = _OsdScene()
        s.osd.enabled = False
        ns = self._stand_in(s)
        self._call(ns, double_tap=False)
        self.assertTrue(s.osd.visible)

    def test_tap_while_hidden_by_performance_mode_brings_it_back(self):
        s = _OsdScene()
        ns = self._stand_in(s)
        with self.assertLogs("c64cast.app.playlist", level="INFO"):
            self._call(ns, double_tap=True)
            self._call(ns, double_tap=False)
        self.assertFalse(ns.performance_mode)
        self.assertTrue(s.osd.visible)

    def test_none_scene_is_noop(self):
        ns = self._stand_in(None)
        self._call(ns, double_tap=False)  # must not raise


class _OsdPlaylist:
    """Records cycle_osd(double_tap=...) calls for the listener double-tap test."""

    def __init__(self):
        self.name = "s"
        self.calls: list[bool] = []
        self.current = _OsdScene()

    def cycle_osd(self, *, double_tap):
        self.calls.append(double_tap)


class OsdPositionDispatchTests(unittest.TestCase):
    def _dispatch_osd(self, listener, pl, at):
        mapping = mc._CCMapping(kind="cc", number=80, action="osd.position")
        with mock.patch.object(mc, "time", FrozenClock(at, "monotonic")):
            listener._apply(pl, mapping, 127, True)

    def test_double_tap_timing(self):
        pl = _OsdPlaylist()
        lis = mc.MidiControlListener({"s": pl}, cc_map=[])  # type: ignore[dict-item]
        self._dispatch_osd(lis, pl, at=100.0)  # first tap → not double
        self._dispatch_osd(lis, pl, at=100.1)  # within window → double
        self._dispatch_osd(lis, pl, at=101.0)  # after window → not double
        self.assertEqual(pl.calls, [False, True, False])


class ConfigFieldTests(unittest.TestCase):
    def test_controller_profile_round_trips(self):
        from c64cast.app import config_serialize

        cfg = cfgmod.Config()
        cfg.midi_control.controller_profile = "my-keylab"
        cfg.midi_control.enabled = True
        text = config_serialize.dumps(cfg)
        self.assertIn("my-keylab", text)
        reloaded = _load_from_string(text)
        self.assertEqual(reloaded, cfg)

    def test_cc_map_is_default_not_serialized(self):
        from c64cast.app import config_serialize

        cfg = cfgmod.Config()
        cfg.midi_control.cc_map_is_default = False  # internal — never emitted
        self.assertNotIn("cc_map_is_default", config_serialize.dumps(cfg))

    def test_validate_accepts_new_action_and_profile(self):
        cfg = cfgmod.MidiControlCfg(
            enabled=True,
            controller_profile="off",
            cc_map=[{"type": "cc", "number": 80, "action": "osd.position"}],
        )
        scene_factory.validate_midi_control_cfg(cfg)  # must not raise

    def test_validate_rejects_empty_profile(self):
        cfg = cfgmod.MidiControlCfg(enabled=True, controller_profile="")
        with self.assertRaises(cfgmod.ConfigError):
            scene_factory.validate_midi_control_cfg(cfg)


def _load_from_string(text: str) -> cfgmod.Config:
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
        f.write(text)
        path = f.name
    try:
        with mock.patch.dict("os.environ", {"C64CAST_SETTINGS": path + ".nonexistent"}):
            return cfgmod.load(path)
    finally:
        Path(path).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
