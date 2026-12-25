"""`scene_factory.DisplaySwitch`: which display modes a scene can move to, on
each machine and beside each sound."""

from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

from _fakes import FakeAPI, make_psid, quiet_logging

from c64cast.app.config import Config, SceneCfg
from c64cast.app.scene_factory import DISPLAY_CYCLE, build_scene
from c64cast.audio.audio import AudioStreamer
from c64cast.audio.audio_source import SidFileAudioSource
from c64cast.hw.backend import (
    TEENSYROM_PROFILE,
    ULTIMATE_64_LINK_COST,
    ULTIMATE_64_LINK_LIMITS,
    ULTIMATE_II_PLUS_LINK_COST,
    ULTIMATE_II_PLUS_LINK_LIMITS,
    ULTIMATE_PROFILE,
    C64Backend,
    HardwareProfile,
)
from c64cast.hw.c64 import BITMAP_REGION, MCM_CHARSET_REGION, SCREEN_REGION
from c64cast.scenes.scenes import Scene
from c64cast.video.video import WebcamSource

U64 = ULTIMATE_PROFILE.with_link_cost(ULTIMATE_64_LINK_COST).with_link_limits(
    ULTIMATE_64_LINK_LIMITS
)
U2P = ULTIMATE_PROFILE.with_link_cost(ULTIMATE_II_PLUS_LINK_COST).with_link_limits(
    ULTIMATE_II_PLUS_LINK_LIMITS
)
TR = TEENSYROM_PROFILE

C64_MODES = {"petscii", "mcm", "dmcm", "hires", "mhires"}
KAWARI_MODES = {"kawari160", "kawari320"}
REU_16_MB = 16 << 20


def _machine(
    profile: HardwareProfile, *, kawari: bool = False, reu_bytes: int | None = REU_16_MB
) -> FakeAPI:
    api = FakeAPI()
    if profile.family != "tr":
        profile = replace(profile, reu_size_bytes=reu_bytes)
    api.profile = profile
    cast(Any, api).kawari = (
        SimpleNamespace(info=SimpleNamespace(has_hires=True)) if kawari else None
    )
    return api


class _SwitchTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = Config()
        self.cfg.ultimate64.system = "NTSC"

    def _file(self, suffix: str, content: bytes = b"") -> str:
        fd, path = tempfile.mkstemp(suffix=suffix)
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        self.addCleanup(os.remove, path)
        return path

    def _scene(
        self,
        api: FakeAPI,
        s: SceneCfg | None = None,
        *,
        audio: bool = False,
        sampler: bool = False,
        is_ensemble: bool = False,
    ) -> Scene:
        with quiet_logging():
            scene = build_scene(
                s or SceneCfg(type="generative", source="plasma", display="mhires"),
                self.cfg,
                cast(C64Backend, api),
                cast(AudioStreamer, MagicMock(sample_rate=12000)) if audio else None,
                cast(WebcamSource, SimpleNamespace()),
                reu_available=True,
                sampler_available=sampler,
                is_ensemble=is_ensemble,
            )
        self.addCleanup(scene.teardown)
        return scene

    def _displays(self, *args: Any, **kwargs: Any) -> tuple[str, ...]:
        scene = self._scene(*args, **kwargs)
        assert scene.display_switch is not None
        return scene.display_switch.displays(scene)


