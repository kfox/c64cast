"""sampler_irq_clock_probe's one-shot test times a sample the channel was
programmed with."""

from __future__ import annotations

import contextlib
import io
import unittest
from unittest.mock import MagicMock, patch

from _fakes import FrozenClock
from test_diag_tools_find_devices_first import _load_tool

from c64cast.audio import sampler
from c64cast.hw.backend import ULTIMATE_PROFILE


class OneShotTest(unittest.TestCase):
    def test_the_channel_is_programmed_before_its_gate(self):
        tool = _load_tool("sampler_irq_clock_probe")
        api = MagicMock(profile=ULTIMATE_PROFILE)
        base = sampler.channel_base(0)
        gated = False

        def write_memory(address: str, data: str) -> None:
            nonlocal gated
            if address == f"{base:04X}" and int(data, 16) & sampler.CTRL_GATE:
                gated = True
                seconds = 0.01
                rate = sampler.actual_rate_for_divider(140, 2.0)
                length = int(seconds * round(rate)) * 2
                api.write_regs.assert_any_call(
                    f"{base + sampler.REG_LENGTH:04X}", *length.to_bytes(3, "big")
                )
                api.write_regs.assert_any_call(f"{base + sampler.REG_RATE:04X}", 0, 140)

        api.write_memory.side_effect = write_memory
        with (
            patch("c64cast.hw.backend.make_backend", return_value=api),
            patch("c64cast.hw.hw_provision.provision_reu"),
            patch("c64cast.hw.hw_provision.provision_sampler"),
            patch("c64cast.hw.hw_provision.restore_sampler"),
            patch.object(tool.d, "rest_readmem", side_effect=lambda *a, **k: bytes([gated])),
            patch.object(
                tool, "time", FrozenClock(0.0, "monotonic", step=0.005, sleep=lambda _s: None)
            ),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            rc = tool._probe("u64://example.invalid", "oneshot", 0.01, 1, 40.0, True)
        self.assertTrue(gated)
        self.assertEqual(rc, 0)
        self.assertIn("median effective REF", out.getvalue())


if __name__ == "__main__":
    unittest.main()
