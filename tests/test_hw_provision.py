"""Tests for c64cast.hw.hw_provision — live U64 REU auto-provisioning + the
REST read-side helpers. No hardware: a minimal fake Ultimate64API records
put_config_item calls and serves canned REST config sections.

The sampler half (provision_sampler / sampler_is_available / wants_sampler)
is covered in tests/test_sampler.py alongside the rest of the Ultimate Audio
feature."""

from __future__ import annotations

import os
import tempfile
import textwrap
import unittest
from dataclasses import replace
from unittest import mock

import requests

from c64cast.app import config as cfgmod
from c64cast.hw import hw_provision
from c64cast.hw.backend import ULTIMATE_PROFILE, HardwareProfile


def _write(path: str, body: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(textwrap.dedent(body))


def _load(toml: str, suffix: str = ".toml") -> cfgmod.LoadResult:
    """Helper: write a single-system TOML to a tempfile, load via
    load_master, return the LoadResult."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "single" + suffix)
        _write(path, toml)
        return cfgmod.load_master(path)


class _FakeApi:
    """Minimal stand-in for an Ultimate64API the REU provisioner needs:
    base_url + session.get for read_reu_config, a profile, and a recording
    put_config_item (which raises `put_error` if set, to exercise the
    best-effort path)."""

    def __init__(
        self,
        *,
        reu_status: str | None = "Enabled",
        reu_size: str | None = "16 MB",
        supports_reu: bool = True,
        put_error: Exception | None = None,
    ) -> None:
        self.base_url = "http://fake"
        self.profile: HardwareProfile = replace(ULTIMATE_PROFILE, supports_reu=supports_reu)
        self.put_calls: list[tuple[str, str, str]] = []
        self._put_error = put_error
        self.session = mock.MagicMock()
        settings: dict[str, str] = {}
        if reu_status is not None:
            settings["RAM Expansion Unit"] = reu_status
        if reu_size is not None:
            settings["REU Size"] = reu_size
        resp = mock.MagicMock()
        resp.json.return_value = {"C64 and Cartridge Settings": settings, "errors": []}
        resp.raise_for_status = mock.MagicMock()
        self.session.get.return_value = resp

    def put_config_item(
        self, category: str, item: str, value: str, *, timeout: float = 3.0
    ) -> None:
        if self._put_error is not None:
            raise self._put_error
        self.put_calls.append((category, item, value))


def _cfg(toml: str) -> cfgmod.Config:
    return _load(toml).cfgs[0]


# A config that hard-requires the REU, the common provisioning trigger.
_PUMP_TOML = """
    [ultimate64]
    url = "http://fake"
    [audio]
    enabled = true
    use_reu_pump = true
    [[scenes]]
    type = "webcam"
    display = "petscii"
"""


class ProvisionReuTest(unittest.TestCase):
    """hw_provision.provision_reu() — auto-enable + size the REU (live,
    volatile) for runs that hard-require it, returning the originals for
    teardown restore."""

    def test_enables_and_sizes_a_disabled_reu(self):
        api = _FakeApi(reu_status="Disabled", reu_size="2 MB")
        restore = hw_provision.provision_reu(api, _cfg(_PUMP_TOML))
        self.assertEqual(
            api.put_calls,
            [
                ("C64 and Cartridge Settings", "RAM Expansion Unit", "Enabled"),
                ("C64 and Cartridge Settings", "REU Size", "16 MB"),
            ],
        )
        # Restore must capture the ORIGINAL values, not the ones we set.
        self.assertEqual(restore, {"RAM Expansion Unit": "Disabled", "REU Size": "2 MB"})

    def test_noop_when_already_enabled_and_large(self):
        api = _FakeApi(reu_status="Enabled", reu_size="16 MB")
        restore = hw_provision.provision_reu(api, _cfg(_PUMP_TOML))
        self.assertEqual(api.put_calls, [])
        self.assertIsNone(restore)

    def test_grows_size_only_when_enabled_but_too_small(self):
        api = _FakeApi(reu_status="Enabled", reu_size="2 MB")
        restore = hw_provision.provision_reu(api, _cfg(_PUMP_TOML))
        self.assertEqual(api.put_calls, [("C64 and Cartridge Settings", "REU Size", "16 MB")])
        self.assertEqual(restore, {"REU Size": "2 MB"})

    def test_provisioned_size_holds_every_video_staging_slot(self):
        from c64cast.video.modes_irq import REU_VIDEO_TOP

        provisioned = hw_provision.REU_SIZE_BYTES[hw_provision.REU_PROVISION_SIZE]
        self.assertLess(REU_VIDEO_TOP, provisioned)

    def test_skipped_when_auto_reu_off(self):
        api = _FakeApi(reu_status="Disabled", reu_size="2 MB")
        cfg = _cfg("""
            [ultimate64]
            url = "http://fake"
            auto_reu = false
            [audio]
            enabled = true
            use_reu_pump = true
            [[scenes]]
            type = "webcam"
            display = "petscii"
        """)
        self.assertIsNone(hw_provision.provision_reu(api, cfg))
        self.assertEqual(api.put_calls, [])

    def test_skipped_without_hard_opt_in(self):
        """use_reu_staged = "auto" is NOT a hard requirement (it falls back to
        the host-DMA double-buffer), so it never turns a disabled REU on.

        backend = "dac" isolates this from the sampler path (which IS a hard
        REU reason — covered by ProvisionSamplerTest in test_sampler.py)."""
        api = _FakeApi(reu_status="Disabled", reu_size="2 MB")
        cfg = _cfg("""
            [ultimate64]
            url = "http://fake"
            [audio]
            backend = "dac"
            [video]
            use_reu_staged = "auto"
            [[scenes]]
            type = "video"
            display = "mhires"
            file = "x.mp4"
        """)
        self.assertIsNone(hw_provision.provision_reu(api, cfg))
        self.assertEqual(api.put_calls, [])

    def test_skipped_on_no_reu_backend(self):
        api = _FakeApi(reu_status="Disabled", reu_size="2 MB", supports_reu=False)
        self.assertIsNone(hw_provision.provision_reu(api, _cfg(_PUMP_TOML)))
        self.assertEqual(api.put_calls, [])

    def test_skipped_on_reu_backend_without_rest_config(self):
        # A TeensyROM running REU emulation has an REU but no REST config API.
        api = _FakeApi(reu_status="Disabled", reu_size="2 MB")
        api.profile = replace(api.profile, supports_config=False)
        self.assertIsNone(hw_provision.provision_reu(api, _cfg(_PUMP_TOML)))
        self.assertEqual(api.put_calls, [])
        api.session.get.assert_not_called()

    def test_skipped_under_skip_probe(self):
        api = _FakeApi(reu_status="Disabled", reu_size="2 MB")
        cfg = _cfg("""
            [ultimate64]
            url = "http://fake"
            [audio]
            enabled = true
            use_reu_pump = true
            [debug]
            skip_probe = true
            [[scenes]]
            type = "webcam"
            display = "petscii"
        """)
        self.assertIsNone(hw_provision.provision_reu(api, cfg))
        self.assertEqual(api.put_calls, [])

    def test_best_effort_when_enable_put_fails(self):
        import requests

        api = _FakeApi(reu_status="Disabled", reu_size="2 MB", put_error=requests.Timeout("nope"))
        with self.assertLogs("c64cast.hw.hw_provision", level="WARNING"):
            restore = hw_provision.provision_reu(api, _cfg(_PUMP_TOML))
        # Enable PUT raised before anything stuck → nothing to restore.
        self.assertIsNone(restore)

    def test_best_effort_when_reu_state_unreadable(self):
        import requests

        api = _FakeApi()
        api.session.get.side_effect = requests.Timeout("read timeout")
        with self.assertLogs("c64cast.hw.hw_provision", level="WARNING"):
            restore = hw_provision.provision_reu(api, _cfg(_PUMP_TOML))
        self.assertIsNone(restore)
        self.assertEqual(api.put_calls, [])


def _muted_toml(scenes: str, *, ultimate64: str = "", more: str = "") -> str:
    return f"""
        [ultimate64]
        url = "http://fake"
        {ultimate64}
        [audio]
        enabled = false
        [playlist]
        interleave_videos = false
        {more}
        {scenes}
    """


_MUTED_VIDEO = """[[scenes]]
        type = "video"
        display = "mhires"
        file = "x.mp4"
"""
_GROWN = [("C64 and Cartridge Settings", "REU Size", "16 MB")]


class GrowReuForAutoStagingTest(unittest.TestCase):
    """`use_reu_staged = "auto"` with an REU that is on but smaller than the
    staging slots' addresses: the C64 would copy memory the host never wrote."""

    def _puts(
        self, toml: str, *, reu_status: str = "Enabled", reu_size: str
    ) -> list[tuple[str, str, str]]:
        fake = _FakeApi(reu_status=reu_status, reu_size=reu_size)
        self.restore = hw_provision.provision_reu(fake, _cfg(toml))
        return fake.put_calls

    def test_a_small_reu_is_grown_and_its_size_kept_for_the_restore(self):
        with self.assertLogs("c64cast.hw.hw_provision", level="INFO") as logs:
            self.assertEqual(self._puts(_muted_toml(_MUTED_VIDEO), reu_size="512 KB"), _GROWN)
        self.assertEqual(self.restore, {"REU Size": "512 KB"})
        self.assertIn("use_reu_staged", logs.output[0])

    def test_a_disabled_reu_stays_disabled(self):
        toml = _muted_toml(_MUTED_VIDEO)
        self.assertEqual(self._puts(toml, reu_status="Disabled", reu_size="512 KB"), [])

    def test_a_size_it_could_not_restore_is_left_alone(self):
        self.assertEqual(self._puts(_muted_toml(_MUTED_VIDEO), reu_size="3 MB"), [])

    def test_auto_reu_off_leaves_the_size_alone(self):
        toml = _muted_toml(_MUTED_VIDEO, ultimate64="auto_reu = false")
        self.assertEqual(self._puts(toml, reu_size="512 KB"), [])

    def test_only_a_run_that_would_stage_a_bitmap_grows_it(self):
        generative = """[[scenes]]
        type = "generative"
        source = "plasma"
        display = "{}"
        audio_source = "{}"
        file = "x.sid"
        """
        slideshow = """[[scenes]]
        type = "slideshow"
        display = "random"
        file = "x"
        """
        petscii = """[[scenes]]
        type = "webcam"
        display = "petscii"
        """
        cases = {
            "bitmap generative": (_muted_toml(generative.format("mhires", "none")), _GROWN),
            "random slideshow": (_muted_toml(slideshow), _GROWN),
            "char mode": (_muted_toml(petscii), []),
            "mcm": (_muted_toml(generative.format("mcm", "none")), []),
            "SID audio": (_muted_toml(generative.format("mhires", "sid")), []),
            "waveform": (_muted_toml('[[scenes]]\ntype = "waveform"\nfile = "x.sid"'), []),
            "bitmap clip": (
                _muted_toml(
                    petscii
                    + '[[performance.clips]]\nslot = 1\ntype = "generative"\n'
                    + 'source = "plasma"\ndisplay = "mhires"\n'
                ),
                _GROWN,
            ),
            "staging off": (
                _muted_toml(_MUTED_VIDEO, more="[video]\nuse_reu_staged = false"),
                [],
            ),
            "flicker blend": (
                _muted_toml(_MUTED_VIDEO, more='[color]\nflicker_tolerance = "subtle"'),
                _GROWN,
            ),
        }
        for name, (toml, puts) in cases.items():
            with self.subTest(name):
                self.assertEqual(self._puts(toml, reu_size="512 KB"), puts)

    def test_interleaved_videos_count_as_bitmap_scenes(self):
        toml = _muted_toml("""[[scenes]]
        type = "webcam"
        display = "petscii"
        """).replace("interleave_videos = false", "interleave_videos = true")
        self.assertEqual(self._puts(toml, reu_size="512 KB"), _GROWN)


class SettleReuTest(unittest.TestCase):
    """The profile says what the machine's REU is after provisioning."""

    def _profile(
        self,
        *,
        skip_probe: bool = False,
        reu_status: str | None = "Enabled",
        reu_size: str | None = "16 MB",
    ) -> HardwareProfile:
        fake = _FakeApi(reu_status=reu_status, reu_size=reu_size)
        cfg = cfgmod.Config()
        cfg.debug.skip_probe = skip_probe
        hw_provision.settle_reu(fake, cfg)
        return fake.profile

    def test_an_enabled_reu_reports_its_size(self):
        profile = self._profile(reu_size="512 KB")
        self.assertTrue(profile.supports_reu)
        self.assertEqual(profile.reu_size_bytes, 512 << 10)

    def test_a_disabled_reu_is_no_reu(self):
        with self.assertLogs("c64cast.hw.hw_provision", level="INFO") as logs:
            profile = self._profile(reu_status="Disabled")
        self.assertFalse(profile.supports_reu)
        self.assertIn("RAM Expansion Unit", logs.output[0])

    def test_staging_switched_off_is_not_told_to_turn_the_reu_on(self):
        fake = _FakeApi(reu_status="Disabled")
        cfg = cfgmod.Config()
        cfg.video.use_reu_staged = False
        with self.assertNoLogs("c64cast.hw.hw_provision", level="INFO"):
            hw_provision.settle_reu(fake, cfg)
        self.assertFalse(fake.profile.supports_reu)

    def test_an_unknown_state_or_size_is_no_reu(self):
        for status, size in ((None, "16 MB"), ("Enabled", None), ("Enabled", "3 MB")):
            with (
                self.subTest(status=status, size=size),
                self.assertLogs("c64cast.hw.hw_provision", level="WARNING"),
            ):
                self.assertFalse(self._profile(reu_status=status, reu_size=size).supports_reu)

    def test_skip_probe_leaves_the_profile_alone(self):
        self.assertEqual(self._profile(skip_probe=True, reu_size="512 KB"), ULTIMATE_PROFILE)

    def test_a_link_without_rest_config_is_left_alone(self):
        api = _FakeApi(reu_status="Disabled")
        api.profile = replace(api.profile, supports_config=False)
        hw_provision.settle_reu(api, cfgmod.Config())
        self.assertTrue(api.profile.supports_reu)
        api.session.get.assert_not_called()


class RestoreReuTest(unittest.TestCase):
    def test_restores_each_field(self):
        api = _FakeApi()
        hw_provision.restore_reu(api, {"RAM Expansion Unit": "Disabled", "REU Size": "2 MB"})
        self.assertEqual(
            api.put_calls,
            [
                ("C64 and Cartridge Settings", "RAM Expansion Unit", "Disabled"),
                ("C64 and Cartridge Settings", "REU Size", "2 MB"),
            ],
        )

    def test_noop_on_none(self):
        api = _FakeApi()
        hw_provision.restore_reu(api, None)
        self.assertEqual(api.put_calls, [])

    def test_best_effort_on_failure(self):
        import requests

        api = _FakeApi(put_error=requests.Timeout("nope"))
        with self.assertLogs("c64cast.hw.hw_provision", level="WARNING"):
            hw_provision.restore_reu(api, {"RAM Expansion Unit": "Disabled"})


class ReadReuConfigTest(unittest.TestCase):
    def test_reads_enabled_and_size(self):
        api = _FakeApi(reu_status="Enabled", reu_size="8 MB")
        self.assertEqual(hw_provision.read_reu_config(api), (True, "8 MB"))

    def test_disabled(self):
        api = _FakeApi(reu_status="Disabled", reu_size="2 MB")
        self.assertEqual(hw_provision.read_reu_config(api), (False, "2 MB"))

    def test_unreadable_returns_none_pair(self):
        import requests

        api = _FakeApi()
        api.session.get.side_effect = requests.Timeout("read timeout")
        self.assertEqual(hw_provision.read_reu_config(api), (None, None))


class _FakeVideoApi:
    """A fake Ultimate serving the "U64 Specific Settings" category and
    recording put_config_item calls, for the video-output provisioner."""

    def __init__(
        self,
        *,
        system_mode: str | None = "NTSC",
        scan_resolution: str | None = "SD (480p/576p)",
        palette_definition: str | None = "",
        supports_system_mode: bool = True,
        put_error: Exception | None = None,
    ) -> None:
        from c64cast.hw.backend import HardwareProfile

        self.base_url = "http://fake"
        self.profile = HardwareProfile(
            name="Fake",
            family="fake",
            supports_read=False,
            supports_system_mode=supports_system_mode,
        )
        self.put_calls: list[tuple[str, str, str]] = []
        self._put_error = put_error
        self.session = mock.MagicMock()
        settings: dict[str, str] = {}
        if system_mode is not None:
            settings["System Mode"] = system_mode
        if scan_resolution is not None:
            settings["HDMI Scan Resolution"] = scan_resolution
        if palette_definition is not None:
            settings["Palette Definition"] = palette_definition
        resp = mock.MagicMock()
        resp.json.return_value = {"U64 Specific Settings": settings, "errors": []}
        resp.raise_for_status = mock.MagicMock()
        self.session.get.return_value = resp

    def put_config_item(
        self, category: str, item: str, value: str, *, timeout: float = 3.0
    ) -> None:
        if self._put_error is not None:
            raise self._put_error
        self.put_calls.append((category, item, value))


class _FakeMemoryApi:
    """A fake backend that can read C64 memory but whose config surface, if
    its profile claims one, is unreachable — a TeensyROM+ by default:
    `kernal_flag` is what a read of $02A6 returns (None = the read failed)."""

    def __init__(
        self,
        *,
        kernal_flag: bytes | None,
        supports_read: bool = True,
        supports_system_mode: bool = False,
    ) -> None:
        from c64cast.hw.backend import HardwareProfile

        self.profile = HardwareProfile(
            name="Fake",
            family="fake",
            supports_read=supports_read,
            supports_system_mode=supports_system_mode,
        )
        self.reads: list[tuple[int, int]] = []
        self._kernal_flag = kernal_flag
        self.base_url = "http://fake"
        self.session = mock.MagicMock()
        self.session.get.side_effect = requests.ConnectionError("unreachable")

    def read_memory(self, address: int, length: int, timeout: float = 1.0) -> bytes | None:
        self.reads.append((address, length))
        return self._kernal_flag


def _video_cfg(system: str = "PAL", **overrides: str) -> cfgmod.Config:
    lines = [f'{k} = "{v}"' for k, v in overrides.items()]
    return _cfg(
        f'''
        [ultimate64]
        url = "http://fake"
        system = "{system}"
        {chr(10).join(lines)}
        [[scenes]]
        type = "webcam"
        display = "petscii"
    '''
    )


_CAT = "U64 Specific Settings"


class SystemModeTimingTest(unittest.TestCase):
    """The System Mode label -> machine timing map. The suffix selects the
    timing and the prefix only the analog chroma, so the table looks backwards
    — these pin it so nobody "corrects" it."""

    def test_every_firmware_label_is_mapped(self):
        # From the firmware's color_sel[] (u64_config.cc). A new label mapping
        # to nothing would silently make read_system_timing return None.
        self.assertEqual(
            set(hw_provision.SYSTEM_MODE_TIMING),
            {"PAL", "NTSC", "PAL-60", "NTSC-50", "PAL-60/L", "NTSC-50/L"},
        )

    def test_suffix_selects_timing_not_prefix(self):
        for label in ("PAL", "NTSC-50", "NTSC-50/L"):
            self.assertEqual(hw_provision.SYSTEM_MODE_TIMING[label], "PAL", label)
        for label in ("NTSC", "PAL-60", "PAL-60/L"):
            self.assertEqual(hw_provision.SYSTEM_MODE_TIMING[label], "NTSC", label)

    def test_mode_for_round_trips_through_timing(self):
        for (timing, _chroma), label in hw_provision.SYSTEM_MODE_FOR.items():
            self.assertEqual(hw_provision.SYSTEM_MODE_TIMING[label], timing)

    def test_read_system_timing_maps_the_live_label(self):
        self.assertEqual(
            hw_provision.read_system_timing(_FakeVideoApi(system_mode="NTSC-50")), "PAL"
        )

    def test_read_system_timing_none_on_unknown_label(self):
        with self.assertLogs("c64cast.hw.hw_provision", level="WARNING") as logs:
            self.assertIsNone(hw_provision.read_system_timing(_FakeVideoApi(system_mode="SECAM")))
        self.assertIn("unrecognized System Mode", logs.output[0])

    def test_read_video_output_reports_both_fields(self):
        api = _FakeVideoApi(system_mode="PAL", scan_resolution="HD (720p)")
        self.assertEqual(hw_provision.read_video_output(api), ("PAL", "HD (720p)"))

    def test_read_video_output_tolerates_a_board_without_the_upscaler(self):
        # Older U64 firmware doesn't register "HDMI Scan Resolution" at all.
        api = _FakeVideoApi(system_mode="PAL", scan_resolution=None)
        self.assertEqual(hw_provision.read_video_output(api), ("PAL", None))


class ProvisionVideoOutputTest(unittest.TestCase):
    """hw_provision.provision_video_output() — the opt-in System Mode retime
    plus the HDMI upscaler that keeps capture working across it."""

    def test_noop_when_both_settings_are_default(self):
        api = _FakeVideoApi(system_mode="NTSC")
        self.assertIsNone(hw_provision.provision_video_output(api, _video_cfg("PAL")))
        self.assertEqual(api.put_calls, [])

    def test_switches_timing_and_raises_sd_to_hd(self):
        api = _FakeVideoApi(system_mode="NTSC", scan_resolution="SD (480p/576p)")
        restore = hw_provision.provision_video_output(api, _video_cfg("PAL", sid_video_mode="auto"))
        self.assertEqual(
            api.put_calls,
            [
                (_CAT, "System Mode", "NTSC-50"),
                (_CAT, "HDMI Scan Resolution", "HD (720p)"),
            ],
        )
        self.assertEqual(
            restore,
            {"System Mode": "NTSC", "HDMI Scan Resolution": "SD (480p/576p)"},
        )

    def test_auto_leaves_scan_resolution_alone_when_it_is_not_sd(self):
        api = _FakeVideoApi(system_mode="NTSC", scan_resolution="FullHD (1080p)")
        restore = hw_provision.provision_video_output(api, _video_cfg("PAL", sid_video_mode="auto"))
        self.assertEqual(api.put_calls, [(_CAT, "System Mode", "NTSC-50")])
        self.assertEqual(restore, {"System Mode": "NTSC"})

    def test_auto_does_not_touch_a_machine_it_did_not_retime(self):
        # Already PAL-timed, so nothing to fix: SD stays SD even though this
        # machine would capture better at HD. Only our own change is undone.
        api = _FakeVideoApi(system_mode="PAL", scan_resolution="SD (480p/576p)")
        self.assertIsNone(
            hw_provision.provision_video_output(api, _video_cfg("PAL", sid_video_mode="auto"))
        )
        self.assertEqual(api.put_calls, [])

    def test_explicit_scan_resolution_applies_without_a_retime(self):
        api = _FakeVideoApi(system_mode="NTSC", scan_resolution="SD (480p/576p)")
        restore = hw_provision.provision_video_output(
            api, _video_cfg("NTSC", hdmi_scan_resolution="FullHD (1080p)")
        )
        self.assertEqual(api.put_calls, [(_CAT, "HDMI Scan Resolution", "FullHD (1080p)")])
        self.assertEqual(restore, {"HDMI Scan Resolution": "SD (480p/576p)"})

    def test_keep_never_touches_the_upscaler(self):
        api = _FakeVideoApi(system_mode="NTSC", scan_resolution="SD (480p/576p)")
        restore = hw_provision.provision_video_output(
            api, _video_cfg("PAL", sid_video_mode="auto", hdmi_scan_resolution="keep")
        )
        self.assertEqual(api.put_calls, [(_CAT, "System Mode", "NTSC-50")])
        self.assertEqual(restore, {"System Mode": "NTSC"})

    def test_keeps_the_analog_chroma_encoding_the_machine_is_set_for(self):
        # An NTSC-chroma machine retimed to PAL becomes NTSC-50, not PAL, and a
        # PAL-chroma one retimed to NTSC becomes PAL-60: over HDMI they're the
        # same picture either way, but a composite user chose that encoding.
        api = _FakeVideoApi(system_mode="NTSC", scan_resolution=None)
        hw_provision.provision_video_output(api, _video_cfg("PAL", sid_video_mode="auto"))
        self.assertEqual(api.put_calls, [(_CAT, "System Mode", "NTSC-50")])
        api = _FakeVideoApi(system_mode="PAL", scan_resolution=None)
        hw_provision.provision_video_output(api, _video_cfg("NTSC", sid_video_mode="auto"))
        self.assertEqual(api.put_calls, [(_CAT, "System Mode", "PAL-60")])

    def test_a_locked_hybrid_retimes_to_the_plain_standard_mode(self):
        # Every /L mode is a hybrid, so retiming one always lands on the OTHER
        # standard's plain mode, which has no locked form: a composite user who
        # chose /L for its subcarrier accuracy loses it until teardown.
        api = _FakeVideoApi(system_mode="NTSC-50/L", scan_resolution=None)
        hw_provision.provision_video_output(api, _video_cfg("NTSC", sid_video_mode="auto"))
        self.assertEqual(api.put_calls, [(_CAT, "System Mode", "NTSC")])
        api = _FakeVideoApi(system_mode="PAL-60/L", scan_resolution=None)
        hw_provision.provision_video_output(api, _video_cfg("PAL", sid_video_mode="auto"))
        self.assertEqual(api.put_calls, [(_CAT, "System Mode", "PAL")])

    def test_noop_when_timing_already_matches(self):
        api = _FakeVideoApi(system_mode="NTSC-50", scan_resolution=None)
        self.assertIsNone(
            hw_provision.provision_video_output(api, _video_cfg("PAL", sid_video_mode="auto"))
        )
        self.assertEqual(api.put_calls, [])

    def test_skipped_on_a_backend_without_the_category(self):
        api = _FakeVideoApi(supports_system_mode=False)
        self.assertIsNone(
            hw_provision.provision_video_output(api, _video_cfg("PAL", sid_video_mode="auto"))
        )
        self.assertEqual(api.put_calls, [])

    def test_skipped_under_skip_probe(self):
        cfg = _video_cfg("PAL", sid_video_mode="auto")
        cfg.debug.skip_probe = True
        api = _FakeVideoApi()
        self.assertIsNone(hw_provision.provision_video_output(api, cfg))
        self.assertEqual(api.put_calls, [])

    def test_unreadable_mode_leaves_the_machine_alone(self):
        api = _FakeVideoApi(system_mode=None, scan_resolution="SD (480p/576p)")
        with self.assertLogs("c64cast.hw.hw_provision", level="WARNING") as logs:
            self.assertIsNone(
                hw_provision.provision_video_output(api, _video_cfg("PAL", sid_video_mode="auto"))
            )
        self.assertIn("could not be read", logs.output[0])
        self.assertEqual(api.put_calls, [])

    def test_a_failed_put_degrades_instead_of_raising(self):
        import requests

        api = _FakeVideoApi(put_error=requests.RequestException("boom"))
        with self.assertLogs("c64cast.hw.hw_provision", level="WARNING") as logs:
            self.assertIsNone(
                hw_provision.provision_video_output(api, _video_cfg("PAL", sid_video_mode="auto"))
            )
        self.assertIn("could not set System Mode", logs.output[0])


class RestoreVideoOutputTest(unittest.TestCase):
    def test_puts_every_field_back(self):
        api = _FakeVideoApi()
        hw_provision.restore_video_output(
            api, {"System Mode": "NTSC", "HDMI Scan Resolution": "SD (480p/576p)"}
        )
        self.assertEqual(
            api.put_calls,
            [
                (_CAT, "System Mode", "NTSC"),
                (_CAT, "HDMI Scan Resolution", "SD (480p/576p)"),
            ],
        )

    def test_noop_on_none(self):
        api = _FakeVideoApi()
        hw_provision.restore_video_output(api, None)
        self.assertEqual(api.put_calls, [])

    def test_a_failed_restore_only_logs(self):
        import requests

        api = _FakeVideoApi(put_error=requests.RequestException("boom"))
        with self.assertLogs("c64cast.hw.hw_provision", level="WARNING") as logs:
            hw_provision.restore_video_output(api, {"System Mode": "NTSC"})
        self.assertIn("could not restore U64 System Mode", logs.output[0])


class ResolveSystemTest(unittest.TestCase):
    """hw_provision.resolve_system() — settles system = "auto" against the
    live machine and re-folds the profile fields derived from it."""

    def _api(self, **kw):
        return _FakeVideoApi(**kw)

    def test_auto_takes_the_machines_timing(self):
        api = self._api(system_mode="NTSC-50")
        cfg = _video_cfg("auto")
        hw_provision.resolve_system(cfg, api)
        self.assertEqual(cfg.ultimate64.system, "PAL")
        self.assertEqual(api.profile.system, "PAL")
        self.assertEqual(api.profile.default_fps, 50.0)

    def test_auto_falls_back_to_ntsc_when_unreadable(self):
        api = self._api(supports_system_mode=False)
        cfg = _video_cfg("auto")
        hw_provision.resolve_system(cfg, api)
        self.assertEqual(cfg.ultimate64.system, "NTSC")
        self.assertEqual(api.profile.system, "NTSC")

    def test_auto_falls_back_to_ntsc_under_skip_probe(self):
        api = self._api(system_mode="PAL")
        cfg = _video_cfg("auto")
        cfg.debug.skip_probe = True
        hw_provision.resolve_system(cfg, api)
        self.assertEqual(cfg.ultimate64.system, "NTSC")

    def test_an_explicit_value_wins_over_the_machine(self):
        api = self._api(system_mode="PAL")
        cfg = _video_cfg("NTSC")
        with self.assertLogs("c64cast.hw.hw_provision", level="WARNING") as logs:
            hw_provision.resolve_system(cfg, api)
        self.assertEqual(cfg.ultimate64.system, "NTSC")
        self.assertIn("PAL timing", "".join(logs.output))

    def test_an_agreeing_explicit_value_is_quiet(self):
        api = self._api(system_mode="NTSC-50")
        cfg = _video_cfg("PAL")
        hw_provision.resolve_system(cfg, api)
        self.assertEqual(cfg.ultimate64.system, "PAL")
        self.assertEqual(api.profile.system, "PAL")

    def test_auto_reads_pal_from_the_kernal_flag_without_system_mode(self):
        api = _FakeMemoryApi(kernal_flag=b"\x01")
        cfg = _video_cfg("auto")
        with self.assertLogs("c64cast.hw.hw_provision", level="INFO") as logs:
            hw_provision.resolve_system(cfg, api)
        self.assertEqual(cfg.ultimate64.system, "PAL")
        self.assertEqual(api.profile.system, "PAL")
        self.assertEqual(api.profile.default_fps, 50.0)
        self.assertEqual(api.reads, [(hw_provision.KERNAL_PAL_NTSC_FLAG, 1)])
        self.assertIn("auto -> PAL", "".join(logs.output))

    def test_auto_reads_ntsc_from_the_kernal_flag_without_system_mode(self):
        api = _FakeMemoryApi(kernal_flag=b"\x00")
        cfg = _video_cfg("auto")
        with self.assertLogs("c64cast.hw.hw_provision", level="INFO") as logs:
            hw_provision.resolve_system(cfg, api)
        self.assertEqual(cfg.ultimate64.system, "NTSC")
        self.assertIn("auto -> NTSC", "".join(logs.output))

    def test_auto_falls_back_to_ntsc_when_the_kernal_flag_is_unusable(self):
        for flag in (None, b"", b"\x02", b"\xff", b"\x01\x01"):
            with self.subTest(flag=flag):
                api = _FakeMemoryApi(kernal_flag=flag)
                cfg = _video_cfg("auto")
                with self.assertLogs("c64cast.hw.hw_provision", level="INFO") as logs:
                    hw_provision.resolve_system(cfg, api)
                self.assertEqual(cfg.ultimate64.system, "NTSC")
                self.assertEqual(api.profile.default_fps, 60.0)
                output = "".join(logs.output)
                self.assertIn("could not read", output)
                self.assertIn("assuming NTSC", output)
                self.assertNotIn("can't report", output)

    def test_auto_names_a_backend_with_nothing_to_ask(self):
        api = _FakeMemoryApi(kernal_flag=b"\x01", supports_read=False)
        cfg = _video_cfg("auto")
        with self.assertLogs("c64cast.hw.hw_provision", level="INFO") as logs:
            hw_provision.resolve_system(cfg, api)
        self.assertEqual(cfg.ultimate64.system, "NTSC")
        self.assertEqual(api.reads, [])
        self.assertIn("can't report", "".join(logs.output))

    def test_the_kernal_flag_is_not_read_under_skip_probe(self):
        api = _FakeMemoryApi(kernal_flag=b"\x01")
        cfg = _video_cfg("auto")
        cfg.debug.skip_probe = True
        with self.assertLogs("c64cast.hw.hw_provision", level="INFO") as logs:
            hw_provision.resolve_system(cfg, api)
        self.assertEqual(cfg.ultimate64.system, "NTSC")
        self.assertEqual(api.reads, [])
        self.assertIn("--skip-probe", "".join(logs.output))

    def test_an_explicit_value_disagreeing_with_the_kernal_flag_warns(self):
        api = _FakeMemoryApi(kernal_flag=b"\x01")
        cfg = _video_cfg("NTSC")
        with self.assertLogs("c64cast.hw.hw_provision", level="WARNING") as logs:
            hw_provision.resolve_system(cfg, api)
        self.assertEqual(cfg.ultimate64.system, "NTSC")
        self.assertIn("PAL timing", "".join(logs.output))

    def test_an_unreadable_system_mode_is_not_retried_through_the_kernal_flag(self):
        api = _FakeMemoryApi(kernal_flag=b"\x01", supports_system_mode=True)
        cfg = _video_cfg("auto")
        with self.assertLogs("c64cast.hw.hw_provision", level="INFO") as logs:
            hw_provision.resolve_system(cfg, api)
        self.assertEqual(cfg.ultimate64.system, "NTSC")
        self.assertEqual(api.reads, [])
        self.assertIn("could not read it from the machine's System Mode", "".join(logs.output))

    def test_a_lowercase_explicit_value_is_normalized_not_treated_as_a_mismatch(self):
        # Nothing at config load enforces SYSTEM_CHOICES' canonical spelling;
        # a bare (non-.upper()) comparison warned about a mismatch that does
        # not exist and folded the profile's fps for the wrong standard.
        api = self._api(system_mode="PAL")
        cfg = _video_cfg("pal")
        hw_provision.resolve_system(cfg, api)
        self.assertEqual(api.profile.system, "PAL")
        self.assertEqual(api.profile.default_fps, 50.0)


def _palette_cfg(host_palette: str = "auto") -> cfgmod.Config:
    return _cfg(
        f'''
        [ultimate64]
        url = "http://fake"
        system = "NTSC"
        [hardware]
        host_palette = "{host_palette}"
        [[scenes]]
        type = "webcam"
        display = "hires"
    '''
    )


class ResolvePaletteTest(unittest.TestCase):
    """hw_provision.resolve_palette() — settles host_palette = "auto" against
    the machine and points the color pipeline at what it emits."""

    def setUp(self):
        from c64cast.video import palette as pal

        # The active palette is process-wide, so every case has to put it back
        # or it leaks into whatever test runs next.
        before = pal.C64_PALETTE_BGR.copy(), pal.active_host_palette_name()
        self.addCleanup(lambda: pal.set_host_palette(before[0], name=before[1]))
        hw_provision.forget_resolved_palette()
        self.addCleanup(hw_provision.forget_resolved_palette)
        self.pal = pal

    def test_auto_takes_the_ultimates_own_table(self):
        hw_provision.resolve_palette(_palette_cfg(), _FakeVideoApi())
        self.assertEqual(self.pal.active_host_palette_name(), "u64")
        self.assertEqual(tuple(self.pal.C64_PALETTE_BGR[8]), (32.0, 78.0, 152.0))

    def test_auto_assumes_a_real_vic_off_an_ultimate(self):
        hw_provision.resolve_palette(_palette_cfg(), _FakeVideoApi(supports_system_mode=False))
        self.assertEqual(self.pal.active_host_palette_name(), "pepto")

    def test_auto_assumes_a_real_vic_under_skip_probe(self):
        cfg = _palette_cfg()
        cfg.debug.skip_probe = True
        hw_provision.resolve_palette(cfg, _FakeVideoApi())
        self.assertEqual(self.pal.active_host_palette_name(), "pepto")

    def test_an_explicit_value_wins_over_the_machine(self):
        hw_provision.resolve_palette(_palette_cfg("pepto"), _FakeVideoApi())
        self.assertEqual(self.pal.active_host_palette_name(), "pepto")

    def test_a_custom_vpl_on_the_machine_warns(self):
        api = _FakeVideoApi(palette_definition="mine.vpl")
        with self.assertLogs("c64cast.hw.hw_provision", level="WARNING") as logs:
            hw_provision.resolve_palette(_palette_cfg(), api)
        joined = "".join(logs.output)
        self.assertIn("mine.vpl", joined)
        # Falls back to the firmware table rather than refusing to run.
        self.assertEqual(self.pal.active_host_palette_name(), "u64")

    def test_an_ensemble_disagreement_warns_and_keeps_the_first(self):
        hw_provision.resolve_palette(_palette_cfg(), _FakeVideoApi())
        with self.assertLogs("c64cast.hw.hw_provision", level="WARNING") as logs:
            hw_provision.resolve_palette(_palette_cfg("pepto"), _FakeVideoApi())
        self.assertIn("differs from the one already in effect", "".join(logs.output))
        self.assertEqual(self.pal.active_host_palette_name(), "u64")

    def test_an_ensemble_agreement_is_quiet(self):
        api = _FakeVideoApi()
        hw_provision.resolve_palette(_palette_cfg(), api)
        with self.assertNoLogs("c64cast.hw.hw_provision", level="WARNING"):
            hw_provision.resolve_palette(_palette_cfg(), api)


class _LivePaletteApi(_FakeVideoApi):
    """A `_FakeVideoApi` that also carries the memory bus a UCI read needs."""

    def read_memory(self, address: int, length: int, timeout: float = 1.0) -> bytes | None:
        return b"\x00" * length

    def write_memory(self, address: str, data_hex: str) -> None:
        return None

    def flush(self) -> None:
        return None


def _stock_u64_bgr():
    from c64cast.video.palette import HOST_PALETTES

    return HOST_PALETTES["u64"]


_LIVE_RGB_A = tuple((i, i * 2, i * 3) for i in range(16))
_LIVE_RGB_B = tuple((i + 1, i * 2, i * 3) for i in range(16))


def _answering(rgb):
    """Patch the UCI client so `read_active_palette` gets `rgb` back."""
    return mock.patch("c64cast.hw.uci.read_palette_rgb", return_value=rgb)


class ResolveLivePaletteTest(unittest.TestCase):
    """host_palette = "auto" prefers the palette the machine is actually
    driving, read over UCI, and falls back to the built-in table without it."""

    def setUp(self):
        from c64cast.video import palette as pal

        before = pal.C64_PALETTE_BGR.copy(), pal.active_host_palette_name()
        self.addCleanup(lambda: pal.set_host_palette(before[0], name=before[1]))
        hw_provision.forget_resolved_palette()
        self.addCleanup(hw_provision.forget_resolved_palette)
        self.pal = pal

    def test_a_live_read_wins_over_the_built_in_table(self):
        with _answering(_LIVE_RGB_A):
            hw_provision.resolve_palette(_palette_cfg(), _LivePaletteApi())
        self.assertTrue(self.pal.active_host_palette_name().startswith("u64-live:"))

    def test_the_live_table_is_stored_as_bgr(self):
        with _answering(_LIVE_RGB_A):
            hw_provision.resolve_palette(_palette_cfg(), _LivePaletteApi())
        self.assertEqual(tuple(self.pal.C64_PALETTE_BGR[5]), (15.0, 10.0, 5.0))

    def test_an_explicit_value_still_wins_over_a_live_read(self):
        with _answering(_LIVE_RGB_A):
            hw_provision.resolve_palette(_palette_cfg("pepto"), _LivePaletteApi())
        self.assertEqual(self.pal.active_host_palette_name(), "pepto")

    def test_a_machine_that_cannot_answer_falls_back(self):
        with _answering(None):
            hw_provision.resolve_palette(_palette_cfg(), _LivePaletteApi())
        self.assertEqual(self.pal.active_host_palette_name(), "u64")

    def test_an_api_without_a_memory_bus_falls_back(self):
        hw_provision.resolve_palette(_palette_cfg(), _FakeVideoApi())
        self.assertEqual(self.pal.active_host_palette_name(), "u64")

    def test_a_custom_vpl_that_cannot_be_read_still_warns(self):
        api = _LivePaletteApi(palette_definition="mine.vpl")
        with _answering(None):
            with self.assertLogs("c64cast.hw.hw_provision", level="WARNING") as logs:
                hw_provision.resolve_palette(_palette_cfg(), api)
        self.assertIn("mine.vpl", "".join(logs.output))

    def test_a_custom_vpl_that_was_read_does_not_warn(self):
        api = _LivePaletteApi(palette_definition="mine.vpl")
        with _answering(_LIVE_RGB_A):
            with self.assertNoLogs("c64cast.hw.hw_provision", level="WARNING"):
                hw_provision.resolve_palette(_palette_cfg(), api)

    def test_two_live_palettes_get_different_names(self):
        """The warning below names the palette it is keeping and the one it is
        dropping, so two machines reporting different colors must not both come
        out as the same `u64-live:` name."""
        self.assertNotEqual(
            hw_provision.live_palette_name(_LIVE_RGB_A),
            hw_provision.live_palette_name(_LIVE_RGB_B),
        )

    def test_two_machines_with_different_live_palettes_warn(self):
        with _answering(_LIVE_RGB_A):
            hw_provision.resolve_palette(_palette_cfg(), _LivePaletteApi())
        with _answering(_LIVE_RGB_B):
            with self.assertLogs("c64cast.hw.hw_provision", level="WARNING") as logs:
                hw_provision.resolve_palette(_palette_cfg(), _LivePaletteApi())
        self.assertIn("differs from the one already in effect", "".join(logs.output))

    def test_two_machines_with_the_same_live_palette_are_quiet(self):
        with _answering(_LIVE_RGB_A):
            hw_provision.resolve_palette(_palette_cfg(), _LivePaletteApi())
            with self.assertNoLogs("c64cast.hw.hw_provision", level="WARNING"):
                hw_provision.resolve_palette(_palette_cfg(), _LivePaletteApi())

    def test_a_live_read_matching_the_built_in_table_does_not_warn(self):
        """The mismatch is about colors, not names: a stock machine reaches the
        same 16 whether it answered the read or not, and warning there would
        fire on every ensemble of stock Ultimates where one has the command."""
        stock_rgb = tuple((int(r), int(g), int(b)) for b, g, r in _stock_u64_bgr())
        with _answering(None):
            hw_provision.resolve_palette(_palette_cfg(), _LivePaletteApi())
        with _answering(stock_rgb):
            with self.assertNoLogs("c64cast.hw.hw_provision", level="WARNING"):
                hw_provision.resolve_palette(_palette_cfg(), _LivePaletteApi())


if __name__ == "__main__":
    unittest.main()
