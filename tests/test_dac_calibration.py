"""Tests for per-system DAC calibration: identity-key resolution (profile
override / live device identity / offline fallback), schema-v2 persistence +
per-socket entry selection, the socket-isolation config PUTs, the
system-aware "auto"/"calibrated" resolver, and the slot-ring measurement
primitive — ring construction, level extraction from a simulated capture, and
the ladder fold. No real hardware; the capture is synthesized."""

# FakeAPI duck-types C64Backend rather than subclassing it.
# pyright: reportArgumentType=false
from __future__ import annotations

import itertools
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import numpy as np
from _fakes import FakeAPI

from c64cast.app.config import Config
from c64cast.audio import dac_calibration as dc
from c64cast.audio import dac_calibration_store as dcs
from c64cast.audio import dac_capture_device as dcap
from c64cast.audio import dac_curve_resolve as dcr
from c64cast.audio import dac_slot_ring as dsr
from c64cast.audio.dac_curves import MAHONEY_ULTISID
from c64cast.control import camera
from c64cast.control.camera import CameraInfo
from c64cast.hw.backend import C64Backend
from c64cast.sid.asid_sidmap import CAT_ADDRESSING, CAT_SOCKETS
from c64cast.sid.emusid_mixer import CAT_EMUSID
from c64cast.sid.sid_panning import CAT_MIXER
from c64cast.sid.sid_volume import VOL_OFF, VOL_UNITY


def _u64_cfg(host: str = "192.168.2.64") -> Config:
    cfg = Config()
    cfg.hardware.backend = "ultimate"
    cfg.ultimate64.url = f"http://{host}"
    cfg.audio.enabled = True
    cfg.audio.dac_curve = "auto"
    cfg.audio.digi_boost = False
    return cfg


def _tr_serial_cfg(dev: str | None = "/dev/cu.usbmodem1234") -> Config:
    cfg = Config()
    cfg.hardware.backend = "teensyrom"
    cfg.teensyrom.transport = "serial"
    cfg.teensyrom.serial_port = dev
    cfg.audio.enabled = True
    cfg.audio.dac_curve = "auto"
    return cfg


def _result(fill: int) -> dcs.CalibrationResult:
    return dcs.CalibrationResult(sidtable=[fill & 0xFF] * 256, metrics={"ladder_bits": 6.5})


RING = 0x2000  # audio.RING_BUFFER_SIZE, without importing the audio stack
NMI_TRUE = 1022727 / 128  # what the CIA latch actually gives, vs the 8000 asked for


def _simulate(
    codes: list[int],
    *,
    secs: float = 4.5,
    fc: float = 12.0,
    noise: float = 1e-3,
    drop_frac: float = 0.0,
    phase: float = 0.31,
    seed: int = 7,
    sr: int = dsr.CAP_SR,
) -> tuple[np.ndarray, np.ndarray]:
    """A synthetic Cam Link capture of the slot ring `codes` would produce, and
    the true levels it encodes.

    Models everything the extraction has to survive: an NMI clock that is not a
    rational multiple of the capture rate, the AC-coupled capture path, noise, a
    capture that starts at an arbitrary ring phase, and (optionally)
    avfoundation dropping samples so the timebase is compressed. `sr` is the
    capture rate — not every capture device does 48 kHz."""
    rng = np.random.default_rng(seed)
    true = np.zeros(256)
    mode = rng.uniform(-1.0, 1.0, 16)
    mode[0] = 1.0
    for c in range(256):
        true[c] = (c & 0x0F) / 15.0 * mode[c >> 4] * 0.45  # vol 0 == silence

    ring = np.frombuffer(dsr.build_slot_ring(codes, RING), dtype=np.uint8)
    n = int(secs * sr)
    idx = np.floor(np.arange(n) * (NMI_TRUE / sr) + phase * RING).astype(np.int64)
    v = true[ring[idx % RING]]
    if drop_frac:
        v = v[rng.random(v.size) > drop_frac]
    a = np.exp(-2 * np.pi * fc / sr)  # one-pole high-pass = AC coupling
    y = np.empty_like(v)
    acc, prev = 0.0, v[0]
    for i in range(v.size):
        acc = a * (acc + v[i] - prev)
        prev = v[i]
        y[i] = acc
    return y + rng.normal(0, noise, y.size), true[codes] - true[dsr.REF_ZERO]


def _signed_levels(lmax: float = 0.5) -> list[tuple[int, float]]:
    """A consistent set of measured signed levels: codes with volume nibble 0
    output silence (master volume 0), the rest spread negative→positive."""
    levels = {c: 0.0 if (c & 0x0F) == 0 else (c - 128) / 256.0 for c in range(256)}
    levels[dsr.ANCHOR_CODE] = lmax
    return [(c, levels[c]) for c in range(256)]


class DataDirIsolated(unittest.TestCase):
    """Base for every test that reads or persists a calibration.

    Inherited rather than copied into each class because the one class that
    lacked it wrote a real 15 KB calibration into the developer's own
    ``~/.local/share/c64cast`` on every run — silently, since a passing test
    says nothing about where it wrote. Anything reaching `save_calibration`
    belongs here — and so does anything reaching
    ``resolve_calibration_key`` with a profile set, which probes
    ``paths.calibration_dir()`` for an existing file: against the real data
    dir that test does not merely read outside its temp dir, it answers
    differently depending on which profiles the developer happens to have
    calibrated."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        # paths.calibration_dir() resolves $C64CAST_DATA_DIR; no module global to patch.
        self._env = patch.dict(os.environ, {"C64CAST_DATA_DIR": self._tmp.name})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def save(self, cfg, entries, *, be=None, meta=None):
        """Persist a calibration for `cfg` — the resolve_calibration_key +
        CalibrationDocument + save_calibration dance every persisting test
        used to repeat inline."""
        doc = dcs.CalibrationDocument(dcs.resolve_calibration_key(cfg, be), entries, meta or {})
        return dcs.save_calibration(cfg, doc)


class ResolveKeyTest(DataDirIsolated):
    def test_ultimate_offline_key_uses_host(self):
        self.assertEqual(
            dcs.resolve_calibration_key(_u64_cfg("192.168.2.64")), "ultimate-192.168.2.64"
        )

    def test_ultimate_live_key_uses_unique_id(self):
        cfg = _u64_cfg()
        api = FakeAPI.ultimate()
        api.device_info = {"product": "C64 Ultimate", "unique_id": "5D327C"}
        self.assertEqual(dcs.resolve_calibration_key(cfg, api), "ultimate-5D327C")

    def test_ultimate_live_lookup_failure_falls_back_to_host(self):
        cfg = _u64_cfg("192.168.2.64")
        api = FakeAPI.ultimate()  # device_info left None -> get_device_info() raises
        self.assertEqual(dcs.resolve_calibration_key(cfg, api), "ultimate-192.168.2.64")

    def test_tr_serial_key_offline_sanitizes_device(self):
        key = dcs.resolve_calibration_key(_tr_serial_cfg("/dev/cu.usbmodem1234"))
        self.assertEqual(key, "tr-serial-_dev_cu.usbmodem1234")

    def test_tr_serial_key_uses_live_usb_serial_number(self):
        cfg = _tr_serial_cfg("/dev/cu.usbmodem1234")
        api = FakeAPI()
        with patch("c64cast.hw.teensyrom_dma.usb_serial_number", return_value="TR12345"):
            key = dcs.resolve_calibration_key(cfg, api)
        self.assertEqual(key, "tr-TR12345")

    def test_tr_serial_key_falls_back_when_no_usb_serial(self):
        cfg = _tr_serial_cfg("/dev/cu.usbmodem1234")
        api = FakeAPI()
        with patch("c64cast.hw.teensyrom_dma.usb_serial_number", return_value=None):
            key = dcs.resolve_calibration_key(cfg, api)
        self.assertEqual(key, "tr-serial-_dev_cu.usbmodem1234")

    def test_tr_tcp_key(self):
        cfg = Config()
        cfg.hardware.backend = "teensyrom"
        cfg.teensyrom.transport = "tcp"
        cfg.teensyrom.host = "teensy.lan"
        cfg.teensyrom.tcp_port = 2112
        self.assertEqual(dcs.resolve_calibration_key(cfg), "tr-tcp-teensy.lan-2112")

    def test_distinct_hosts_distinct_keys(self):
        self.assertNotEqual(
            dcs.resolve_calibration_key(_u64_cfg("a.lan")),
            dcs.resolve_calibration_key(_u64_cfg("b.lan")),
        )

    def test_profile_override_wins_over_everything(self):
        cfg = _u64_cfg("192.168.2.64")
        cfg.audio.dac_calibration_profile = "My Breadbin!"
        api = FakeAPI.ultimate()
        api.device_info = {"unique_id": "5D327C"}
        self.assertEqual(dcs.resolve_calibration_key(cfg, api), "profile-My_Breadbin_")

    def test_profile_override_applies_to_teensyrom_too(self):
        cfg = _tr_serial_cfg()
        cfg.audio.dac_calibration_profile = "breadbin"
        self.assertEqual(dcs.resolve_calibration_key(cfg), "profile-breadbin")

    def test_a_bare_name_matching_an_existing_file_is_not_re_prefixed(self):
        """The auto-keyed files --calibrate-dac writes are named for the device
        ("ultimate-<unique-id>"), not "profile-…". Naming one of those — the
        obvious thing to type, since it is what is on disk — resolved to
        "profile-ultimate-<unique-id>" and matched nothing."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"C64CAST_DATA_DIR": tmp}):
                d = Path(tmp) / "calibration" / "dac"
                d.mkdir(parents=True)
                (d / "ultimate-DEV123.json").write_text("{}")
                cfg = _tr_serial_cfg()
                cfg.audio.dac_calibration_profile = "ultimate-DEV123"
                self.assertEqual(dcs.resolve_calibration_key(cfg), "ultimate-DEV123")
                self.assertEqual(dcs.calibration_path(cfg), d / "ultimate-DEV123.json")

    def test_a_bare_name_still_prefixes_when_no_such_file_exists(self):
        """A run calibrating *under* a new profile name must keep writing
        profile-<name>.json, or every fresh profile would file itself under the
        unprefixed spelling."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"C64CAST_DATA_DIR": tmp}):
                cfg = _tr_serial_cfg()
                cfg.audio.dac_calibration_profile = "breadbin"
                self.assertEqual(dcs.resolve_calibration_key(cfg), "profile-breadbin")

    def test_a_prefixed_file_wins_over_an_unprefixed_one(self):
        """Both spellings on disk is ambiguous; the profile spelling is the one
        the flag has always meant, so it keeps precedence."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"C64CAST_DATA_DIR": tmp}):
                d = Path(tmp) / "calibration" / "dac"
                d.mkdir(parents=True)
                (d / "profile-x.json").write_text("{}")
                (d / "x.json").write_text("{}")
                cfg = _tr_serial_cfg()
                cfg.audio.dac_calibration_profile = "x"
                self.assertEqual(dcs.resolve_calibration_key(cfg), "profile-x")

    def test_profile_naming_a_file_is_used_as_a_path(self):
        # A path points one run at a calibration filed under another backend's device
        # identity; sanitized to a key, every separator folds to '_' and matches no file.
        cfg = _tr_serial_cfg()
        cfg.audio.dac_calibration_profile = "/data/c64cast/calibration/dac/ultimate-5D327C.json"
        self.assertEqual(
            dcs.calibration_path(cfg),
            Path("/data/c64cast/calibration/dac/ultimate-5D327C.json"),
        )
        self.assertEqual(dcs.resolve_calibration_key(cfg), "ultimate-5D327C")

    def test_profile_path_expands_user(self):
        cfg = _tr_serial_cfg()
        cfg.audio.dac_calibration_profile = "~/cal/breadbin.json"
        self.assertEqual(dcs.calibration_path(cfg), Path.home() / "cal/breadbin.json")

    def test_bare_name_is_never_treated_as_a_path(self):
        # A name with no separator and no .json suffix stays a key, dots and all.
        cfg = _tr_serial_cfg()
        cfg.audio.dac_calibration_profile = "my.rig"
        self.assertIsNone(dcs.profile_path_override(cfg))
        self.assertEqual(dcs.resolve_calibration_key(cfg), "profile-my.rig")