class MachineTest(_SwitchTestCase):
    def test_only_a_machine_with_a_kawari_offers_its_modes(self):
        for profile in (U64, U2P, TR):
            for kawari in (False, True):
                with self.subTest(machine=profile.name, kawari=kawari):
                    offered = set(self._displays(_machine(profile, kawari=kawari)))
                    self.assertEqual(offered, C64_MODES | (KAWARI_MODES if kawari else set()))

    def test_a_kawari_on_an_ultimate_needs_reu_room_for_its_frames(self):
        for size, offered in ((None, set()), (128 << 10, set()), (512 << 10, KAWARI_MODES)):
            with (
                self.subTest(reu_bytes=size),
                patch("c64cast.hw.hw_provision.reu_bytes", return_value=size),
            ):
                shown = set(self._displays(_machine(U2P, kawari=True)))
                self.assertEqual(shown & KAWARI_MODES, offered)

    def test_the_reu_is_asked_about_only_on_first_use_and_once(self):
        with patch("c64cast.hw.hw_provision.reu_bytes", return_value=REU_16_MB) as asked:
            scene = self._scene(_machine(U2P, kawari=True))
            asked.assert_not_called()
            assert scene.display_switch is not None
            scene.display_switch.displays(scene)
            calls = asked.call_count
            scene.display_switch.displays(scene)
            self.assertEqual(asked.call_count, calls)

    def test_the_list_starts_at_the_mode_on_screen_and_wraps(self):
        scene = self._scene(_machine(TR, kawari=True))
        switch = scene.display_switch
        assert switch is not None
        for i, name in enumerate(DISPLAY_CYCLE):
            scene.display_mode = switch.build(name)
            self.assertEqual(switch.displays(scene), DISPLAY_CYCLE[i:] + DISPLAY_CYCLE[:i])


class SoundTest(_SwitchTestCase):
    def _video(self, display: str) -> SceneCfg:
        return SceneCfg(type="video", file=self._file(".mp4"), display=display)

    def test_the_dac_keeps_an_ultimate_ii_plus_in_the_character_modes(self):
        s = SceneCfg(type="webcam", display="petscii")
        for profile, offered in ((U2P, {"petscii", "mcm"}), (U64, C64_MODES), (TR, C64_MODES)):
            with self.subTest(machine=profile.name, dac=profile.supports_dac_in_bitmap_modes):
                self.assertEqual(set(self._displays(_machine(profile), s, audio=True)), offered)
        self.assertEqual(set(self._displays(_machine(U2P), s)), C64_MODES)

    def test_a_scene_that_plays_nothing_on_the_dac_is_not_held_by_it(self):
        s = SceneCfg(type="generative", source="plasma", display="petscii")
        self.assertEqual(set(self._displays(_machine(U2P), s, audio=True)), C64_MODES)

    def test_a_clip_keeps_the_sampler_format_it_opened_with(self):
        api = _machine(U2P, kawari=True)
        for start, rate, kawari_offered in (
            ("mhires", "auto", False),
            ("kawari160", "auto", True),
            ("mhires", 11025, True),
        ):
            with self.subTest(start=start, rate=rate):
                self.cfg.audio.sampler_sample_rate = rate
                offered = set(self._displays(api, self._video(start), audio=True, sampler=True))
                self.assertEqual(offered, C64_MODES | (KAWARI_MODES if kawari_offered else set()))

    def test_the_reu_pump_leaves_no_room_for_a_kawari_picture(self):
        self.cfg.audio.use_reu_pump = True
        self.cfg.audio.backend = "dac"
        offered = self._displays(_machine(U64, kawari=True), self._video("mhires"), audio=True)
        self.assertEqual(set(offered), C64_MODES)

    def test_a_scene_the_reu_pump_does_not_play_keeps_the_kawari_modes(self):
        self.cfg.audio.use_reu_pump = True
        s = SceneCfg(type="webcam", display="mhires")
        api = _machine(U64, kawari=True)
        for audio, is_ensemble, offered in (
            (True, False, set()),
            (False, False, KAWARI_MODES),
            (True, True, KAWARI_MODES),
        ):
            with self.subTest(audio=audio, is_ensemble=is_ensemble):
                shown = set(self._displays(api, s, audio=audio, is_ensemble=is_ensemble))
                self.assertEqual(shown & KAWARI_MODES, offered)


class OverlayTest(_SwitchTestCase):
    def _with_overlay(self, **overlay: Any) -> set[str]:
        s = SceneCfg(
            type="generative", source="plasma", display="petscii", overlays=[dict(overlay)]
        )
        return set(self._displays(_machine(TR, kawari=True), s))

    def test_an_overlay_drops_the_modes_it_cannot_draw_on(self):
        for overlay, offered in (
            ("spectrum_petscii", {"petscii"}),
            ("clock", {"petscii", "hires", "mhires"}),
        ):
            with self.subTest(overlay=overlay):
                self.assertEqual(self._with_overlay(type=overlay), offered)


