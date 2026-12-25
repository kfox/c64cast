#!/usr/bin/env python3
"""Probe the REU audio-pump pointer margin on a live U64.

The REU audio path (``[audio].use_reu_pump = true``) free-runs two
pointers around the 8 KB ring at $4000-$5FFF at the same average rate:

* **R** — the NMI DAC *read* pointer, the self-modifying operand at
  $C025 (LO) / $C026 (HI) inside ``NMI_ROUTINE`` (audio.py). Reliable RAM read.
* **W** — the pump *write* pointer (REU->main DMA destination), the dst half
  of the $C200 tracker ($C203/$C204).

Correctness is purely about the *phase* between W and R: both modes lap the
ring once per period, so what matters is the gap. Seeding W half a ring behind
R (REU_PUMP_INITIAL_MARGIN, the echo/overlap fix) should hold the phase near
RING/2 = 4096 and keep the *nearest-lap distance* — min(phase, RING-phase) —
far from 0. A dip toward 0 is a near-lap = the audible echo/overlap.

This is a read-only memory probe (no ears needed): it polls R and W over REST
while c64cast plays, so it coexists with c64cast's DMA socket. It can
launch c64cast itself (``--config``) or attach to an already-running one
(``--attach``).

    scripts/diags/reu_margin_probe.py --config /tmp/reu_audio.toml -t 30
    scripts/diags/reu_margin_probe.py --attach -t 20          # c64cast already up

Writes a per-sample CSV under scripts/diags/out/ and prints a summary.
Resets the machine on exit unless --no-reset / --attach.
"""

from __future__ import annotations

import argparse
import statistics
import subprocess
import time
from pathlib import Path

import _diaglib as d

from c64cast.audio.audio_handlers import (
    NMI_ROUTINE_ADDR,
    REU_AUDIO_SRC_TRACKER_ADDR,
    REU_PUMP_INITIAL_MARGIN,
    RING_BUFFER_ADDR,
    RING_BUFFER_END,
    RING_BUFFER_SIZE,
)

# Read-pointer operand: NMI_ROUTINE offset 5/6 -> LDA $00?? operand = $C025/$C026.
READ_PTR_ADDR = NMI_ROUTINE_ADDR + 5  # $C025 (LO), $C026 (HI)
WRITE_PTR_ADDR = REU_AUDIO_SRC_TRACKER_ADDR + 3  # $C203 (LO), $C204 (HI)


def _in_ring(addr: int) -> bool:
    return RING_BUFFER_ADDR <= addr < RING_BUFFER_END


def _read_pointer(addr: int, url: str) -> int | None:
    raw = d.rest_readmem(addr, 2, url)
    return raw[0] | (raw[1] << 8) if raw and len(raw) == 2 else None


def _read_pointers(url: str) -> tuple[int | None, int | None]:
    """(R, W); W is None until the pump's tracker points into the ring."""
    r = _read_pointer(READ_PTR_ADDR, url)
    w = _read_pointer(WRITE_PTR_ADDR, url)
    return r, w if w is not None and _in_ring(w) else None


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--config", help="c64cast TOML (REU audio pump) to launch")
    g.add_argument(
        "--attach",
        action="store_true",
        help="probe an already-running c64cast (don't launch/reset)",
    )
    ap.add_argument(
        "-t", "--seconds", type=float, default=30.0, help="poll duration after boot (default 30)"
    )
    ap.add_argument("--hz", type=float, default=20.0, help="poll rate (default 20)")
    ap.add_argument(
        "--boot",
        type=float,
        default=7.0,
        help="seconds to wait for c64cast boot+first-PLAY (default 7)",
    )
    ap.add_argument("--label", default="reu_margin")
    ap.add_argument("--url", default=d.U64_URL)
    ap.add_argument(
        "--no-reset", action="store_true", help="leave the machine running (implied by --attach)"
    )
    args = ap.parse_args()

    app: subprocess.Popen[bytes] | None = None
    if args.config:
        cfg = Path(args.config)
        if not cfg.exists():
            ap.error(f"config not found: {cfg}")
        print(f"[run] python -m c64cast --config {cfg}")
        app = d.c64cast_popen(["--config", str(cfg), "--url", args.url])
        print(f"[boot] waiting {args.boot:g}s for boot + first PLAY")
        time.sleep(args.boot)

    period = 1.0 / args.hz
    csv_path = d.stamped(args.label, "csv")
    rows: list[tuple[float, int, int, int, int]] = []  # t, R, W, phase, nearest_lap
    missed = 0

    print(f"[probe] polling R($C025/26) vs W for {args.seconds:g}s @ {args.hz:g}Hz")
    print(
        f"        ring=${RING_BUFFER_ADDR:04X}-${RING_BUFFER_END - 1:04X} "
        f"size={RING_BUFFER_SIZE} target_phase={REU_PUMP_INITIAL_MARGIN}"
    )
    t0 = time.time()
    next_t = t0
    try:
        while time.time() - t0 < args.seconds:
            now = time.time()
            if now < next_t:
                time.sleep(next_t - now)
            next_t += period
            r, w = _read_pointers(args.url)
            if r is None or w is None:
                missed += 1
                continue
            phase = (w - r) % RING_BUFFER_SIZE  # how far W leads R, forward
            nearest = min(phase, RING_BUFFER_SIZE - phase)
            rows.append((round(now - t0, 3), r, w, phase, nearest))
    finally:
        if app is not None:
            app.terminate()
            try:
                app.wait(timeout=5)
            except subprocess.TimeoutExpired:
                app.kill()
        if not args.no_reset and not args.attach:
            code = d.rest_reset(args.url)
            print(f"[reset] machine:reset -> {code}")

    if not rows:
        print(
            f"[FAIL] no valid pointer samples ({missed} missed reads). "
            "Is REU-pump audio actually playing? Is the REU enabled?"
        )
        return 1

    with csv_path.open("w") as f:
        f.write("t_s,R,W,phase,nearest_lap\n")
        for t, r, w, ph, nl in rows:
            f.write(f"{t},{r},{w},{ph},{nl}\n")

    phases = [r[3] for r in rows]
    nearest = [r[4] for r in rows]
    print(f"\n[probe] {len(rows)} samples, {missed} missed")
    print(
        f"  phase (W-R mod ring): min={min(phases)} "
        f"median={int(statistics.median(phases))} max={max(phases)} "
        f"(target ~{REU_PUMP_INITIAL_MARGIN})"
    )
    print(
        f"  nearest-lap distance: min={min(nearest)} "
        f"median={int(statistics.median(nearest))} "
        f"(0 = lapped/echo; higher = safer)"
    )
    danger = sum(1 for n in nearest if n < 512)
    print(f"  near-lap events (<512 B ~64ms): {danger} / {len(rows)}")
    print(f"  csv -> {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