class PersistenceTest(DataDirIsolated):
    def test_save_load_default_entry_round_trip(self):
        cfg = _u64_cfg()
        path = self.save(cfg, {"default": _result(0)})
        self.assertTrue(path.exists())
        got = dcs.load_calibrated_table(cfg)
        self.assertEqual(got, bytes(256))

    def test_raw_levels_persisted_when_present(self):
        cfg = _u64_cfg()
        raw = [(c, (c - 128) / 300.0) for c in range(256)]
        res = dcs.CalibrationResult(list(range(256)), {}, "6581", raw)
        path = self.save(cfg, {"default": res})
        entry = json.loads(path.read_text())["sids"]["default"]
        self.assertEqual(len(entry["raw_signed_levels"]), 256)
        self.assertEqual(entry["raw_signed_levels"][1], [1, round(-127 / 300.0, 8)])

    def test_raw_levels_omitted_when_absent_and_file_still_loads(self):
        # raw_signed_levels is additive under the same schema; readers need only `sidtable`.
        cfg = _u64_cfg()
        path = self.save(cfg, {"default": _result(0)})
        entry = json.loads(path.read_text())["sids"]["default"]
        self.assertNotIn("raw_signed_levels", entry)
        self.assertEqual(dcs.load_calibrated_table(cfg), bytes(256))

    def test_default_entry_says_the_sid_was_never_identified(self):
        # Only the Ultimate exposes the socket map; every other link files under
        # "default" with detected=None — one chip, or a blend of two.
        cfg = _tr_serial_cfg()
        be = FakeAPI()  # profile.supports_config False, like the real TR
        dcs.save_calibration(
            cfg,
            dcs.CalibrationDocument(
                dcs.resolve_calibration_key(cfg, be), {"default": _result(0)}, {}
            ),
        )
        with self.assertLogs("c64cast.audio.dac_calibration_store", level="INFO") as logs:
            self.assertEqual(dcs.load_calibrated_table(cfg, be=be), bytes(256))
        self.assertIn("assumes one SID", "\n".join(logs.output))

    def test_load_ignores_raw_levels(self):
        # A file written by a newer run stays loadable by the table reader.
        cfg = _u64_cfg()
        raw = [(c, 0.0) for c in range(256)]
        self.save(cfg, {"default": dcs.CalibrationResult(list(range(256)), {}, None, raw)})
        self.assertEqual(dcs.load_calibrated_table(cfg), bytes(range(256)))

    def test_save_honors_a_path_profile_and_loads_back(self):
        # --calibrate-dac and playback must agree on where the file lives.
        cfg = _u64_cfg()
        dest = Path(self._tmp.name) / "elsewhere" / "breadbin.json"
        cfg.audio.dac_calibration_profile = str(dest)
        path = dcs.save_calibration(
            cfg,
            dcs.CalibrationDocument(dcs.resolve_calibration_key(cfg), {"default": _result(0)}, {}),
        )
        self.assertEqual(path, dest)
        self.assertEqual(dcs.load_calibrated_table(cfg), bytes(256))

    def test_load_missing_returns_none(self):
        self.assertIsNone(dcs.load_calibrated_table(_u64_cfg("nope.lan")))

    def test_load_wrong_length_returns_none(self):
        cfg = _u64_cfg()
        bad = dcs.CalibrationResult(sidtable=list(range(10)), metrics={})
        self.save(cfg, {"default": bad})
        self.assertIsNone(dcs.load_calibrated_table(cfg))

    def test_load_corrupt_file_returns_none(self):
        cfg = _u64_cfg()
        dcs.calibration_path(cfg).parent.mkdir(parents=True, exist_ok=True)
        dcs.calibration_path(cfg).write_text("{ not json")
        self.assertIsNone(dcs.load_calibrated_table(cfg))

    def test_load_rejects_a_sidtable_value_that_is_not_a_register_byte(self):
        # A hand-edited table: masking 300 to $2C would play a curve nobody
        # measured, and json reads a bare Infinity that int() cannot convert.
        cfg = _u64_cfg()
        path = self.save(cfg, {"default": _result(0)})
        good = json.loads(path.read_text())
        for bad in ("300", "-1", "12.5", "true", "Infinity", "NaN", '"7"'):
            with self.subTest(value=bad):
                doc = json.loads(json.dumps(good))
                doc["sids"]["default"]["sidtable"][3] = "__BAD__"
                path.write_text(json.dumps(doc).replace('"__BAD__"', bad))
                self.assertIsNone(dcs.load_calibrated_table(cfg))

    def test_load_old_schema_returns_none(self):
        # Clean cutover: an old schema=1 single-sidtable file is never read
        # under the new (also-renamed) key scheme; guard the shape too.
        cfg = _u64_cfg()
        dcs.calibration_path(cfg).parent.mkdir(parents=True, exist_ok=True)
        dcs.calibration_path(cfg).write_text(
            '{"schema": 1, "key": "u64-192.168.2.64", "sidtable": ' + str(list(range(256))) + "}"
        )
        self.assertIsNone(dcs.load_calibrated_table(cfg))

    def test_multi_socket_selection_uses_live_active_socket(self):
        cfg = _u64_cfg()
        self.save(cfg, {"1": _result(1), "2": _result(2)}, meta={"unique_id": "5D327C"})
        api = FakeAPI.ultimate()
        api.config_store[CAT_ADDRESSING] = {
            "SID Socket 1 Address": "$D420",
            "SID Socket 2 Address": "$D400",
        }
        api.config_store[CAT_SOCKETS] = {
            "SID Socket 1": "Enabled",
            "SID Socket 2": "Enabled",
            "SID Detected Socket 1": "6581",
            "SID Detected Socket 2": "6581",
        }
        got = dcs.load_calibrated_table(cfg, be=api)
        self.assertEqual(got, bytes([2] * 256))

    def test_multi_socket_selection_none_when_ultisid_owns_d400(self):
        cfg = _u64_cfg()
        self.save(cfg, {"1": _result(1), "2": _result(2)})
        api = FakeAPI.ultimate()
        api.config_store[CAT_ADDRESSING] = {
            "SID Socket 1 Address": "$D420",
            "SID Socket 2 Address": "$D440",
        }
        api.config_store[CAT_SOCKETS] = {
            "SID Socket 1": "Enabled",
            "SID Socket 2": "Enabled",
            "SID Detected Socket 1": "6581",
            "SID Detected Socket 2": "6581",
        }
        self.assertIsNone(dcs.load_calibrated_table(cfg, be=api))

    def test_isolate_socket_1(self):
        api = FakeAPI.ultimate()
        dc._isolate_socket(api, 1)
        self.assertEqual(
            api.config_puts,
            [
                (CAT_ADDRESSING, "SID Socket 1 Address", "$D400"),
                (CAT_SOCKETS, "SID Socket 1", "Enabled"),
                (CAT_SOCKETS, "SID Socket 2", "Disabled"),
                (CAT_ADDRESSING, "UltiSID 1 Address", "Unmapped"),
                (CAT_ADDRESSING, "UltiSID 2 Address", "Unmapped"),
                (CAT_ADDRESSING, "Auto Address Mirroring", "Disabled"),
            ],
        )

    def test_isolate_socket_2(self):
        api = FakeAPI.ultimate()
        dc._isolate_socket(api, 2)
        self.assertEqual(
            api.config_puts,
            [
                (CAT_ADDRESSING, "SID Socket 2 Address", "$D400"),
                (CAT_SOCKETS, "SID Socket 2", "Enabled"),
                (CAT_SOCKETS, "SID Socket 1", "Disabled"),
                (CAT_ADDRESSING, "UltiSID 1 Address", "Unmapped"),
                (CAT_ADDRESSING, "UltiSID 2 Address", "Unmapped"),
                (CAT_ADDRESSING, "Auto Address Mirroring", "Disabled"),
            ],
        )


class IsolateMixerTest(unittest.TestCase):
    """_isolate_mixer only touches items the firmware's mixer reports —
    VOL_ITEM spans both config surfaces (U2+ EmuSid vs U64 UltiSid), and the
    other family's items must be skipped, not discovered via a 404'd PUT."""

    U64_MIXER = {
        "Vol Socket 1": " 0 dB",
        "Vol Socket 2": " 0 dB",
        "Vol UltiSid 1": "OFF",
        "Vol UltiSid 2": "OFF",
        "Pan Socket 1": "Center",
    }

    def _present(self, api: FakeAPI) -> set[str]:
        return {item for _, item in dc._snapshot_mixer(api)}

    def test_puts_only_the_items_this_firmware_carries(self):
        api = FakeAPI.ultimate()
        api.config_store[CAT_MIXER] = dict(self.U64_MIXER)
        dc._isolate_mixer(api, "socket1", self._present(api))
        put_items = {item for _, item, _ in api.config_puts}
        self.assertEqual(
            put_items, {"Vol Socket 1", "Vol Socket 2", "Vol UltiSid 1", "Vol UltiSid 2"}
        )

    def test_target_source_at_unity_everything_else_off(self):
        api = FakeAPI.ultimate()
        api.config_store[CAT_MIXER] = dict(self.U64_MIXER)
        dc._isolate_mixer(api, "socket2", self._present(api))
        values = {item: value for _, item, value in api.config_puts}
        self.assertEqual(values["Vol Socket 2"], VOL_UNITY)
        self.assertEqual(values["Vol Socket 1"], VOL_OFF)
        self.assertEqual(values["Vol UltiSid 1"], VOL_OFF)
        self.assertEqual(values["Vol UltiSid 2"], VOL_OFF)

    def test_unreadable_mixer_surface_means_no_puts(self):
        api = FakeAPI.ultimate()
        dc._isolate_mixer(api, "socket1", self._present(api))
        self.assertEqual(api.config_puts, [])


class RaiseMasterTest(unittest.TestCase):
    """Firmware 3.15's Vol Master scales every source: at OFF any capture is
    the noise floor, on the socket-loop path and the single-SID path alike."""

    def test_u64_master_off_is_forced_to_unity_and_returned_for_restore(self):
        api = FakeAPI.ultimate()
        api.config_store[CAT_MIXER] = {"Vol Socket 1": " 0 dB", "Vol Master": "OFF"}
        restore = dc._raise_master(api)
        self.assertEqual(api.config_puts, [(CAT_MIXER, "Vol Master", VOL_UNITY)])
        self.assertEqual(restore, {(CAT_MIXER, "Vol Master"): "OFF"})

    def test_u2plus_master_lives_in_audio_output_settings(self):
        api = FakeAPI.u2plus()
        api.config_store[CAT_EMUSID] = {"Vol EmuSid1": " 0 dB", "Vol Master": "OFF"}
        restore = dc._raise_master(api)
        self.assertEqual(api.config_puts, [(CAT_EMUSID, "Vol Master", VOL_UNITY)])
        self.assertEqual(restore, {(CAT_EMUSID, "Vol Master"): "OFF"})

    def test_unprobed_u2plus_master_is_still_found(self):
        # --calibrate-dac never runs refine_capabilities, so a U2+ there still
        # carries the Ultimate family's optimistic profile.
        api = FakeAPI.ultimate()
        api.config_store[CAT_EMUSID] = {"Vol EmuSid1": " 0 dB", "Vol Master": "OFF"}
        restore = dc._raise_master(api)
        self.assertEqual(api.config_puts, [(CAT_EMUSID, "Vol Master", VOL_UNITY)])
        self.assertEqual(restore, {(CAT_EMUSID, "Vol Master"): "OFF"})

    def test_no_config_api_is_never_read(self):
        api = FakeAPI.ultimate(supports_config=False)
        api.config_store[CAT_MIXER] = {"Vol Master": "OFF"}
        self.assertEqual(dc._raise_master(api), {})
        self.assertEqual(api.config_puts, [])

    def test_master_absent_or_already_unity_is_never_put(self):
        # Before 3.15 and on C64 Ultimate 1.1.0 there is no such item.
        for mixer in ({"Vol Socket 1": " 0 dB"}, {"Vol Master": VOL_UNITY}):
            api = FakeAPI.ultimate()
            api.config_store[CAT_MIXER] = dict(mixer)
            self.assertEqual(dc._raise_master(api), {})
            self.assertEqual(api.config_puts, [])

    def test_single_sid_run_measures_at_unity_and_restores_off(self):
        # A machine with no socket to isolate never reaches _isolate_mixer, so
        # the master has to be raised at run level.
        api = FakeAPI.u2plus()
        api.config_store[CAT_EMUSID] = {"Vol EmuSid1": " 0 dB", "Vol Master": "OFF"}
        fmt = dcap.CaptureFormat(channels=2, samplerate=48000)
        seen: list[str] = []

        def fake_measure(ctx, label):
            seen.append(api.config_store[CAT_EMUSID]["Vol Master"])
            return [0] * 256, {"ladder_bits": 6.5}, []

        with (
            patch.object(dc, "_require_sounddevice"),
            patch.object(dc, "_bring_up_dac_env"),
            patch.object(dc, "_open_capture", return_value=(0, fmt)),
            patch.object(dc, "_measure_one", side_effect=fake_measure),
            patch.object(dc, "_silence_and_reset"),
            patch.object(dc, "save_calibration", return_value=Path("cal.json")),
            patch.object(dc, "_report_run"),
            patch.object(dc, "resolve_calibration_key", return_value="test-key"),
            patch.object(dc, "_device_provenance", return_value={}),
        ):
            dc.run_calibration(api, _u64_cfg())

        self.assertEqual(seen, [VOL_UNITY])
        self.assertEqual(api.config_store[CAT_EMUSID]["Vol Master"], "OFF")