class SidTuneTest(_SwitchTestCase):
    """SID audio: the display and the tune share the C64's memory."""

    def _playing(self, tune: bytes, display: str = "petscii") -> Scene:
        s = SceneCfg(
            type="generative",
            source="plasma",
            audio_source="sid",
            file=self._file(".sid", tune),
            display=display,
        )
        scene = self._scene(_machine(TR, kawari=True), s)
        scene.setup()
        return scene

    def _offered(self, tune: bytes) -> set[str]:
        scene = self._playing(tune)
        assert scene.display_switch is not None
        return set(scene.display_switch.displays(scene))

    def test_a_tune_clear_of_the_pictures_memory_offers_every_mode_but_the_kawaris(self):
        self.assertEqual(self._offered(make_psid(payload=(0x60,) * 0x40)), C64_MODES)

    def test_a_tune_loaded_over_a_picture_drops_the_modes_that_draw_there(self):
        for size, offered in (
            (0x1800, {"petscii", "mcm"}),
            (0x2400, {"petscii"}),
        ):
            with self.subTest(end=f"${0x1000 + size:04X}"):
                self.assertEqual(self._offered(make_psid(payload=(0x60,) * size)), offered)

    def test_a_tune_that_works_in_a_pictures_memory_drops_it_too(self):
        uses_3000 = (0x60, 0xEE, 0x00, 0x30, 0x60)  # init: RTS; play: INC $3000 / RTS
        self.assertEqual(self._offered(make_psid(payload=uses_3000)), {"petscii"})
        uses_2000 = (0x60, 0xEE, 0x00, 0x20, 0x60)
        self.assertEqual(self._offered(make_psid(payload=uses_2000)), {"petscii", "mcm"})
        only_reads_3000 = (0x60, 0xAD, 0x00, 0x30, 0x60)
        self.assertEqual(self._offered(make_psid(payload=only_reads_3000)), {"petscii"})

    def test_nothing_else_is_offered_before_the_player_has_a_place(self):
        s = SceneCfg(
            type="generative",
            source="plasma",
            audio_source="sid",
            file=self._file(".sid", make_psid()),
            display="petscii",
        )
        self.assertEqual(self._displays(_machine(TR), s), ("petscii",))

    def test_a_player_with_nowhere_else_to_go_keeps_the_bitmap_modes_out(self):
        """The tune fills $0820-$CFFF but for a hole inside the bitmap area."""
        source = SidFileAudioSource(
            cast(C64Backend, FakeAPI()),
            self._file(".sid", make_psid(payload=(0x60,) * 0x40)),
            display_mode=cast(Any, SimpleNamespace(name="petscii", bank0_ram=(SCREEN_REGION,))),
            system="NTSC",
        )
        self.addCleanup(source.teardown)
        taken = bytearray(b"\x01" * 0x10000)
        taken[0x2800:0x2900] = bytes(0x100)
        unused = bytearray(0x10000)
        placement = SimpleNamespace(avoid=taken, display=unused, play_bank=None, trusted=True)
        with patch("c64cast.sid.sid_host_emu.analyze_placement", return_value=placement):
            source.setup()
        api = cast(FakeAPI, source._api)
        assert api.sid_played_avoid is not None
        self.assertFalse(any(api.sid_played_avoid[0x2800:0x2900]))
        self.assertFalse(source.leaves_room_for((SCREEN_REGION,)))
        source._tune_ram = bytearray(0x10000)
        self.assertTrue(source.leaves_room_for((SCREEN_REGION,)))
        self.assertFalse(source.leaves_room_for((SCREEN_REGION, BITMAP_REGION)))
        self.assertFalse(source.leaves_room_for((SCREEN_REGION, MCM_CHARSET_REGION)))

    def test_a_player_with_nowhere_else_to_go_still_clears_the_mode_on_screen(self):
        """The holes the tune leaves are both in the bitmap area, the larger one
        in mcm's character set."""
        source = SidFileAudioSource(
            cast(C64Backend, FakeAPI()),
            self._file(".sid", make_psid(payload=(0x60,) * 0x40)),
            display_mode=cast(
                Any, SimpleNamespace(name="mcm", bank0_ram=(SCREEN_REGION, MCM_CHARSET_REGION))
            ),
            system="NTSC",
        )
        self.addCleanup(source.teardown)
        taken = bytearray(b"\x01" * 0x10000)
        taken[0x2800:0x2900] = bytes(0x100)
        taken[0x3200:0x3400] = bytes(0x200)
        placement = SimpleNamespace(
            avoid=taken, display=bytearray(0x10000), play_bank=None, trusted=True
        )
        with patch("c64cast.sid.sid_host_emu.analyze_placement", return_value=placement):
            source.setup()
        avoid = cast(FakeAPI, source._api).sid_played_avoid
        assert avoid is not None
        self.assertFalse(any(avoid[0x2800:0x2900]))
        self.assertTrue(all(avoid[0x3200:0x3400]))


