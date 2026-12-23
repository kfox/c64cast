"""The web console's MIDI learn session and controller-profile editing.

Every port here belongs to a :class:`FakeMidiSystem`; nothing reaches the host's MIDI system.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from _fakes import FakeMidiSystem, FrozenClock, wait_for

from c64cast.app import paths
from c64cast.control import midi_control, midi_learn, midi_profiles
from c64cast.control.midi_learn import (
    SETTLE_S,
    Ask,
    Ear,
    LearnRefused,
    MidiLearner,
    PortUnavailable,
    SessionGone,
    Shape,
    ShowState,
)
from c64cast.control.performance import PerformanceSession
from c64cast.control.transport import ControllerProfileStore, TransportSession

PORT = "Launchpad X MIDI"


def cc(number: int, value: int) -> SimpleNamespace:
    return SimpleNamespace(type="control_change", channel=0, control=number, value=value)


def program_change(number: int) -> SimpleNamespace:
    return SimpleNamespace(type="program_change", channel=0, program=number)


class EarTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ear = Ear()
        self.now = 100.0

    def hear(self, number: int, *values: int, kind: str = "cc") -> None:
        for value in values:
            self.ear.hear((kind, number, value, kind == "cc" or value > 0), self.now)

    def pause(self) -> None:
        self.now += 2 * SETTLE_S

    def heard(self) -> midi_learn.Heard:
        heard = self.ear.heard(self.now)
        assert heard is not None
        return heard

    def test_silence_is_nothing_heard(self) -> None:
        self.assertIsNone(self.ear.heard(self.now))

    def test_a_note_needs_no_question(self) -> None:
        self.hear(36, 90, 0, kind="note")
        heard = self.heard()
        self.assertEqual((heard.kind, heard.number), ("note", 36))
        self.assertEqual((heard.shape, heard.latching, heard.ask), (None, None, None))

    def test_a_release_alone_is_not_a_control(self) -> None:
        self.hear(36, 0, kind="note")
        self.assertIsNone(self.ear.heard(self.now))

    def test_a_swept_knob(self) -> None:
        self.hear(14, *range(20, 100, 7))
        self.assertEqual(self.heard().shape, Shape.KNOB)
        self.assertIsNone(self.heard().ask)

    def test_an_endless_encoder(self) -> None:
        self.hear(14, 1, 2, 1, 127, 126, 1)
        self.assertEqual(self.heard().shape, Shape.ENCODER)

    def test_a_tapped_momentary_button(self) -> None:
        self.hear(20, 127, 0)
        heard = self.heard()
        self.assertEqual((heard.shape, heard.latching, heard.ask), (Shape.BUTTON, False, None))

    def test_a_latching_button_is_one_that_stays_silent_when_let_go(self) -> None:
        self.hear(20, 127)
        self.assertEqual((self.heard().latching, self.heard().ask), (None, None))
        self.pause()
        self.assertEqual(self.heard().ask, Ask.FINGER_OFF)
        self.ear.finger_off()
        self.assertEqual((self.heard().latching, self.heard().ask), (True, None))

    def test_a_low_value_alone_asks_for_another_press(self) -> None:
        self.hear(20, 0)
        self.pause()
        self.assertEqual(self.heard().ask, Ask.FINGER_OFF)
        self.ear.finger_off()
        self.assertEqual(self.heard().ask, Ask.PRESS_AGAIN)
        self.hear(20, 127)
        self.pause()
        self.assertEqual(self.heard().ask, Ask.FINGER_OFF)
        self.ear.finger_off()
        self.assertIs(self.heard().latching, True)

    def test_a_momentary_button_held_down_is_not_taken_for_a_latching_one(self) -> None:
        self.hear(20, 127)
        self.pause()
        self.assertEqual(self.heard().ask, Ask.FINGER_OFF)
        self.hear(20, 0)
        self.assertIsNone(self.heard().ask)
        self.pause()
        self.assertEqual(self.heard().ask, Ask.PRESS_AGAIN)
        self.hear(20, 127, 0)
        self.assertEqual((self.heard().latching, self.heard().ask), (False, None))

    def test_the_last_control_touched_wins(self) -> None:
        self.hear(20, 127, 0)
        self.heard()
        self.pause()
        self.hear(14, *range(20, 100, 7))
        self.assertEqual((self.heard().number, self.heard().shape), (14, Shape.KNOB))

    def test_a_second_button_is_judged_on_its_own_presses(self) -> None:
        self.hear(20, 127, 0)
        self.heard()
        self.pause()
        self.hear(21, 127)
        self.pause()
        self.assertEqual((self.heard().latching, self.heard().ask), (None, Ask.FINGER_OFF))

    def test_a_pad_let_go_after_a_knob_does_not_hide_the_knob(self) -> None:
        self.hear(36, 90, kind="note")
        self.heard()
        self.pause()
        self.hear(14, *range(20, 100, 7))
        self.pause()
        self.hear(36, 0, kind="note")
        heard = self.heard()
        self.assertEqual((heard.number, heard.value, heard.shape), (14, 97, Shape.KNOB))

    def test_forget_starts_over(self) -> None:
        self.hear(20, 127, 0)
        self.heard()
        self.ear.forget()
        self.assertIsNone(self.ear.heard(self.now))


class LearnerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.midi = FakeMidiSystem(PORT)
        for name, value in (("mido", self.midi), ("MIDI_AVAILABLE", True)):
            patcher = mock.patch.object(midi_learn, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.show = ShowState(epoch=("idle", 0), in_transit=False, listener=None)
        self.learner = MidiLearner(lambda: self.show)
        self.addCleanup(self.learner.close)

    def start(self, *, borrow: bool = False) -> str:
        return str(self.learner.start(PORT, borrow=borrow)["id"])

    def poll(self, session_id: str) -> dict:
        return self.learner.poll(session_id, finger_off=False, forget=False)

    def until(self, condition) -> None:
        self.assertTrue(wait_for(condition, timeout_s=5.0), "gave up waiting")


class LearnSessionTest(LearnerTestCase):
    def test_a_press_reaches_the_poll(self) -> None:
        session = self.start()
        self.midi.opened[0].feed(cc(20, 127))
        self.midi.opened[0].feed(cc(20, 0))
        self.until(lambda: self.poll(session)["heard"])
        heard = self.poll(session)["heard"]
        self.assertEqual((heard["kind"], heard["number"], heard["latching"]), ("cc", 20, False))

    def test_stop_closes_the_port(self) -> None:
        session = self.start()
        self.learner.stop(session)
        self.assertTrue(self.midi.opened[0].closed)
        self.assertEqual(self.poll(session)["ended"], "Learning stopped.")

    def test_an_abandoned_session_closes_its_port_and_frees_the_seat(self) -> None:
        with mock.patch.object(midi_learn, "LEASE_S", 0.02):
            abandoned = self.start()
            self.assertTrue(wait_for(lambda: self.midi.opened[0].closed, 5.0))
        self.until(lambda: self.poll(abandoned)["ended"])
        self.assertIn("stopped asking", self.poll(abandoned)["ended"])
        self.start()
        self.assertEqual(len(self.midi.opened), 2)

    def test_polling_keeps_a_session_open(self) -> None:
        clock = FrozenClock(100.0, "monotonic")
        passes = 0

        def show() -> ShowState:
            nonlocal passes
            passes += 1
            return self.show

        self.learner._show = show
        with mock.patch.object(midi_learn, "time", clock):
            session = self.start()
            for _ in range(3):
                clock.advance(0.8 * midi_learn.LEASE_S)
                self.poll(session)
                seen = passes
                self.until(lambda seen=seen: passes > seen + 1 or self.poll(session)["ended"])
            self.assertIsNone(self.poll(session)["ended"])
            self.learner.stop(session)

    def test_one_owner_at_a_time(self) -> None:
        self.start()
        with self.assertRaisesRegex(LearnRefused, "another browser"):
            self.start()
        self.assertEqual(len(self.midi.opened), 1)

    def test_another_session_id_reaches_nothing(self) -> None:
        self.start()
        with self.assertRaises(SessionGone):
            self.poll("guess")
        with self.assertRaises(SessionGone):
            self.learner.stop("guess")
        self.assertFalse(self.midi.opened[0].closed)

    def test_a_port_that_fails_while_listening_is_closed(self) -> None:
        with self.assertLogs("c64cast._pollthread", "ERROR"):
            session = self.start()
            self.midi.opened[0].poll = mock.Mock(side_effect=OSError("gone"))
            self.assertTrue(wait_for(lambda: self.midi.opened[0].closed, 5.0))
            self.until(lambda: self.poll(session)["ended"])

    def test_a_port_that_is_not_there(self) -> None:
        with self.assertRaisesRegex(PortUnavailable, "not connected"):
            self.learner.start("../../etc/passwd", borrow=False)

    def test_a_port_that_will_not_open(self) -> None:
        for failure in (OSError("busy"), ValueError("bad"), ImportError("no rtmidi")):
            with (
                self.subTest(failure=failure),
                mock.patch.object(self.midi, "open_input", side_effect=failure),
                self.assertLogs("c64cast.control.midi_learn", "WARNING") as logs,
                self.assertRaisesRegex(PortUnavailable, "could not open") as refused,
            ):
                self.start()
            self.assertNotIn(str(failure), str(refused.exception))
            self.assertIn(str(failure), logs.output[0])

    def test_without_the_midi_extra(self) -> None:
        with (
            mock.patch.object(midi_learn, "MIDI_AVAILABLE", False),
            self.assertRaisesRegex(PortUnavailable, "'midi' extra"),
        ):
            self.start()


class LearnDuringAShowTest(LearnerTestCase):
    """The show's listener holds the port, and would act on every press."""

    def setUp(self) -> None:
        super().setUp()
        self.playlist = mock.MagicMock()
        self.playlist.pause_event = threading.Event()
        self.playlist.skip_event = threading.Event()
        self.listener = midi_control.MidiControlListener(
            {"main": self.playlist},
            [
                {"type": "cc", "number": 20, "action": "skip"},
                {"type": "cc", "number": 21, "action": "transport.ff"},
                {"type": "pc", "number": 1, "action": "transport.rw"},
                {"type": "pc", "number": 2, "action": "clip_launch", "slot": 1},
                {"type": "pc", "number": 3, "action": "clip_launch", "slot": 2},
            ],
        )
        self.listener._opened_port_name = PORT
        self.show = ShowState(epoch=("running", 1), in_transit=False, listener=self.listener)

    def test_a_held_port_is_not_taken_without_agreement(self) -> None:
        with self.assertRaisesRegex(LearnRefused, "go-ahead"):
            self.start()
        self.listener._dispatch(cc(20, 127))
        self.assertTrue(self.playlist.skip_event.is_set())

    def test_a_borrowed_controller_teaches_instead_of_acting(self) -> None:
        session = self.start(borrow=True)
        self.assertEqual(self.midi.opened, [])
        self.listener._dispatch(cc(20, 127))
        self.assertFalse(self.playlist.skip_event.is_set())
        self.assertEqual(self.poll(session)["heard"]["number"], 20)

        self.learner.stop(session)
        self.listener._dispatch(cc(20, 127))
        self.assertTrue(self.playlist.skip_event.is_set())

    def test_the_clock_still_reaches_the_show(self) -> None:
        self.start(borrow=True)
        self.listener._dispatch(SimpleNamespace(type="clock"))
        self.playlist.tempo.feed_message.assert_called_once()

    def test_a_held_control_is_released_when_the_port_is_lent(self) -> None:
        self.listener._dispatch(cc(21, 127))
        self.assertTrue(self.listener._held_inputs)
        self.start(borrow=True)
        self.assertEqual(self.listener._held_inputs, {})

    def test_a_scrub_only_a_second_press_would_stop_ends_when_the_port_is_lent(self) -> None:
        transport = self.playlist.transport = TransportSession()
        self.listener._dispatch(program_change(1))
        transport.tick(self.playlist, 1.0)
        self.assertIn("rw", transport._held)
        self.start(borrow=True)
        transport.tick(self.playlist, 2.0)
        self.assertEqual(transport._held, {})

    def test_a_gate_clip_only_a_second_press_would_end_ends_when_the_port_is_lent(self) -> None:
        performance = self.playlist.performance = PerformanceSession(
            [
                {"slot": 1, "launch": "gate", "quantize": "off"},
                {"slot": 2, "launch": "gate", "quantize": "bar"},
            ]
        )
        self.playlist.tempo.beat_phase = self.playlist.tempo.bar_phase = 0.0
        self.playlist.setup_failed.return_value = False
        self.playlist.build_performance_scene = lambda _clip: SimpleNamespace(is_done=False)

        def show_scene(scene: object) -> bool:
            self.playlist.current = scene
            return True

        self.playlist.perf_swap_scene = show_scene

        def slots() -> tuple[int | None, int | None]:
            performance.service(self.playlist)
            return performance.active_slot, performance.armed_slot

        self.listener._dispatch(program_change(2))
        self.until(lambda: slots() == (1, None))
        self.listener._dispatch(program_change(3))
        self.assertEqual(slots(), (1, 2))
        self.start(borrow=True)
        self.assertEqual(slots(), (None, None))

    def test_a_press_under_way_when_the_port_is_lent_is_released_too(self) -> None:
        lender = threading.Thread(target=self.listener.lend, args=(lambda _msg: None,))

        def lend_meanwhile(event) -> None:
            if event.pressed:
                lender.start()
                lender.join(0.2)

        self.playlist.transport.enqueue.side_effect = lend_meanwhile
        self.listener._dispatch(cc(21, 127))
        lender.join(5.0)
        self.assertEqual(self.listener._held_inputs, {})

    def test_a_port_the_show_does_not_hold_needs_no_agreement(self) -> None:
        self.listener._opened_port_name = "Another"
        self.start()
        self.assertEqual(len(self.midi.opened), 1)

    def test_a_show_that_starts_or_ends_ends_the_session(self) -> None:
        session = self.start(borrow=True)
        self.show = ShowState(epoch=("stopping", 1), in_transit=True, listener=None)
        self.until(lambda: self.poll(session)["ended"])
        self.assertIn("show started or ended", self.poll(session)["ended"])
        self.assertIsNone(self.listener._borrower)
        with self.assertRaisesRegex(LearnRefused, "starting or stopping"):
            self.start()


class ProfileTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp()) / "controllers"
        self.midi = FakeMidiSystem(PORT, outputs=("Launchpad X OUT",))
        for patcher in (
            mock.patch.object(paths, "controllers_dir", return_value=self.dir),
            mock.patch.object(midi_profiles, "mido", self.midi),
            mock.patch.object(midi_profiles, "MIDI_AVAILABLE", True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def overview(self) -> dict:
        idle = ShowState(epoch=("idle", 0), in_transit=False, listener=None)
        out = midi_profiles.overview(idle)
        json.dumps(out, allow_nan=False, ensure_ascii=False).encode("utf-8")
        return out

    def controller(self, port: str = PORT) -> dict:
        return next(c for c in self.overview()["controllers"] if c["port"] == port)

    def write(self, name: str, text: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / name).write_text(text, encoding="utf-8")


SKIP = {"type": "note", "number": 36, "action": "skip"}


class ProfileOverviewTest(ProfileTestCase):
    def test_a_new_controller(self) -> None:
        controller = self.controller()
        self.assertIsNone(controller["profile"])
        self.assertEqual(controller["mappings"], [])
        self.assertIsNone(controller["problem"])

    def test_a_profile_whose_controller_is_unplugged_is_still_there(self) -> None:
        midi_profiles.save("Old Keys", [SKIP])
        self.assertEqual(self.controller("Old Keys")["mappings"], [SKIP])

    def test_a_port_renamed_by_the_system_starts_from_the_profile_a_show_would_use(self) -> None:
        midi_profiles.save("Launchpad X", [SKIP])
        controller = self.controller()
        self.assertEqual(controller["learned_as"], "Launchpad X")
        self.assertEqual(controller["mappings"], [SKIP])

    def test_the_midi_system_failing_is_a_sentence(self) -> None:
        for failure in (OSError("no sequencer"), ImportError("no rtmidi")):
            with self.subTest(failure=failure):
                self.midi.failure = failure
                with self.assertLogs("c64cast.control.midi_profiles", "WARNING") as logs:
                    problem = self.overview()["problem"]
                self.assertIn("did not answer", problem)
                self.assertNotIn(str(failure), problem)
                self.assertIn(str(failure), logs.output[0])

    def test_without_the_midi_extra_saved_profiles_still_show(self) -> None:
        midi_profiles.save(PORT, [SKIP])
        with mock.patch.object(midi_profiles, "MIDI_AVAILABLE", False):
            out = self.overview()
        self.assertFalse(out["available"])
        self.assertIn("'midi' extra", out["problem"])
        self.assertEqual(out["controllers"][0]["mappings"], [SKIP])

    def test_a_profile_no_show_would_load_says_why(self) -> None:
        bad = {"port": PORT, "mappings": [{"type": "note", "number": 900, "action": "skip"}]}
        self.write("launchpad-x-midi.json", json.dumps(bad))
        self.assertIn("0..127", self.controller()["problem"])

    def test_values_json_cannot_carry(self) -> None:
        for value in ("NaN", '"\\ud800"'):
            with self.subTest(value=value):
                self.write(
                    "launchpad-x-midi.json",
                    f'{{"port": "{PORT}", "mappings": [], "feedback": {{"active": {value}}}}}',
                )
                self.assertIn("not JSON", self.controller()["problem"])
                midi_profiles.save(PORT, [SKIP])
                self.assertIsNone(self.controller()["problem"])

    def test_a_corrupt_profile_says_saving_replaces_it(self) -> None:
        for raw in (b"{", b'{"port": "Launchpad X MIDI", "comment": "\xe9"}'):
            with self.subTest(raw=raw):
                self.dir.mkdir(exist_ok=True)
                (self.dir / "launchpad-x-midi.json").write_bytes(raw)
                self.assertIn("cannot be read", self.controller()["problem"])
                midi_profiles.save(PORT, [SKIP])
                self.assertIsNone(self.controller()["problem"])

    def test_a_profile_whose_port_name_json_cannot_carry_hides_only_itself(self) -> None:
        self.write("other.json", '{"port": "\\ud800", "mappings": []}')
        self.assertEqual([c["port"] for c in self.overview()["controllers"]], [PORT])

    def test_a_copied_profile_is_not_a_second_controller(self) -> None:
        for name in ("old-grid.json", "old-grid-backup.json"):
            self.write(name, '{"port": "Old Grid", "mappings": []}')
        ports = [c["port"] for c in self.overview()["controllers"]]
        self.assertEqual(ports, [PORT, "Old Grid"])


class ProfileSaveTest(ProfileTestCase):
    def test_the_listener_loads_what_was_saved_beside_a_copy(self) -> None:
        self.write("launchpad-x-midi-backup.json", json.dumps({"port": PORT, "mappings": []}))
        self.write("launchpad-x-midi.json", json.dumps({"port": PORT, "mappings": []}))
        midi_profiles.save(PORT, [SKIP])
        effective = midi_control.resolve_effective_cc_map([], True, "auto", PORT)
        self.assertEqual(effective, [SKIP])

    def test_the_listener_loads_what_was_saved(self) -> None:
        midi_profiles.save(PORT, [SKIP])
        effective = midi_control.resolve_effective_cc_map([], True, "auto", PORT)
        self.assertEqual(effective, [SKIP])

    def test_feedback_and_unknown_keys_survive_a_round_trip(self) -> None:
        feedback = {"active": 9, "port": "Out", "note": "mine"}
        extra = {**SKIP, "comment": "red button"}
        self.write(
            "launchpad-x-midi.json",
            json.dumps({"port": PORT, "mappings": [extra], "feedback": feedback, "author": "me"}),
        )
        name = midi_profiles.save(PORT, self.controller()["mappings"])
        saved = json.loads((self.dir / f"{name}.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["feedback"], feedback)
        self.assertEqual(saved["mappings"], [extra])
        self.assertEqual(saved["author"], "me")

    def test_a_renamed_port_takes_its_pad_lights_along(self) -> None:
        ControllerProfileStore(self.dir / "launchpad-x.json").save(
            "Launchpad X", [SKIP], feedback={"active": 9}
        )
        midi_profiles.save(PORT, [SKIP])
        self.assertEqual(self.controller()["feedback"], {"active": 9})
        self.assertEqual(self.controller()["learned_as"], "")

    def test_changing_pad_lights_changes_only_those(self) -> None:
        midi_profiles.save(PORT, [SKIP], {"active": 9, "port": "Out"})
        midi_profiles.save(PORT, [SKIP], {"loaded": 3})
        self.assertEqual(self.controller()["feedback"], {"active": 9, "loaded": 3, "port": "Out"})
        midi_profiles.save(PORT, [SKIP], {"port": ""})
        self.assertEqual(self.controller()["feedback"], {"active": 9, "loaded": 3})

    def test_a_saved_output_that_is_not_text_does_not_block_pad_lights(self) -> None:
        self.write(
            "launchpad-x-midi.json",
            json.dumps({"port": PORT, "mappings": [], "feedback": {"port": 3}}),
        )
        midi_profiles.save(PORT, [SKIP], {"active": 9})
        self.assertEqual(self.controller()["feedback"]["active"], 9)

    def test_the_last_mapping_of_a_control_wins(self) -> None:
        midi_profiles.save(PORT, [SKIP, {**SKIP, "action": "pause"}])
        self.assertEqual([m["action"] for m in self.controller()["mappings"]], ["pause"])

    def test_a_hostile_port_name_stays_in_the_profile_directory(self) -> None:
        for port in ("../../outside", "/etc/passwd", "..\\..\\x", "a\x00b", "." * 80, "x" * 256):
            with self.subTest(port=port):
                name = midi_profiles.save(port, [SKIP])
                self.assertTrue((self.dir / f"{name}.json").is_file())
                self.assertRegex(name, r"^[a-z0-9-]+$")
        self.assertEqual({p.parent for p in self.dir.parent.rglob("*.json")}, {self.dir})

    def test_what_is_refused(self) -> None:
        too_many = [SKIP] * (midi_profiles.MAX_MAPPINGS + 1)
        refused: dict[str, tuple] = {
            "no port": ("", [SKIP]),
            "a port that is not text": (7, [SKIP]),
            "a port name without end": ("x" * 257, [SKIP]),
            "mappings that are not a list": (PORT, {"0": SKIP}),
            "too many mappings": (PORT, too_many),
            "an entry that is not a table": (PORT, ["skip"]),
            "an unknown action": (PORT, [{**SKIP, "action": "format_disk"}]),
            "a lone surrogate": (PORT, [{**SKIP, "comment": "\ud800"}]),
            "a surrogate port": ("\ud800", [SKIP]),
            "not a number": (PORT, [{**SKIP, "comment": float("nan")}]),
            "an unknown pad light": (PORT, [SKIP], {"sparkle": 1}),
            "a pad light out of range": (PORT, [SKIP], {"active": 128}),
            "pad lights that are not a table": (PORT, [SKIP], [1]),
            "a pad-light port that is not text": (PORT, [SKIP], {"port": 3}),
        }
        for why, args in refused.items():
            with self.subTest(why), self.assertRaises(midi_profiles.ProfileRejected):
                midi_profiles.save(*args)
        self.assertFalse(self.dir.exists())


if __name__ == "__main__":
    unittest.main()