class ResolveCurveTest(DataDirIsolated):
    def test_auto_ultimate_no_cal_uses_baked_mahoney(self):
        resolved = dcr.resolve_dac_curve_for_backend(_u64_cfg())
        label, table = resolved.label, resolved.table
        self.assertEqual(label, "mahoney_ultisid")
        self.assertEqual(table, MAHONEY_ULTISID)

    def test_auto_teensyrom_no_cal_uses_linear(self):
        resolved = dcr.resolve_dac_curve_for_backend(_tr_serial_cfg())
        label, table = resolved.label, resolved.table
        self.assertEqual(label, "linear")
        self.assertIsNone(table)

    def test_auto_prefers_calibration_when_present(self):
        cfg = _u64_cfg()
        self.save(cfg, {"default": _result(0)})
        resolved = dcr.resolve_dac_curve_for_backend(cfg)
        label, table = resolved.label, resolved.table
        self.assertTrue(label.startswith("calibrated:"))
        self.assertEqual(table, bytes(256))

    def test_auto_names_a_profile_that_holds_no_calibration(self):
        # The user pointed at a calibration on purpose; falling back silently
        # would leave them hearing the baked table and believing it theirs.
        cfg = _u64_cfg()
        cfg.audio.dac_calibration_profile = "breadbin"
        with self.assertLogs("c64cast.audio.dac_curve_resolve", "WARNING") as cm:
            label = dcr.resolve_dac_curve_for_backend(cfg).label
        self.assertEqual(label, "mahoney_ultisid")
        self.assertTrue(
            any("'breadbin'" in m and "no usable calibration" in m for m in cm.output), cm.output
        )

    def test_auto_yields_to_digi_boost(self):
        cfg = _u64_cfg()
        cfg.audio.digi_boost = True
        resolved = dcr.resolve_dac_curve_for_backend(cfg)
        label, table = resolved.label, resolved.table
        self.assertEqual(label, "linear")
        self.assertIsNone(table)

    def test_calibrated_missing_raises(self):
        cfg = _u64_cfg()
        cfg.audio.dac_curve = "calibrated"
        with self.assertRaises(ValueError):
            dcr.resolve_dac_curve_for_backend(cfg)

    def test_calibrated_present_returns_table(self):
        cfg = _u64_cfg()
        cfg.audio.dac_curve = "calibrated"
        self.save(cfg, {"default": _result(0)})
        resolved = dcr.resolve_dac_curve_for_backend(cfg)
        label, table = resolved.label, resolved.table
        self.assertTrue(label.startswith("calibrated:"))
        self.assertEqual(table, bytes(256))

    def test_explicit_linear_and_mahoney_pass_through(self):
        cfg = _u64_cfg()
        cfg.audio.dac_curve = "linear"
        self.assertEqual(dcr.resolve_dac_curve_for_backend(cfg), dcr.DacCurve("linear", None))
        cfg.audio.dac_curve = "mahoney_ultisid"
        resolved = dcr.resolve_dac_curve_for_backend(cfg)
        label, table = resolved.label, resolved.table
        self.assertEqual(label, "mahoney_ultisid")
        self.assertEqual(table, MAHONEY_ULTISID)


class MissingCalibrationLogTest(DataDirIsolated):
    """A live "auto" resolution that finds no calibration logs an actionable
    line (this replaced the old --doctor repo-location migration nudge). It
    stays silent for an offline resolution (be=None) — --doctor reports that
    case separately and can't even confirm the identity key."""

    def test_ultimate_live_no_cal_logs_info(self):
        # An UltiSID core answers $D400: the socket map must say so. An
        # unreadable one is unknown, not UltiSID (AutoCurveD400OwnershipTest).
        cfg = _u64_cfg()
        with self.assertLogs("c64cast.audio.dac_curve_resolve", level="INFO") as cm:
            resolved = dcr.resolve_dac_curve_for_backend(cfg, be=_ultisid_at_d400())
            label, table = resolved.label, resolved.table
        self.assertEqual(label, "mahoney_ultisid")
        self.assertEqual(table, MAHONEY_ULTISID)
        joined = "\n".join(cm.output)
        self.assertIn("no per-unit DAC calibration", joined)
        self.assertIn("--calibrate-dac", joined)

    def test_teensyrom_live_no_cal_logs_warning(self):
        cfg = _tr_serial_cfg()
        with patch("c64cast.hw.teensyrom_dma.usb_serial_number", return_value=None):
            with self.assertLogs("c64cast.audio.dac_curve_resolve", level="WARNING") as cm:
                resolved = dcr.resolve_dac_curve_for_backend(cfg, be=FakeAPI())
                label, table = resolved.label, resolved.table
        self.assertEqual(label, "linear")
        self.assertIsNone(table)
        joined = "\n".join(cm.output)
        self.assertIn("no DAC calibration found", joined)
        self.assertIn("--calibrate-dac", joined)

    def test_offline_no_cal_is_silent(self):
        # be=None → no log (assertNoLogs raises if anything is emitted).
        with self.assertNoLogs("c64cast.audio.dac_curve_resolve", level="INFO"):
            dcr.resolve_dac_curve_for_backend(_u64_cfg())
        with self.assertNoLogs("c64cast.audio.dac_curve_resolve", level="INFO"):
            dcr.resolve_dac_curve_for_backend(_tr_serial_cfg())

    def test_live_calibration_present_is_silent(self):
        cfg = _u64_cfg()
        self.save(cfg, {"1": _result(0)})
        with self.assertNoLogs("c64cast.audio.dac_curve_resolve", level="INFO"):
            label = dcr.resolve_dac_curve_for_backend(cfg, be=_socket_at_d400(1)).label
        self.assertTrue(label.startswith("calibrated:"))


def _socket_at_d400(socket: int) -> FakeAPI:
    """An Ultimate whose populated physical `socket` answers $D400 — what the
    NMI DAC handler's `STA $D418` reaches. Mirrors the rig that exposed the
    bug: both sockets populated, auto-mirroring on, an UltiSID core nominally
    at the same address (the socket wins, so the real chip is audible)."""
    other = 2 if socket == 1 else 1
    api = FakeAPI.ultimate()
    api.config_store[CAT_ADDRESSING] = {
        f"SID Socket {socket} Address": "$D400",
        f"SID Socket {other} Address": "$D420",
        "UltiSID 1 Address": "$D400",
        "Auto Address Mirroring": "Enabled",
    }
    api.config_store[CAT_SOCKETS] = {
        "SID Socket 1": "Enabled",
        "SID Socket 2": "Enabled",
        "SID Detected Socket 1": "6581",
        "SID Detected Socket 2": "6581",
    }
    return api


def _ultisid_at_d400() -> FakeAPI:
    """An Ultimate where nothing physical answers $D400 — the emulated
    UltiSID core owns it and the one populated socket is mapped elsewhere."""
    api = FakeAPI.ultimate()
    api.config_store[CAT_ADDRESSING] = {
        "SID Socket 1 Address": "$D420",
        "UltiSID 1 Address": "$D400",
    }
    api.config_store[CAT_SOCKETS] = {
        "SID Socket 1": "Enabled",
        "SID Detected Socket 1": "6581",
    }
    return api


def _empty_socket_at_d400() -> FakeAPI:
    """An Ultimate whose $D400 socket is mapped but has no chip detected —
    nothing physical is there to mismatch a baked table against."""
    api = FakeAPI.ultimate()
    api.config_store[CAT_ADDRESSING] = {"SID Socket 1 Address": "$D400"}
    api.config_store[CAT_SOCKETS] = {
        "SID Socket 1": "Enabled",
        "SID Detected Socket 1": "None",
    }
    return api


class AutoCurveD400OwnershipTest(DataDirIsolated):
    """Resolution must never hand the baked emulated-UltiSID table to a
    physical chip: measured at ~29% RMS level error cross-chip, which is worse
    than the 4-bit linear path it is supposed to improve on."""

    def test_physical_socket_at_d400_without_calibration_falls_back_to_linear(self):
        cfg = _u64_cfg()
        with self.assertLogs("c64cast.audio.dac_curve_resolve", level="WARNING") as cm:
            resolved = dcr.resolve_dac_curve_for_backend(cfg, be=_socket_at_d400(1))
            label, table = resolved.label, resolved.table
        self.assertEqual(label, "linear")
        self.assertIsNone(table)
        joined = "\n".join(cm.output)
        self.assertIn("socket 1", joined)
        self.assertIn("--calibrate-dac", joined)

    def test_socket_2_at_d400_is_named_in_the_warning(self):
        cfg = _u64_cfg()
        with self.assertLogs("c64cast.audio.dac_curve_resolve", level="WARNING") as cm:
            label = dcr.resolve_dac_curve_for_backend(cfg, be=_socket_at_d400(2)).label
        self.assertEqual(label, "linear")
        self.assertIn("socket 2", "\n".join(cm.output))

    def test_ultisid_at_d400_still_gets_the_baked_table(self):
        # Nothing physical answers $D400, so the baked table is the *matched* one.
        cfg = _u64_cfg()
        resolved = dcr.resolve_dac_curve_for_backend(cfg, be=_ultisid_at_d400())
        label, table = resolved.label, resolved.table
        self.assertEqual(label, "mahoney_ultisid")
        self.assertEqual(table, MAHONEY_ULTISID)

    def test_empty_socket_mapped_at_d400_still_gets_the_baked_table(self):
        # Mapped but no chip detected — nothing physical is there to mismatch.
        cfg = _u64_cfg()
        label = dcr.resolve_dac_curve_for_backend(cfg, be=_empty_socket_at_d400()).label
        self.assertEqual(label, "mahoney_ultisid")

    def test_calibration_for_that_socket_still_wins(self):
        # The guard is a fallback, not a veto: a table measured on the $D400 owner wins.
        cfg = _u64_cfg()
        self.save(cfg, {"1": _result(1), "2": _result(2)})
        resolved = dcr.resolve_dac_curve_for_backend(cfg, be=_socket_at_d400(1))
        label, table = resolved.label, resolved.table
        self.assertTrue(label.startswith("calibrated:"))
        self.assertEqual(table, bytes([1] * 256))

    def test_offline_resolution_is_unchanged_and_silent(self):
        # be=None can't read who owns $D400; --doctor reports that separately.
        with self.assertNoLogs("c64cast.audio.dac_curve_resolve", level="INFO"):
            resolved = dcr.resolve_dac_curve_for_backend(_u64_cfg())
            label, table = resolved.label, resolved.table
        self.assertEqual(label, "mahoney_ultisid")
        self.assertEqual(table, MAHONEY_ULTISID)

    def test_an_ultimate_ii_plus_gets_linear_not_the_ultisid_table(self):
        # A U2+ has no socket map: its $D400 is the C64's own chip, which the
        # baked emulated table mismatches. Unknown is not "UltiSID owns it".
        cfg = _u64_cfg()
        with self.assertLogs("c64cast.audio.dac_curve_resolve", level="WARNING") as cm:
            resolved = dcr.resolve_dac_curve_for_backend(cfg, be=FakeAPI.u2plus())
            label, table = resolved.label, resolved.table
        self.assertEqual((label, table), ("linear", None))
        self.assertIn("could not tell which SID answers $D400", "\n".join(cm.output))

    def test_an_unrefined_ultimate_ii_plus_gets_linear(self):
        # Before refine_capabilities (or under --skip-probe) a U2+ still claims
        # the multi-SID surface, and the categories come back unregistered.
        with self.assertLogs("c64cast.audio.dac_curve_resolve", level="WARNING"):
            label = dcr.resolve_dac_curve_for_backend(_u64_cfg(), be=FakeAPI.ultimate()).label
        self.assertEqual(label, "linear")

    def test_a_failed_socket_map_read_gets_linear(self):
        api = _socket_at_d400(1)

        def unreachable(*args, **kwargs):
            raise ConnectionError("REST timeout")

        api.get_config_category = unreachable  # type: ignore[method-assign]
        with self.assertLogs("c64cast.audio.dac_curve_resolve", level="WARNING"):
            resolved = dcr.resolve_dac_curve_for_backend(_u64_cfg(), be=api)
            label, table = resolved.label, resolved.table
        self.assertEqual((label, table), ("linear", None))

    def test_a_u2plus_calibration_still_wins(self):
        cfg = _u64_cfg()
        self.save(cfg, {"default": _result(5)})
        resolved = dcr.resolve_dac_curve_for_backend(cfg, be=FakeAPI.u2plus())
        label, table = resolved.label, resolved.table
        self.assertTrue(label.startswith("calibrated:"))
        self.assertEqual(table, bytes([5] * 256))

    def test_d400_owner_tells_unknown_from_no_socket(self):
        self.assertEqual(dcs.d400_owner(_socket_at_d400(2)), 2)
        self.assertEqual(dcs.d400_owner(_ultisid_at_d400()), dcs.D400_NO_SOCKET)
        self.assertEqual(dcs.d400_owner(FakeAPI.u2plus()), dcs.D400_UNKNOWN)
        self.assertEqual(dcs.d400_owner(FakeAPI.ultimate()), dcs.D400_UNKNOWN)

    def test_a_link_without_the_socket_map_is_not_asked(self):
        # No multi-SID surface means no answer worth a round-trip.
        api = FakeAPI.u2plus()
        with patch.object(api, "get_config_category", wraps=api.get_config_category) as read:
            self.assertEqual(dcs.d400_owner(api), dcs.D400_UNKNOWN)
        read.assert_not_called()

    def test_explicit_mahoney_is_not_second_guessed(self):
        # The guard only shapes "auto".
        cfg = _u64_cfg()
        cfg.audio.dac_curve = "mahoney_ultisid"
        resolved = dcr.resolve_dac_curve_for_backend(cfg, be=_socket_at_d400(1))
        label, table = resolved.label, resolved.table
        self.assertEqual(label, "mahoney_ultisid")
        self.assertEqual(table, MAHONEY_ULTISID)