class BuildTest(_SwitchTestCase):
    def test_hires_comes_back_with_the_edges_it_was_configured_with(self):
        for display, style in (("hires_edges", "edges"), ("hires", "normal"), ("mhires", "normal")):
            with self.subTest(display=display):
                scene = self._scene(_machine(U64), SceneCfg(type="webcam", display=display))
                assert scene.display_switch is not None
                mode = scene.display_switch.build("hires")
                self.assertEqual(mode.name, "hires")
                self.assertEqual(cast(Any, mode).style, style)

    def test_a_sid_scenes_modes_all_leave_the_irq_vector_alone(self):
        s = SceneCfg(
            type="generative",
            source="plasma",
            audio_source="sid",
            file=self._file(".sid", make_psid()),
            display="petscii",
        )
        scene = self._scene(_machine(U64), s)
        assert scene.display_switch is not None
        for display in ("dmcm", "hires", "mhires"):
            mode = cast(Any, scene.display_switch.build(display))
            self.assertEqual((mode.use_reu_staged, mode.double_buffer), (False, False))

    def test_the_frame_rate_follows_the_mode_unless_the_scene_sets_one(self):
        for target, expected in ((None, 30.0), (12.0, 12.0)):
            s = SceneCfg(type="generative", source="plasma", display="petscii", target_fps=target)
            scene = self._scene(_machine(U64), s)
            assert scene.display_switch is not None
            self.assertEqual(scene.target_fps, target)
            bitmap = scene.display_switch.build("mhires")
            self.assertEqual(scene.display_switch.target_fps(bitmap), expected)

    def test_a_track_on_the_sampler_does_not_lift_a_generators_frame_cap(self):
        s = SceneCfg(
            type="generative",
            source="plasma",
            audio_source="file",
            file=self._file(".wav"),
            display="petscii",
        )
        for sampler, expected in ((True, 30.0), (False, 20.0)):
            with (
                self.subTest(sampler=sampler),
                patch(
                    "c64cast.app.scene_factory.AudioFileSource",
                    return_value=MagicMock(audio_length_s=None),
                ),
            ):
                scene = self._scene(_machine(U64), s, audio=True, sampler=sampler)
                assert scene.display_switch is not None
                bitmap = scene.display_switch.build("mhires")
                self.assertEqual(scene.display_switch.target_fps(bitmap), expected)

    def test_a_slideshow_stays_uncapped_in_every_mode(self):
        s = SceneCfg(type="slideshow", file=self._file(".png"), display="petscii")
        scene = self._scene(_machine(U64), s)
        assert scene.display_switch is not None
        self.assertIsNone(scene.display_switch.target_fps(scene.display_switch.build("mhires")))

    def test_a_blank_picture_has_no_switch(self):
        for s in (
            SceneCfg(type="blank"),
            SceneCfg(type="video", file=self._file(".mp4"), display="blank"),
        ):
            with self.subTest(type=s.type):
                self.assertIsNone(self._scene(_machine(U64), s).display_switch)


if __name__ == "__main__":
    unittest.main()