def _failing_socket_map(api: FakeAPI) -> FakeAPI:
    def unreachable(*args, **kwargs):
        raise ConnectionError("REST timeout")

    api.get_config_category = unreachable  # type: ignore[method-assign]
    return api


class EntrySelectionByMachineTest(DataDirIsolated):
    """An Ultimate 64 can tell whether a socketed SID answers $D400, so it plays
    that socket's table or none; a TeensyROM+ or an Ultimate II+ has no socket
    to tell apart, so it plays the one entry a run over it measured."""

    EVERY_ENTRY = {"1": _result(1), "2": _result(2), "default": _result(7)}

    def test_a_u64_plays_the_table_of_the_socket_answering_d400(self):
        cfg = _u64_cfg()
        self.save(cfg, self.EVERY_ENTRY)
        for socket in (1, 2):
            with self.subTest(socket=socket):
                table = dcs.load_calibrated_table(cfg, be=_socket_at_d400(socket))
                self.assertEqual(table, bytes([socket] * 256))

    def test_a_u64_ignores_a_default_entry_an_older_run_wrote(self):
        cfg = _u64_cfg()
        path = self.save(cfg, {"default": _result(7)})
        doc = json.loads(path.read_text())
        doc["d400_socket"] = 1
        path.write_text(json.dumps(doc))
        self.assertIsNone(dcs.load_calibrated_table(cfg, be=_socket_at_d400(1)))

    def test_a_u64_with_no_socketed_sid_at_d400_plays_the_built_in_curve(self):
        cfg = _u64_cfg()
        self.save(cfg, self.EVERY_ENTRY)
        resolved = dcr.resolve_dac_curve_for_backend(cfg, be=_ultisid_at_d400())
        self.assertEqual((resolved.label, resolved.table), ("mahoney_ultisid", MAHONEY_ULTISID))

    def test_a_u64_that_cannot_read_its_socket_map_plays_no_table(self):
        cfg = _u64_cfg()
        self.save(cfg, self.EVERY_ENTRY)
        be = _failing_socket_map(_socket_at_d400(2))
        with self.assertLogs("c64cast.audio.dac_curve_resolve", level="WARNING"):
            resolved = dcr.resolve_dac_curve_for_backend(cfg, be=be)
        self.assertEqual((resolved.label, resolved.table), ("linear", None))

    def _plays_only_default(self, cfg, be):
        self.save(cfg, self.EVERY_ENTRY, be=be)
        self.assertEqual(dcs.load_calibrated_table(cfg, be=be), bytes([7] * 256))
        for sids in ({"1": _result(1)}, {"1": _result(1), "2": _result(2)}):
            with self.subTest(sids=sorted(sids)):
                path = dcs.calibration_path(cfg, be)
                path.unlink()
                self.save(cfg, sids, be=be)
                self.assertIsNone(dcs.load_calibrated_table(cfg, be=be))

    def test_a_teensyrom_plays_only_its_default_entry(self):
        with patch("c64cast.hw.teensyrom_dma.usb_serial_number", return_value=None):
            self._plays_only_default(_tr_serial_cfg(), FakeAPI())

    def test_an_ultimate_ii_plus_plays_only_its_default_entry(self):
        self._plays_only_default(_u64_cfg(), FakeAPI.u2plus())

    def test_offline_selection_is_unchanged(self):
        # be=None can't confirm the identity key either, so an offline miss must stay
        # a miss rather than acquiring an assumption of its own.
        cfg = _u64_cfg()
        self.save(cfg, {"1": _result(1), "2": _result(2)})
        self.assertIsNone(dcs.load_calibrated_table(cfg))


class LoopingRingTest(unittest.TestCase):
    def test_the_uploaded_routine_leaves_the_slot_ring_as_written(self):
        """A calibration writes each ring once and captures several laps."""
        from py65.devices.mpu6502 import MPU

        from c64cast.audio.audio_handlers import NMI_ROUTINE, NMI_ROUTINE_ADDR, RING_BUFFER_ADDR

        api = FakeAPI()
        with (
            patch.object(dc.time, "sleep"),
            patch.object(api, "reset", create=True),
            patch.object(api, "run_basic_clear_loop", create=True),
            patch("c64cast.audio.audio_rate.NmiTimer.start"),
        ):
            dc._bring_up_dac_env(cast(C64Backend, api), Config(), lambda _msg: None)
        routine = api.mem_files[f"{NMI_ROUTINE_ADDR:04X}"]
        self.assertEqual(len(routine), len(NMI_ROUTINE))
        ring = dsr.build_slot_ring(range(dsr.codes_per_ring(RING)), RING)
        ram = [0] * 0x10000
        ram[NMI_ROUTINE_ADDR : NMI_ROUTINE_ADDR + len(routine)] = routine
        ram[RING_BUFFER_ADDR : RING_BUFFER_ADDR + RING] = ring
        mpu = MPU(memory=ram)
        played = []
        for _ in range(RING):
            for b in (0x09, 0x00, mpu.p):
                mpu.stPush(b)
            mpu.pc = NMI_ROUTINE_ADDR
            while mpu.pc != 0x0900:
                mpu.step()
            played.append(ram[0xD418])
        self.assertEqual(bytes(played), ring)
        self.assertEqual(bytes(ram[RING_BUFFER_ADDR : RING_BUFFER_ADDR + RING]), ring)


class CalibrateNeedsAPhysicalSidTest(unittest.TestCase):
    """A DAC curve is a property of a real chip: an Ultimate 64 with no socketed
    SID answering $D400 has nothing to calibrate, and the run writes nothing."""

    def _refused(self, api) -> str:
        with (
            patch.object(dc, "_require_sounddevice"),
            patch.object(dc, "_bring_up_dac_env") as bring_up,
            patch.object(dc, "_measure_one") as measure,
            patch.object(dc, "_silence_and_reset") as reset,
            patch.object(dc, "save_calibration") as save,
            patch.object(dc, "resolve_calibration_key", return_value="test-key"),
            patch.object(dc, "_device_provenance", return_value={}),
            self.assertRaises(dc.NoPhysicalSidError) as cm,
        ):
            dc.run_calibration(api, _u64_cfg())
        for step in (bring_up, measure, reset, save):
            step.assert_not_called()
        self.assertEqual(api.config_puts, [])
        return str(cm.exception)

    def test_an_ultisid_at_d400_is_refused(self):
        self.assertIn("no physical SID", self._refused(_ultisid_at_d400()))

    def test_an_empty_socket_at_d400_is_refused(self):
        self.assertIn("no physical SID", self._refused(_empty_socket_at_d400()))

    def test_an_unreadable_socket_map_is_refused(self):
        message = self._refused(_failing_socket_map(_socket_at_d400(1)))
        self.assertIn("could not read", message)

    def test_a_socket_detection_that_finds_nothing_writes_no_default_entry(self):
        fmt = dcap.CaptureFormat(channels=2, samplerate=48000)
        with (
            patch.object(dc, "_require_sounddevice"),
            patch.object(dc, "_bring_up_dac_env"),
            patch.object(dc, "_open_capture", return_value=(0, fmt)),
            patch.object(dc, "_populated_sockets", return_value=[]),
            patch.object(dc, "_measure_one") as measure,
            patch.object(dc, "_silence_and_reset"),
            patch.object(dc, "save_calibration") as save,
            patch.object(dc, "resolve_calibration_key", return_value="test-key"),
            patch.object(dc, "_device_provenance", return_value={}),
            self.assertRaises(dc.NoPhysicalSidError),
        ):
            dc.run_calibration(_socket_at_d400(1), _u64_cfg())
        measure.assert_not_called()
        save.assert_not_called()


class SlotRingLayoutTest(unittest.TestCase):
    def test_ring_is_sync_gap_then_code_ref_pairs(self):
        ring = np.frombuffer(dsr.build_slot_ring([0x0F, 0x37], RING), dtype=np.uint8)
        self.assertEqual(ring.size, RING)
        slots = ring.reshape(-1, dsr.SLOT_SAMPLES)
        # Every slot holds one constant code — that is what makes a plateau.
        self.assertTrue((slots == slots[:, :1]).all())
        seq = slots[:, 0]
        self.assertTrue((seq[: dsr.SYNC_SLOTS] == dsr.REF_ZERO).all())
        self.assertEqual(seq[dsr.SYNC_SLOTS], 0x0F)
        self.assertEqual(seq[dsr.SYNC_SLOTS + 1], dsr.REF_ZERO)
        self.assertEqual(seq[dsr.SYNC_SLOTS + 2], 0x37)
        self.assertTrue((seq[dsr.SYNC_SLOTS + 4 :] == dsr.REF_ZERO).all())

    def test_too_many_codes_is_refused(self):
        with self.assertRaises(ValueError):
            dsr.build_slot_ring(range(dsr.codes_per_ring(RING) + 1), RING)

    def test_batches_cover_every_code_exactly_once(self):
        batches = dsr.plan_code_batches(dsr.codes_per_ring(RING) - 1)
        self.assertEqual(sorted(c for b in batches for c in b), list(range(256)))
        self.assertTrue(all(len(b) <= dsr.codes_per_ring(RING) - 1 for b in batches))

    def test_batches_stride_so_no_ring_holds_a_long_same_nibble_run(self):
        """Slicing 0-110 / 111-221 / 222-255 would put all sixteen codes sharing
        an upper nibble in consecutive slots. On a chip that is silent across
        such a band those slots carry no edges, and a long edgeless run is
        exactly what the sync-gap detector looks for. Striding caps the run at
        16/rings, well under the ~12 consecutive silent codes it would take to
        fake a gap."""
        batches = dsr.plan_code_batches(dsr.codes_per_ring(RING) - 1)
        for batch in batches:
            runs = [len(list(g)) for _, g in itertools.groupby(c >> 4 for c in batch)]
            self.assertLessEqual(max(runs), -(-16 // len(batches)))

    def test_rounds_give_every_code_evenly_spaced_positions(self):
        rounds = dsr.plan_capture_rounds(dsr.codes_per_ring(RING) - 1, rounds=3)
        self.assertEqual(len(rounds), 3)
        for r in rounds:
            self.assertEqual(sorted(c for b in r for c in b), list(range(256)))
        positions = [[b.index(0x37) for b in r if 0x37 in b][0] for r in rounds]
        self.assertEqual(len(set(positions)), 3)


class SlotRingExtractionTest(unittest.TestCase):
    """The extraction is where a calibration goes stably wrong: an open-loop
    slot grid reads mid-plateau on a drifting baseline and returns levels that
    repeat perfectly and mean nothing. These drive it from a synthesized
    capture with a known answer."""

    def test_recovers_known_levels_through_ac_coupling(self):
        codes = [dsr.ANCHOR_CODE, *range(40)]
        levels, want = _simulate(codes)
        got = dsr.extract_slot_levels(levels, len(codes), RING)
        scale = got.levels[0] / want[0]
        err = np.abs(got.levels / scale - want).max() / np.abs(want).max()
        self.assertLess(err, 0.01)
        self.assertGreaterEqual(got.diagnostics["passes"], 3)

    def test_recovers_the_same_levels_from_a_96k_capture(self):
        """Not every capture device does 48 kHz — the cheap HDMI→USB dongles are
        commonly 96 kHz-only. Every timing constant in the extraction comes from
        the `sr` it is handed, so the rate the device forces on us costs nothing
        as long as it is threaded through instead of assumed."""
        codes = [dsr.ANCHOR_CODE, *range(40)]
        cap, want = _simulate(codes, sr=96000)
        got = dsr.extract_slot_levels(cap, len(codes), RING, sr=96000)
        scale = got.levels[0] / want[0]
        err = np.abs(got.levels / scale - want).max() / np.abs(want).max()
        self.assertLess(err, 0.01)
        self.assertAlmostEqual(got.diagnostics["nmi_rate_implied_hz"], NMI_TRUE, delta=2.0)

    def test_recovers_the_levels_from_a_low_rate_capture(self):
        """A fixed 24-sample edge guard left no plateau core in a 48-sample slot
        (12 kHz), so a clean capture at 12 kHz or below was refused as holding
        no ring pass. The guard is a settling time, so it scales with `sr`."""
        codes = [dsr.ANCHOR_CODE, *range(40)]
        for sr in (12000, 8000):
            with self.subTest(sr=sr):
                cap, want = _simulate(codes, sr=sr)
                got = dsr.extract_slot_levels(cap, len(codes), RING, sr=sr)
                scale = got.levels[0] / want[0]
                err = np.abs(got.levels / scale - want).max() / np.abs(want).max()
                self.assertLess(err, 0.02)

    def test_recovers_the_true_nmi_rate_not_the_nominal_one(self):
        """A slot is 192.24 capture samples, not 192: the NMI runs at
        1022727/128 = 7990.05 Hz, not the 8000 Hz it is asked for. Tracking that
        is the difference between a correct grid and a slowly walking one."""
        codes = [dsr.ANCHOR_CODE, *range(40)]
        cap, _ = _simulate(codes)
        got = dsr.extract_slot_levels(cap, len(codes), RING)
        self.assertAlmostEqual(got.diagnostics["nmi_rate_implied_hz"], NMI_TRUE, delta=2.0)
        self.assertAlmostEqual(got.diagnostics["ac_coupling_hz"], 12.0, delta=1.0)

    def test_survives_a_stretched_capture_timebase(self):
        """avfoundation drops samples under load, compressing the timebase. The
        grid tracks edge by edge rather than stepping a nominal pitch, so a
        heavily stretched capture still reads the right levels — and says so in
        the implied NMI rate."""
        codes = [dsr.ANCHOR_CODE, *range(40)]
        cap, want = _simulate(codes, drop_frac=0.12)
        got = dsr.extract_slot_levels(cap, len(codes), RING)
        scale = got.levels[0] / want[0]
        self.assertLess(np.abs(got.levels / scale - want).max() / np.abs(want).max(), 0.02)
        self.assertGreater(got.diagnostics["nmi_rate_implied_hz"], NMI_TRUE * 1.05)

    def test_pass_spread_flags_a_capture_the_grid_could_not_hold(self):
        # Every pass measures the same levels; disagreement means a mistracked capture.
        codes = [dsr.ANCHOR_CODE, *range(40)]
        cap, _ = _simulate(codes)
        self.assertLess(
            dsr.extract_slot_levels(cap, len(codes), RING).diagnostics["pass_spread_frac"], 0.01
        )

    def test_silent_capture_raises_rather_than_inventing_levels(self):
        with self.assertRaises(dsr.MeasurementError):
            dsr.extract_slot_levels(np.zeros(4 * dsr.CAP_SR), 40, RING)


def _dev(name, max_in, default_sr=48000.0, hostapi=0):
    return {
        "name": name,
        "max_input_channels": max_in,
        "default_samplerate": default_sr,
        "hostapi": hostapi,
    }


class _FakeSD:
    """Minimal sounddevice stand-in: a device table plus a settings check that
    accepts only the (channels, rate) combinations each device really supports."""

    def __init__(self, devices, accept=None):
        self._devices = devices
        # {device_index: {(channels, rate), …}}; default = anything up to max_in
        # at any rate.
        self._accept = accept
        self.checked: list[tuple[int, int, int]] = []

    def query_devices(self, dev=None):
        return self._devices if dev is None else self._devices[dev]

    @property
    def default(self):
        raise AssertionError("the system default device was read")

    def check_input_settings(self, device: int, channels: int, samplerate: int, dtype: str):
        self.checked.append((device, channels, samplerate))
        if self._accept is not None:
            ok = (channels, samplerate) in self._accept[device]
        else:
            ok = 1 <= channels <= self._devices[device]["max_input_channels"]
        if not ok:
            raise RuntimeError("Invalid number of channels [PaErrorCode -9998]")


class RingCaptureGateTest(unittest.TestCase):
    """A recording of the *wrong input* still parses. Reported from the field on
    a Windows rig whose capture auto-picked the on-board microphone: ring 1 read
    "2 passes, L($0F)=-0.00001, pass spread 100.08%" — numbers, from room noise —
    and the run then died on ring 2 with a raw traceback, 30 s in. Whether a
    recording is of the ring is decided per ring, before its levels go anywhere."""

    def test_a_real_capture_passes_the_gate(self):
        codes = [dsr.ANCHOR_CODE, *range(40)]
        cap, want = _simulate(codes)
        got = dsr.read_ring_capture(cap, len(codes), RING)
        scale = got.levels[0] / want[0]
        self.assertLess(np.abs(got.levels / scale - want).max() / np.abs(want).max(), 0.01)

    def test_silence_is_refused_before_anything_is_extracted(self):
        with self.assertRaises(dsr.MeasurementError) as ctx:
            dsr.read_ring_capture(np.zeros(4 * dsr.CAP_SR), 40, RING)
        self.assertIn("silence", str(ctx.exception))

    def test_a_capture_that_is_mostly_noise_is_refused(self):
        """The reported failure verbatim: enough noise on top of the ring that
        only one sync marker survives. It used to escape as a traceback."""
        cap, _ = _simulate([dsr.ANCHOR_CODE, *range(40)], noise=0.1)
        with self.assertRaises(dsr.MeasurementError):
            dsr.read_ring_capture(cap, 41, RING)

    def test_levels_the_passes_disagree_about_are_refused(self):
        """The subtler half: the extraction found a grid and returned levels,
        but the passes contradict each other, so the levels are noise. Hardware
        reads 0.01-0.2% here, so anything near 100% must not reach the table."""
        cap, _ = _simulate([dsr.ANCHOR_CODE, *range(40)])
        bad = dsr.SlotLevels(
            levels=np.full(41, 1e-5),
            per_pass=np.zeros((2, 41)),
            diagnostics={"pass_spread_frac": 1.0008, "pass_spread_p95_frac": 1.0008, "passes": 2},
        )
        with patch.object(dsr, "extract_slot_levels", return_value=bad):
            with self.assertRaises(dsr.MeasurementError) as ctx:
                dsr.read_ring_capture(cap, 41, RING)
        self.assertIn("100.1%", str(ctx.exception))

    def test_a_ring_that_does_not_replay_the_same_levels_is_refused(self):
        """The band the gate used to miss. Two orders of magnitude below "you
        recorded the room", one above healthy: the capture really is the ring,
        the grid tracks, the levels are plausible — and they move between passes,
        so the ladder fitted to them is wrong. A link that read 1.85% here wrote
        a table agreeing with the same chip's on 95 of 256 entries."""
        cap, _ = _simulate([dsr.ANCHOR_CODE, *range(40)])
        wobbly = dsr.SlotLevels(
            levels=np.linspace(-0.5, 0.5, 41),
            per_pass=np.zeros((3, 41)),
            diagnostics={"pass_spread_frac": 0.0185, "pass_spread_p95_frac": 0.0185, "passes": 3},
        )
        with patch.object(dsr, "extract_slot_levels", return_value=wobbly):
            with self.assertRaises(dsr.UnsteadyRingError) as ctx:
                dsr.read_ring_capture(cap, 41, RING)
        msg = str(ctx.exception)
        self.assertIn("1.85%", msg)
        # Must say the ring is real but unsteady, or it reads as "your capture device
        # is wrong" and sends the user to re-cable a rig that is already correct.
        self.assertIn("not replaying the same levels", msg)

    def test_the_unsteady_advice_does_not_send_the_user_to_the_cabling(self):
        """The number this failure is built from reads like the mistracked-capture
        one, so the advice has to invert: the input is right and the ring is
        playing. Pointing at the input instead would have someone re-cable a rig
        that is already correct."""
        msg = dc._unsteady_ring_message(
            "its ring passes disagree by 1.85%",
            {
                "pass_spread_p95_frac": 0.0185,
                "pass_residual_frac": 0.016,
                "pass_gain_span_frac": 0.01,
            },
            None,
        )
        self.assertIn("input is right", msg)
        self.assertNotIn("--audio-device", msg)
        # The one cause the tool cannot clear: over a link with no config API it mutes
        # nothing, so anything up in the machine's mixer lands in the measurement.
        self.assertIn("nothing is muted for you", msg)

    def test_the_unsteady_failure_says_an_earlier_calibration_keeps_playing(self):
        msg = dc._unsteady_ring_message(
            "its ring passes disagree by 1.85%", {"pass_residual_frac": 0.016}, None
        )
        self.assertIn("keeps its previous calibration, else the baked/linear curve", msg)

    def test_a_drifting_level_is_not_blamed_on_the_mixer(self):
        """Both failure modes reach the same pass_spread_frac, and the advice for
        one is useless for the other: muting another source cannot fix a capture
        whose level was still settling. When rescaling each pass collapses the
        disagreement, the ring replayed faithfully and only the level moved."""
        msg = dc._unsteady_ring_message(
            "its ring passes disagree by 1.30%",
            {
                "pass_spread_p95_frac": 0.013,
                "pass_residual_frac": 0.0004,
                "pass_gain_span_frac": 0.07,
                "pass_gains": [0.978, 1.000, 1.022],
            },
            None,
        )
        self.assertIn("level change, not a different ring", msg)
        self.assertIn("had not settled", msg)
        self.assertNotIn("nothing is muted for you", msg)

    def test_the_two_unsteady_kinds_are_separated_by_the_residual(self):
        """The discriminator itself, on the numbers that motivated it: a per-pass
        gain absorbs a drift and leaves the control's residual behind, but cannot
        absorb laps that genuinely differ."""
        levels = np.linspace(-0.5, 0.5, 41)
        drift = levels * np.array([0.97, 1.0, 1.03])[:, None]
        gains, resid = dsr._pass_gain_decomposition(drift, drift.mean(axis=0), 0.5)
        self.assertAlmostEqual(float(np.max(gains) - np.min(gains)), 0.06, places=3)
        self.assertLess(resid, 1e-9)  # a pure gain change leaves nothing behind

        rng = np.random.default_rng(1)
        noisy = levels + rng.normal(0, 0.01, (3, 41))
        _, resid_noisy = dsr._pass_gain_decomposition(noisy, noisy.mean(axis=0), 0.5)
        self.assertGreater(resid_noisy, 0.005)

    def test_passes_that_agree_exactly_are_not_classified_as_drift(self):
        """A spread of zero leaves nothing to classify. The two call sites used
        to implement the discriminator separately and only one carried this
        guard; the shared predicate keeps it for both."""
        self.assertFalse(
            dsr.is_level_drift({"pass_spread_p95_frac": 0.0, "pass_residual_frac": 0.0})
        )

    def test_a_run_of_marginal_rings_is_called_out_though_each_ring_passed(self):
        """Rings under the trust gate still add up to a table worth re-measuring:
        one run whose rings sat at 0.2-0.44% produced a table disagreeing with the
        same chip measured cleanly by 18% RMS, where two clean runs agree to 0.12%.
        No single ring failed anything, so nothing said so."""
        count, note = dc._marginal_run_summary([0.0003, 0.0031, 0.0044, 0.0002, 0.0025], "SID")
        self.assertEqual(count, 3)
        assert note is not None
        self.assertIn("3/5 rings", note)
        self.assertIn("0.44%", note)
        # It must not read as a failure — the table is written either way.
        self.assertIn("still written", note)

    def test_a_clean_run_says_nothing(self):
        """The summary only earns its place by being absent on a healthy run."""
        self.assertEqual(dc._marginal_run_summary([0.0003, 0.0011, 0.0002], "SID"), (0, None))

    def test_one_glitched_slot_does_not_fail_an_otherwise_perfect_ring(self):
        """The regression. Individual slots glitch: on every refused capture
        examined, 1-6 codes out of ~86 read far off on exactly one pass while
        the rest agreed to 0.004%. Driven through the REAL gate — an
        extraction stub carrying the glitched per-pass matrix, then
        read_ring_capture must hand the measurement back rather than refuse
        it (the old form only re-did the percentile math in numpy, so it
        kept passing even if the gate itself regressed)."""
        levels = np.linspace(-0.5, 0.5, 41)
        pp = np.tile(levels, (3, 1))
        pp[2, 16] += 0.25  # one slot, one pass — a glitch, not an unsteady ring
        scale = float(np.max(np.abs(np.median(pp, axis=0))))
        worst = float(np.max(pp.std(axis=0))) / scale
        p95 = float(np.percentile(pp.std(axis=0), 95)) / scale
        self.assertGreater(worst, dsr.RING_TRUST_MAX_SPREAD)  # the old gate refused it
        glitched = dsr.SlotLevels(
            levels=np.median(pp, axis=0),
            per_pass=pp,
            diagnostics={"pass_spread_frac": worst, "pass_spread_p95_frac": p95, "passes": 3},
        )
        cap = np.linspace(-1.0, 1.0, 512)  # past the silence gate
        with patch.object(dsr, "extract_slot_levels", return_value=glitched):
            self.assertIs(dsr.read_ring_capture(cap, 41, RING), glitched)

    def test_a_glitched_slot_is_discarded_rather_than_averaged_in(self):
        """A mean folds the outlier into that code's level and the error survives
        into the ladder, which is what a wrong entry sounds like. With three
        passes the median discards it outright."""
        pp = np.tile(np.linspace(-0.5, 0.5, 41), (3, 1))
        pp[2, 16] += 0.25
        self.assertAlmostEqual(float(np.median(pp, axis=0)[16]), float(pp[0, 16]), places=9)
        self.assertGreater(abs(float(pp.mean(axis=0)[16]) - float(pp[0, 16])), 0.08)

    def test_a_ring_where_every_code_moves_is_still_refused(self):
        """The robust statistic must not be a way through for a ring that really
        is not replaying: that moves every code, so it moves the 95th percentile
        too — and read_ring_capture refuses the capture instead of letting the
        levels reach the table. Driven through the real gate with an extraction
        stub carrying the unsteady per-pass matrix (the healthy-band test's
        harness)."""
        rng = np.random.default_rng(5)
        levels = np.linspace(-0.5, 0.5, 41)
        pp = levels + rng.normal(0, 0.02, (3, 41))
        scale = float(np.max(np.abs(np.median(pp, axis=0))))
        spread = float(np.percentile(pp.std(axis=0), 95)) / scale
        unsteady = dsr.SlotLevels(
            levels=np.median(pp, axis=0),
            per_pass=pp,
            diagnostics={
                "pass_spread_frac": spread,
                "pass_spread_p95_frac": spread,
                "passes": 3,
            },
        )
        cap = np.linspace(-1.0, 1.0, 512)  # past the silence gate
        with patch.object(dsr, "extract_slot_levels", return_value=unsteady):
            with self.assertRaises(dsr.UnsteadyRingError):
                dsr.read_ring_capture(cap, 41, RING)

    def test_the_refused_capture_is_saved_for_diagnosis(self):
        """A refused capture is the only evidence for the refusal, and repeating
        it costs a hardware run that may not reproduce the fault. Twice a
        calibration has been rejected on a number that could not be gone back to.
        The codes and rate travel with the waveform because extraction needs them."""
        cap = np.linspace(-1.0, 1.0, 512)
        fmt = dcap.CaptureFormat(channels=2, samplerate=48000)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"C64CAST_DATA_DIR": tmp}):
                path = dc._save_unusable_capture(
                    cap, [dsr.ANCHOR_CODE, 1, 2], fmt, "tr-abc", {"pass_spread_frac": 0.013}
                )
            self.assertIsNotNone(path)
            assert path is not None
            self.assertTrue(path.exists())
            with np.load(path) as z:
                np.testing.assert_allclose(z["capture"], cap, atol=1e-6)
                self.assertEqual(z["codes"].tolist(), [dsr.ANCHOR_CODE, 1, 2])
                self.assertEqual(int(z["samplerate"]), 48000)
                self.assertEqual(json.loads(str(z["diagnostics"]))["pass_spread_frac"], 0.013)

    def test_saving_the_capture_never_masks_the_real_failure(self):
        """It is a diagnosis aid. A full disk or a read-only data dir must still
        surface the measurement failure, not replace it with an OSError."""
        fmt = dcap.CaptureFormat(channels=2, samplerate=48000)
        with patch.object(dc.paths, "unusable_capture_dir", side_effect=OSError("read-only")):
            self.assertIsNone(dc._save_unusable_capture(np.zeros(8), [1], fmt, "k", {}))

    def test_the_healthy_band_still_passes_untouched(self):
        """The gate moved by 20x, so the case it must not start refusing is the
        ordinary one: hardware reads 0.01-0.2%."""
        cap, _ = _simulate([dsr.ANCHOR_CODE, *range(40)])
        fine = dsr.SlotLevels(
            levels=np.linspace(-0.5, 0.5, 41),
            per_pass=np.zeros((3, 41)),
            diagnostics={"pass_spread_frac": 0.002, "pass_spread_p95_frac": 0.002, "passes": 3},
        )
        with patch.object(dsr, "extract_slot_levels", return_value=fine):
            self.assertIs(dsr.read_ring_capture(cap, 41, RING), fine)

    def test_the_failure_names_the_device_and_the_alternatives(self):
        """Every reason above reads like a bug in the measurement; it is almost
        always the rig. The message the user sees has to say which input was
        recorded from, and which ones they could pick instead."""
        fake = _FakeSD([_dev("Microphone (2- Realtek(R) Audio", 2), _dev("Cam Link 4K", 2)])
        with patch.dict("sys.modules", {"sounddevice": fake}):
            msg = dcap.capture_fault_message(0, "it recorded silence", 1e-5)
        self.assertIn("Realtek", msg)
        self.assertIn("microphone", msg)
        self.assertIn("Cam Link 4K", msg)
        self.assertIn("--audio-device", msg)


class MergeMeasurementsTest(unittest.TestCase):
    def test_rings_are_rescaled_onto_the_common_anchor(self):
        # Rings whose capture gain differs by 2x merge via the shared anchor code.
        a = dsr.SlotLevels(np.array([1.0, 0.5, 0.25]), np.zeros((2, 3)), {})
        b = dsr.SlotLevels(np.array([2.0, 1.0, -1.0]), np.zeros((2, 3)), {})
        raw, metrics = dsr.merge_measurements([([1, 2], a), ([3, 4], b)])
        self.assertEqual([c for c, _ in raw], [1, 2, 3, 4])
        vals = [v for _, v in raw]
        # Half of ring a's anchor and half of ring b's must land on one level.
        self.assertAlmostEqual(vals[0], vals[2])
        self.assertEqual(metrics["rings"], 2)

    def test_repeated_codes_are_averaged_and_their_spread_reported(self):
        a = dsr.SlotLevels(np.array([1.0, 0.4]), np.zeros((2, 2)), {})
        b = dsr.SlotLevels(np.array([1.0, 0.6]), np.zeros((2, 2)), {})
        raw, metrics = dsr.merge_measurements([([7], a), ([7], b)])
        self.assertAlmostEqual(raw[0][1], 0.5)
        self.assertAlmostEqual(metrics["context_spread_frac"], 0.2, places=4)


class BuildSidtableTest(unittest.TestCase):
    def test_reconstruct_from_synthetic_signed_curve(self):
        sidtable, metrics = dsr.build_sidtable_from_levels(_signed_levels())
        assert sidtable is not None
        self.assertEqual(len(sidtable), 256)
        self.assertTrue(all(0 <= v <= 255 for v in sidtable))
        self.assertIn("signed_span", metrics)
        lo, hi = metrics["signed_span"]
        self.assertLess(lo, hi)
        self.assertGreater(metrics["ladder_bits"], 4.0)


class Volume0SelfTestTest(DataDirIsolated):
    """Codes $h0 set the master volume nibble to 0, so their output level is
    $00's whatever the upper nibble does — L($h0) must measure zero. That holds
    with no model assumptions, which makes it the one check that can tell a
    sound measurement from one whose numbers are not output levels at all."""

    def test_consistent_measurement_passes_and_yields_a_table(self):
        sidtable, metrics = dsr.build_sidtable_from_levels(_signed_levels())
        self.assertIsNotNone(sidtable)
        self.assertAlmostEqual(metrics["volume0_selftest_worst"], 0.0, places=6)
        self.assertEqual(len(metrics["volume0_selftest"]), 16)

    def test_inconsistent_measurement_is_rejected_with_no_table(self):
        # Master-volume-0 codes coming back with an upper-nibble-dependent level
        # is impossible for any real set of levels.
        raw = [(c, v + 0.02 * (c >> 4) if (c & 0x0F) == 0 else v) for c, v in _signed_levels()]
        sidtable, metrics = dsr.build_sidtable_from_levels(raw)
        self.assertIsNone(sidtable)
        self.assertGreater(metrics["volume0_selftest_worst"], dsr.SELFTEST_TOLERANCE)
        self.assertIn("signed_span", metrics)
        self.assertEqual(len(metrics["volume0_selftest"]), 16)

    def test_rejection_writes_no_sidtable_and_reads_back_as_no_calibration(self):
        cfg = _u64_cfg()
        raw = [(c, v + 0.3 if (c & 0x0F) == 0 else v) for c, v in _signed_levels()]
        sidtable, metrics = dsr.build_sidtable_from_levels(raw)
        self.assertIsNone(sidtable)
        path = self.save(cfg, {"default": dcs.CalibrationResult(sidtable, metrics, None, raw)})
        doc = json.loads(path.read_text())
        entry = doc["sids"]["default"]
        self.assertNotIn("sidtable", entry)
        # The raw levels are kept so the failure can be investigated offline.
        self.assertEqual(len(entry["raw_signed_levels"]), 256)
        self.assertIsNone(dcs.load_calibrated_table(cfg))

    def test_a_rejected_rerun_keeps_the_previous_table(self):
        # The CLI and troubleshooting.md both promise playback keeps the
        # previous curve when a run is rejected.
        cfg = _u64_cfg()
        self.save(cfg, {"1": _result(1), "2": _result(2)})
        raw = [(c, v + 0.3 if (c & 0x0F) == 0 else v) for c, v in _signed_levels()]
        sidtable, metrics = dsr.build_sidtable_from_levels(raw)
        rejected = dcs.CalibrationResult(sidtable, metrics, "6581", raw)
        path = self.save(cfg, {"1": _result(9), "2": rejected})
        sids = json.loads(path.read_text())["sids"]
        self.assertEqual(sids["1"]["sidtable"], [9] * 256)
        self.assertEqual(sids["2"]["sidtable"], [2] * 256)
        self.assertEqual(len(sids["2"]["rejected"]["raw_signed_levels"]), 256)
        self.assertNotIn("sidtable", sids["2"]["rejected"])
        api = FakeAPI.ultimate()
        api.config_store[CAT_ADDRESSING] = {
            "SID Socket 1 Address": "$D420",
            "SID Socket 2 Address": "$D400",
        }
        api.config_store[CAT_SOCKETS] = {
            "SID Socket 1": "Enabled",
            "SID Socket 2": "Enabled",
            "SID Detected Socket 1": "6581",
            "SID Detected Socket 2": "6581",
        }
        self.assertEqual(dcs.load_calibrated_table(cfg, be=api), bytes([2] * 256))

    def test_a_rerun_keeps_the_tables_of_sockets_it_did_not_measure(self):
        cfg = _u64_cfg()
        self.save(cfg, {"1": _result(1), "2": _result(2)})
        path = self.save(cfg, {"1": _result(9)})
        doc = json.loads(path.read_text())
        self.assertEqual(doc["sids"]["1"]["sidtable"], [9] * 256)
        self.assertEqual(doc["sids"]["2"]["sidtable"], [2] * 256)

    def test_a_default_run_keeps_the_socket_tables(self):
        cfg = _u64_cfg()
        self.save(cfg, {"1": _result(1), "2": _result(2)})
        path = self.save(cfg, {"default": _result(7)})
        sids = json.loads(path.read_text())["sids"]
        self.assertEqual(
            {name: entry["sidtable"][0] for name, entry in sids.items()},
            {"1": 1, "2": 2, "default": 7},
        )

    def _rejected(self, detected=None):
        raw = [(c, v + 0.3 if (c & 0x0F) == 0 else v) for c, v in _signed_levels()]
        sidtable, metrics = dsr.build_sidtable_from_levels(raw)
        return dcs.CalibrationResult(sidtable, metrics, detected, raw)

    def test_a_rejected_rerun_on_a_swapped_chip_drops_the_old_table(self):
        cfg = _u64_cfg()
        self.save(cfg, {"1": dcs.CalibrationResult([4] * 256, {}, "6581")})
        path = self.save(cfg, {"1": self._rejected("8580")})
        entry = json.loads(path.read_text())["sids"]["1"]
        self.assertNotIn("sidtable", entry)
        self.assertEqual(entry["detected"], "8580")

    def test_a_second_rejection_replaces_the_first(self):
        cfg = _u64_cfg()
        self.save(cfg, {"default": self._rejected()})
        second = self._rejected("ARMSID 6581")
        path = self.save(cfg, {"default": second})
        entry = json.loads(path.read_text())["sids"]["default"]
        self.assertNotIn("rejected", entry)
        self.assertEqual(entry["detected"], "ARMSID 6581")

    def test_a_rejection_over_an_unreadable_file_still_saves(self):
        cfg = _u64_cfg()
        path = self.save(cfg, {"default": _result(5)})
        for previous in (
            "{ not json",
            json.dumps({"schema": 1, "sids": {"default": {"sidtable": [5] * 256}}}),
        ):
            with self.subTest(previous=previous[:9]):
                path.write_text(previous)
                self.save(cfg, {"default": self._rejected()})
                entry = json.loads(path.read_text())["sids"]["default"]
                self.assertNotIn("sidtable", entry)
                self.assertNotIn("rejected", entry)


class LadderMetricsTest(unittest.TestCase):
    def test_quality_is_independent_of_capture_gain(self):
        """The metrics this replaced counted level steps exceeding the capture
        noise floor, so a quieter rig scored more "effective bits" on identical
        hardware — it once rated a chip degraded to ~4 bits above a working one.
        Scaling the whole capture must not change the ladder's quality figures."""
        _, m1 = dsr.build_sidtable_from_levels(_signed_levels())
        _, m2 = dsr.build_sidtable_from_levels([(c, v * 10.0) for c, v in _signed_levels()])
        for k in ("ladder_bits", "worst_gap_frac", "ladder_rms_err_frac"):
            self.assertAlmostEqual(m1[k], m2[k], places=3, msg=k)

    def test_worst_gap_position_is_reported_relative_to_silence(self):
        sidtable, metrics = dsr.build_sidtable_from_levels(_signed_levels())
        self.assertIsNotNone(sidtable)
        # 0 = the gap straddles silence (crossover distortion), ±0.5 = it sits
        # out at an extreme, where the same gap is benign.
        self.assertGreaterEqual(metrics["worst_gap_from_zero_frac"], -0.5)
        self.assertLessEqual(metrics["worst_gap_from_zero_frac"], 0.5)
        self.assertGreaterEqual(metrics["crossover_gap_frac"], 0.0)


class ResolveCaptureFormatTest(unittest.TestCase):
    """A capture device is not necessarily a Cam Link. Opening a mono-only input
    with a hardcoded channels=2, or a 96 kHz-only HDMI dongle at 48 kHz, is how
    a calibration run used to die with a raw `PortAudioError`."""

    def _run(self, fake, dev=0):
        with patch.dict("sys.modules", {"sounddevice": fake}):
            return dcap.resolve_capture_format(dev)

    def test_prefers_stereo_at_the_nominal_rate(self):
        fake = _FakeSD([_dev("Cam Link 4K", 2)])
        self.assertEqual(self._run(fake), (2, dsr.CAP_SR))

    def test_falls_back_to_mono_on_a_mono_only_device(self):
        fake = _FakeSD([_dev("Mono Capture", 1)])
        self.assertEqual(self._run(fake), (1, dsr.CAP_SR))
        # 2 is never even probed on a device that reports a single channel.
        self.assertEqual(fake.checked, [(0, 1, dsr.CAP_SR)])

    def test_falls_back_when_a_device_lies_about_its_channel_count(self):
        """max_input_channels is what the driver advertises; PortAudio can still
        refuse that count at the requested rate. Probe, don't trust."""
        fake = _FakeSD([_dev("Fussy Capture", 2)], accept={0: {(1, 48000)}})
        self.assertEqual(self._run(fake), (1, 48000))
        self.assertEqual(fake.checked, [(0, 2, 48000), (0, 1, 48000)])

    def test_96k_only_dongle_is_measured_at_96k(self):
        """The cheap MacroSilicon HDMI→USB capture sticks are commonly 96 kHz-only.
        extract_slot_levels takes its rate as a parameter, so this measures fine."""
        fake = _FakeSD([_dev("USB Digital Audio", 2, 96000.0)], accept={0: {(2, 96000)}})
        self.assertEqual(self._run(fake), (2, 96000))

    def test_rate_is_preferred_over_channel_count(self):
        """A 48 kHz mono capture beats a 96 kHz stereo one — the channel fold is
        free, the rate change is the compromise."""
        fake = _FakeSD([_dev("Odd Capture", 2)], accept={0: {(1, 48000), (2, 96000)}})
        self.assertEqual(self._run(fake), (1, 48000))

    def test_native_rate_is_tried_before_the_static_fallbacks(self):
        fake = _FakeSD([_dev("Odd Rate", 1, 22050.0)], accept={0: {(1, 22050)}})
        self.assertEqual(self._run(fake), (1, 22050))

    def test_multichannel_device_captures_the_first_pair(self):
        fake = _FakeSD([_dev("8-in Interface", 8)])
        self.assertEqual(self._run(fake), (2, dsr.CAP_SR))

    def test_output_only_device_raises_actionable_error(self):
        fake = _FakeSD([_dev("Speakers", 0), _dev("Cam Link 4K", 2)])
        with self.assertRaises(dcap.CaptureUnavailableError) as ctx:
            self._run(fake, dev=0)
        # The message must name a device the user can actually pass instead.
        self.assertIn("Cam Link 4K", str(ctx.exception))
        self.assertIn("--audio-device", str(ctx.exception))

    def test_no_workable_format_raises_capture_unavailable(self):
        fake = _FakeSD([_dev("Hostile Capture", 2)], accept={0: set()})
        with self.assertRaises(dcap.CaptureUnavailableError):
            self._run(fake)


_FACETIME = CameraInfo(index=0, name="FaceTime HD Camera", vid=None, pid=None, backend=1200)
_CAMLINK = CameraInfo(index=1, name="Cam Link 4K", vid=0x0FD9, pid=0x0066, backend=1200)
_HD60 = CameraInfo(index=2, name="Game Capture HD60 S+", vid=0x0FD9, pid=0x006A, backend=1200)
_MIC = "MacBook Pro Microphone"


class FindCaptureDeviceTest(unittest.TestCase):
    """The capture input is the one --audio-device names, else the one named
    like the HDMI capture device; it is never the system default input, which
    on a laptop is the microphone and measures room noise (#568). Reading
    ``sd.default`` fails these tests through :class:`_FakeSD`."""

    cameras = [_FACETIME, _CAMLINK]

    def _run(self, inputs, preferred=None, *, cameras=None, camera_extra=True):
        fake = _FakeSD([_dev(name, ch, hostapi=sum(api)) for name, ch, *api in inputs])
        cams = self.cameras if cameras is None else cameras
        with (
            patch.dict("sys.modules", {"sounddevice": fake}),
            patch.object(camera, "camera_enumeration_available", return_value=camera_extra),
            patch.object(camera, "enumerate_cameras", return_value=list(cams)),
            self.assertLogs("c64cast.audio.dac_capture_device", level="INFO") as logs,
        ):
            logs.records.append(None)  # keep assertLogs satisfied when nothing logs
            return dcap.find_capture_device(preferred)

    def _refused(self, inputs, preferred=None, **kwargs):
        with self.assertRaises(dcap.CaptureUnavailableError) as cm:
            self._run(inputs, preferred, **kwargs)
        message = str(cm.exception)
        self.assertIn("--audio-device", message)
        for name, ch, *_ in inputs:
            if ch > 0:
                self.assertIn(name, message)
        return message

    def test_the_input_named_like_the_capture_device_is_picked(self):
        self.assertEqual(self._run([(_MIC, 1), ("Speakers", 0), ("Cam Link 4K", 2)]), 2)

    def test_a_microphone_alone_is_refused(self):
        message = self._refused([(_MIC, 1)])
        self.assertIn("no audio input named like the capture device 'Cam Link 4K'", message)

    def test_no_capture_device_is_refused(self):
        message = self._refused([(_MIC, 1), ("Cam Link 4K", 2)], cameras=[_FACETIME])
        self.assertIn("no connected camera looks like an HDMI capture device", message)
        self.assertIn("FaceTime HD Camera", message)

    def test_two_capture_devices_are_ambiguous(self):
        message = self._refused(
            [(_MIC, 1), ("Cam Link 4K", 2), ("Game Capture HD60 S+", 2)],
            cameras=[_FACETIME, _CAMLINK, _HD60],
        )
        self.assertIn("2 connected cameras", message)

    def test_two_inputs_named_like_the_capture_device_are_ambiguous(self):
        message = self._refused([("Cam Link 4K", 2), ("Cam Link 4K #2", 2)])
        self.assertIn("more than one audio input named like", message)

    def test_a_missing_camera_extra_is_refused(self):
        message = self._refused([(_MIC, 1), ("Cam Link 4K", 2)], camera_extra=False)
        self.assertIn("'camera' extra", message)

    def test_audio_device_overrides_the_discovery(self):
        inputs = [("Microphone (Realtek)", 2), ("Cam Link 4K", 2)]
        self.assertEqual(self._run(inputs, preferred=0), 0)
        self.assertEqual(self._run(inputs, preferred="0"), 0)
        self.assertEqual(self._run(inputs, preferred="realtek"), 0)

    def test_audio_device_needs_neither_the_extra_nor_a_capture_device(self):
        inputs = [(_MIC, 1), ("Line In", 2)]
        self.assertEqual(self._run(inputs, "line in", cameras=[], camera_extra=False), 1)

    def test_an_exact_name_wins_over_a_longer_one(self):
        self.assertEqual(self._run([("Cam Link 4K #2", 2), ("Cam Link 4K", 2)], "cam link 4k"), 1)

    def test_an_audio_device_naming_nothing_is_refused_not_rerouted(self):
        inputs = [(_MIC, 1), ("Cam Link 4K", 2)]
        self.assertIn("matches no audio input", self._refused(inputs, "scarlett"))
        self.assertIn(
            "matches more than one", self._refused(inputs + [("Cam Link 4K #2", 2)], "link")
        )
        self.assertIn("system default input", self._refused(inputs, "-1"))
        self.assertIn("system default input", self._refused(inputs, -1))

    def test_an_index_that_is_not_an_input_is_refused(self):
        inputs = [(_MIC, 1), ("Speakers", 0), ("Cam Link 4K", 2)]
        self.assertIn("is not an audio input", self._refused(inputs, 1))
        self.assertIn("is not an audio input", self._refused(inputs, "7"))

    # Windows lists each input once per host API; MME (0) truncates names to 31
    # characters, the others (1, 2) carry the full name.
    windows = [
        ("Microphone (Realtek Audio)", 2, 0),
        ("Digital Audio Interface (Cam Li", 2, 0),
        ("Microphone (Realtek Audio)", 2, 1),
        ("Digital Audio Interface (Cam Link 4K)", 2, 1),
        ("Digital Audio Interface (Cam Link 4K)", 2, 2),
    ]

    def test_one_input_listed_by_several_host_apis_is_one_input(self):
        self.assertEqual(self._run(self.windows), 3)
        self.assertEqual(self._run(self.windows, "cam link"), 3)
        self.assertEqual(self._run(self.windows, "realtek"), 0)

    def test_two_inputs_in_one_host_api_stay_ambiguous(self):
        inputs = self.windows + [("Digital Audio Interface (Cam Link 4K #2)", 2, 2)]
        self.assertIn("more than one audio input named like", self._refused(inputs))
        line_in = self.windows + [("Line In (Realtek Audio)", 2, 1)]
        self.assertIn("matches more than one", self._refused(line_in, "realtek"))
        self.assertIn("matches more than one", self._refused(inputs, "link 4k"))

    def test_an_output_only_device_is_not_a_candidate(self):
        message = self._refused([("Cam Link 4K", 0)])
        self.assertIn("no audio input named like", message)


class RunCalibrateDacCaptureInputTest(unittest.TestCase):
    """A capture input that cannot be found stops ``--calibrate-dac`` before it
    connects, so nothing is written to the machine."""

    def test_an_unfound_capture_input_exits_3_before_connecting(self):
        import argparse

        from c64cast.app import cli_commands

        error = dcap.CaptureUnavailableError("install the 'camera' extra, or --audio-device")
        with (
            patch.object(cli_commands, "AUDIO_AVAILABLE", True),
            patch.object(cli_commands, "find_capture_device", side_effect=error) as find,
            patch.object(cli_commands, "make_backend") as make_backend,
            self.assertLogs("c64cast", level="ERROR") as cm,
        ):
            rc = cli_commands.run_calibrate_dac(
                _u64_cfg(), argparse.Namespace(audio_device="scarlett")
            )
        self.assertEqual(rc, 3)
        find.assert_called_once_with("scarlett")
        make_backend.assert_not_called()
        self.assertIn("--audio-device", cm.output[0])


class StatusScreenTest(unittest.TestCase):
    """The on-C64-screen wait message: centered white text as screen codes
    (not ASCII/PETSCII), lines that fit the 40-column screen, a duration
    estimate derived from the real ring plan, and — the safety property —
    every screen write lands before the first measurement."""

    def test_paint_centers_the_text_and_colors_it_white(self):
        api = FakeAPI()
        dc._paint_status_line(api, 10, "ABC")
        base = 10 * 40 + (40 - 3) // 2
        self.assertEqual(api.mem_files[f"{0x0400 + base:04X}"], bytes([0x01, 0x02, 0x03]))
        self.assertEqual(api.mem_files[f"{0xD800 + base:04X}"], bytes([1, 1, 1]))

    def test_screen_codes_use_the_uppercase_screen_set(self):
        self.assertEqual(dc._screen_codes("@AZ"), bytes([0x00, 0x01, 0x1A]))
        self.assertEqual(dc._screen_codes("a"), dc._screen_codes("A"))
        self.assertEqual(dc._screen_codes(" -09"), bytes([0x20, 0x2D, 0x30, 0x39]))

    def test_message_lines_fit_the_screen_as_screen_codes(self):
        lines = (
            dc._TITLE_TEXT,
            dc._estimate_text(1, 4.5, 0.4),
            dc._estimate_text(2, 4.5, 0.4),
        )
        for text in lines:
            self.assertLessEqual(len(text), 40, text)
            self.assertTrue(all(c < 0x40 for c in dc._screen_codes(text)), text)

    def test_estimate_derives_from_the_ring_plan(self):
        rings = sum(len(batches) for batches in dc._plan_rounds())
        for n_sids in (1, 2):
            text = dc._estimate_text(n_sids, 4.5, 0.4)
            claimed = int(text.split("ABOUT ")[1].split(" ")[0])
            actual = n_sids * (rings * 4.9 + dc._PER_SID_OVERHEAD_S)
            self.assertLessEqual(abs(claimed - actual), dc._ESTIMATE_GRANULARITY_S / 2, text)

    def test_run_paints_both_lines_before_any_measurement(self):
        api = FakeAPI()  # default profile: no multi-SID surface → 1 SID
        fmt = dcap.CaptureFormat(channels=2, samplerate=48000)

        def fake_measure(ctx, label):
            ctx.be.ops.append(("measure",))
            return [0] * 256, {"ladder_bits": 6.5}, []

        with (
            patch.object(dc, "_require_sounddevice"),
            patch.object(dc, "_bring_up_dac_env"),
            patch.object(dc, "_open_capture", return_value=(0, fmt)),
            patch.object(dc, "_measure_one", side_effect=fake_measure),
            patch.object(dc, "_silence_and_reset"),
            patch.object(dc, "save_calibration", return_value=Path("cal.json")),
            patch.object(dc, "_report_run"),
            patch.object(dc, "resolve_calibration_key", return_value="test-key"),
            patch.object(dc, "_device_provenance", return_value={}),
        ):
            dc.run_calibration(api, _u64_cfg())

        paints = [i for i, op in enumerate(api.ops) if op[0] == "write_memory_file"]
        measures = [i for i, op in enumerate(api.ops) if op[0] == "measure"]
        self.assertEqual(len(paints), 4)  # 2 lines × (screen + color RAM)
        self.assertEqual(len(measures), 1)
        self.assertTrue(max(paints) < min(measures), api.ops)


class SilenceAndResetTest(unittest.TestCase):
    """`_silence_and_reset` runs in `run_calibration`'s `finally`, and its
    three steps are independent promises: under one `try` a failed CIA #2
    write skipped both the SID silencing and the reset, ending a run with the
    DAC still driven."""

    def _recorder(self, *, failing: str | None = None) -> SimpleNamespace:
        ops: list[str] = []

        def step(name: str):
            def run(*args, **kwargs) -> None:
                if name == failing:
                    raise RuntimeError("DMA link down")
                ops.append(name)

            return run

        return SimpleNamespace(
            ops=ops,
            write_regs=step("write_regs"),
            silence_sid=step("silence_sid"),
            reset=step("reset"),
        )

    def test_every_step_runs_in_order(self):
        be = self._recorder()
        dc._silence_and_reset(be)
        self.assertEqual(be.ops, ["write_regs", "silence_sid", "reset"])

    def test_a_failing_cia_write_does_not_starve_the_silence_and_reset(self):
        be = self._recorder(failing="write_regs")
        with self.assertLogs("c64cast.audio.dac_calibration", level="ERROR"):
            dc._silence_and_reset(be)
        self.assertEqual(be.ops, ["silence_sid", "reset"])

    def test_a_failing_silence_does_not_starve_the_reset(self):
        be = self._recorder(failing="silence_sid")
        with self.assertLogs("c64cast.audio.dac_calibration", level="ERROR"):
            dc._silence_and_reset(be)
        self.assertEqual(be.ops, ["write_regs", "reset"])


class RunCalibrateDacBackendLeakTest(unittest.TestCase):
    """cli_commands.run_calibrate_dac: hw_provision.resolve_system() talks to
    the machine to settle `system = "auto"`, so an unreachable/unresponsive
    C64 can raise there — it must not abandon the backend's persistent DMA
    socket on the way out (the U64 DMA service is single-connection and
    blocks new sockets for seconds after an unclean close, so a leaked one
    would break the operator's very next attempt too)."""

    def test_backend_closed_when_resolve_system_raises(self):
        import argparse

        from c64cast.app import cli_commands

        be = SimpleNamespace(close=lambda: closed.append(True), refine_capabilities=lambda: None)
        closed: list[bool] = []
        args = argparse.Namespace(audio_device=None)

        with (
            patch.object(cli_commands, "AUDIO_AVAILABLE", True),
            patch.object(cli_commands, "find_capture_device", return_value=1),
            patch.object(cli_commands, "make_backend", return_value=be),
            patch.object(
                cli_commands.hw_provision,
                "resolve_system",
                side_effect=RuntimeError("machine unreachable"),
            ),
        ):
            with self.assertRaises(RuntimeError):
                cli_commands.run_calibrate_dac(_u64_cfg(), args)
        self.assertEqual(closed, [True], "be.close() must run even though resolve_system raised")


class RunCalibrateDacConnectFailureTest(unittest.TestCase):
    """A backend that cannot be built is a logged exit 4, not a traceback."""

    def test_connect_failures_exit_4(self):
        import argparse

        from c64cast.app import cli_commands
        from c64cast.hw.backend import BackendSetupError
        from c64cast.hw.socket_dma import InvalidPasswordError, SocketDMAError
        from c64cast.hw.teensyrom_dma import TRError

        args = argparse.Namespace(audio_device=None)
        for exc in (
            InvalidPasswordError("bad network password"),
            BackendSetupError("no attached TeensyROM"),
            SocketDMAError("authentication rejected"),
            TRError("no serial port"),
        ):
            with (
                self.subTest(exc=type(exc).__name__),
                patch.object(cli_commands, "AUDIO_AVAILABLE", True),
                patch.object(cli_commands, "find_capture_device", return_value=1),
                patch.object(cli_commands, "make_backend", side_effect=exc),
                patch.object(cli_commands.dac_calibration, "run_calibration") as run,
            ):
                with self.assertLogs("c64cast", level="ERROR") as cm:
                    rc = cli_commands.run_calibrate_dac(_u64_cfg(), args)
                self.assertEqual(rc, 4)
                self.assertIn(str(exc), cm.output[0])
                self.assertIn("--calibrate-dac", cm.output[0])
                run.assert_not_called()

    def test_an_unrelated_value_error_is_not_reported_as_a_connect_failure(self):
        import argparse

        from c64cast.app import cli_commands

        with (
            patch.object(cli_commands, "AUDIO_AVAILABLE", True),
            patch.object(cli_commands, "find_capture_device", return_value=1),
            patch.object(cli_commands, "make_backend", side_effect=ValueError("a defect")),
            self.assertNoLogs("c64cast", level="ERROR"),
            self.assertRaisesRegex(ValueError, "a defect"),
        ):
            cli_commands.run_calibrate_dac(_u64_cfg(), argparse.Namespace(audio_device=None))


class RunCalibrateDacMachineKindTest(unittest.TestCase):
    """Which kind of Ultimate is connected decides how a run is filed, and an
    unprobed Ultimate II+ still claims the U64's multi-SID surface."""

    def _run(self, run_calibration):
        import argparse
        from unittest import mock

        from c64cast.app import cli_commands

        be = mock.Mock()
        with (
            patch.object(cli_commands, "AUDIO_AVAILABLE", True),
            patch.object(cli_commands, "find_capture_device", return_value=1),
            patch.object(cli_commands, "make_backend", return_value=be),
            patch.object(cli_commands.hw_provision, "resolve_system"),
            patch.object(
                cli_commands.dac_calibration, "run_calibration", side_effect=run_calibration
            ),
        ):
            rc = cli_commands.run_calibrate_dac(_u64_cfg(), argparse.Namespace(audio_device=None))
        return rc, be

    def test_the_capabilities_are_refined_before_the_run(self):
        refined_first: list[bool] = []

        def run_calibration(be, cfg, **kwargs):
            refined_first.append(be.refine_capabilities.called)
            return SimpleNamespace(entries={"default": _result(0)}, path=Path("cal.json"))

        rc, be = self._run(run_calibration)
        self.assertEqual((rc, refined_first), (0, [True]))
        be.close.assert_called_once_with()

    def test_no_physical_sid_is_a_logged_exit_3(self):
        def run_calibration(be, cfg, **kwargs):
            raise dc.NoPhysicalSidError("no physical SID answers $D400")

        with self.assertLogs("c64cast", level="ERROR") as cm:
            rc, be = self._run(run_calibration)
        self.assertEqual(rc, 3)
        self.assertIn("no physical SID", cm.output[0])
        be.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
