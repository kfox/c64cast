# Caveats

Surprises, footguns, and design choices that look weird until you know
why. Read this before you spend an evening debugging "it's almost
working, but…". For end-user options see
[the Programmer's Reference Guide](reference/README.md); for the
architecture overview see [architecture.md](architecture.md).

## Audio is intentionally lo-fi (the 4-bit `$D418` DAC)

The SID DAC streaming path writes samples to the SID volume nibble at
$D418 at 12 kHz by default (`[audio] sample_rate`; 10 kHz on a bitmap scene
while a TeensyROM+ locks its DMA slices). The classic path is
4-bit (0-15) — an objectively bad audio format, but the one a real C64
plays back. You *can* raise `sample_rate`, but it isn't the quality lever:
the C64-side NMI period is derived *from* it (it programs the CIA #2 Timer A
latch), so the pitch stays correct, and there's little headroom — rates
past ≈12.9 kHz NTSC (≈12.4 kHz PAL), where the nearest CIA latch drops under the handler's safe period, are rejected at load
(`c64.nmi_rate_safety`). The real depth knob is `[audio] dac_curve`, whose
`"auto"` default lifts the U64's (deterministic emulated) SID to the Mahoney
≈6-7-bit `$D418` technique; `--calibrate-dac` does the same for a physical
SID. Only an uncalibrated physical/unknown chip stays on the classic 4-bit
linear path.

There's no SID filter and no anti-aliasing, but shaping isn't bare: the
`[dsp]` chain — compressor/limiter, a downward expander in place of a hard
noise gate, pre-emphasis, mic AGC — is **ON by default**. `[audio]
noise_gate` and `mic_sensitivity` are the pre-DSP shaping knobs;
`noise_gate` only takes effect when `[dsp] enabled = false`. Hum and hiss are still part
of the aesthetic.

### `--calibrate-dac` mutes nothing for you unless the link can

The measurement records the SID's own output, so the calibration ring has to be
the *only* thing making sound. On an Ultimate connection c64cast arranges that
itself: it routes the socket being measured to `$D400` and forces every other
mixer source — the second socket, both UltiSID cores, the sampler channels — to
`OFF` for the duration, restoring your settings afterwards.

**Over any other link it cannot.** Socket isolation and mixer control both need
the Ultimate's config API, so calibrating over TeensyROM+ (or any future link
without one) measures with whatever else you left audible mixed into the result
— and on a machine with two physical SIDs, that includes a live second chip
idling into the same output. Mute the other sources in the machine's own
settings before you calibrate, and put them back afterwards.

This is worth doing on its own merits; it is *not* what caused the refused
calibrations investigated on a two-SID rig — those turned out to be individual
capture slots glitching, which are now discarded rather than averaged into the
table. If a calibration is still refused, the message says what it saw and where
it saved the capture.

## High-fidelity video audio: the Ultimate Audio FPGA sampler (U64)

On the Ultimate 64 the lo-fi DAC above is **not** the default for *video*
playback. The U64 firmware exposes an "Ultimate Audio" FPGA PCM sampler at
`$DF20-$DFFF` that plays 8/16-bit PCM (up to 48 kHz) **directly out of REU
SDRAM** — the FPGA fetches and converts the samples itself, with **zero**
SID / `$D418` / NMI / CPU / turbo involvement. So it sidesteps every bus-halt
and badline problem the 4-bit DAC fights — the constraints that hold the DAC
path to ≈12.5 kHz and cap digi scenes at 20 fps — and it sounds like an actual
sound card instead of a digi-player.

`[audio].backend` selects it: `"auto"` (default) uses the sampler on a capable
U64 and falls back to the 4-bit DAC otherwise; `"dac"` forces the lo-fi DAC
(the only path on the TeensyROM, which has no FPGA sampler), except beside
a bitmap picture on a U2+, below; `"sampler"` forces
it and warns + falls back to the DAC if it isn't available. `sampler_sample_rate`
(1000..48000) and `sampler_bits` (8 or 16) tune quality; both default to
`"auto"`, the best format the link carries beside video (16-bit 44100 Hz on a
U64, 16-bit 22050 Hz on a U2+, and 16-bit 16000 Hz on a U2+ beside a kawari160
or kawari320 picture). Mic and webcam audio always use the 4-bit DAC.

The sampler's sound comes out of the Ultimate's own audio output. On a U64
that is its audio jack and HDMI. On a U2+ it is **the cartridge's own 3.5 mm
jack, not the C64's audio output**, so with nothing plugged into that jack a
video plays silent; the run warns about this. `[audio].backend = "dac"` plays
through the C64 instead, at 4 bits, with the limits below.

### The 4-bit DAC on an Ultimate II+

The II+'s link carries about 110 small writes a second, against an Ultimate
64's 200, so the audio goes out in 256-byte pieces and takes about 39% of the
link. Each piece stops the C64 for about 400 cycles, longer than the interval
between samples, so the sound is rougher than on an Ultimate 64. Prefer the
sampler, and plug something into the cartridge's jack.

It plays beside `petscii` and `mcm` pictures only. In every other mode
(`hires`, `hires_edges`, `mhires`, `dmcm`, `kawari160`, `kawari320`) a video
plays through the sampler even when `"dac"` is set, and the run warns about it.
Each time the cartridge stops the C64 for a write it can lose part of an
interrupt's return address, and those pictures are copied in by interrupts. On
firmware 3.15a the Kawari picture froze within seconds, `mhires` read phantom
SHIFT and CTRL presses that changed its colors, and `hires` played at three
quarters speed. If the sampler is not available the scene is refused with how
to enable it, and microphone and webcam audio is left out with a warning.

Implementation (`c64cast/audio/sampler.py`): a **streaming REU ring**. Channel 0 is
programmed as an A↔B loop over a region of REU; a host writer thread REUWRITEs
decoded PCM ahead of a *wall-clock-computed* read head and wraps. The FPGA
sample clock is fixed, so the read position is computed (never read back) and
the whole thing is open-loop — no servo, no governor, no NMI. The sample rate
is `[audio].sampler_clock_hz` (6.25 MHz) over the divider plus the few ticks
the FPGA spends on each sample beyond it, which c64cast counts for the connected
machine and the bit depth. The rate lands a constant <0.5 % from the nominal request
(inaudible, and drift-free as long as `sampler_clock_hz` matches the real
clock, because A/V both ride it). Those ticks are measured on the Ultimate 64-II,
the Ultimate 64 Elite, whose figure the first-generation Ultimate 64 shares,
and the Ultimate II+. The Ultimate II+L is unmeasured and plays at the
Ultimate II+'s figure; the FPGA source puts it about 0.3 % slow at 44.1 kHz in
16 bits, which is about a second behind the picture after five minutes. The ring lives in REU SDRAM, so a sampler run also
provisions the REU (16 MB) — which makes bitmap video resolve to
the tear-free REU bank-swap path; the sampler installs no `$0314` IRQ, so the
two coexist with no contention.

Prerequisites on the U64 (auto-provisioned live + restored at teardown when
missing, or set them yourself in F2): **C64 and Cartridge Settings → Map Ultimate
Audio $DF20-DFFF = Enabled**, and **Audio Mixer → Vol Sampler L / Vol Sampler R**
audible (0 dB, not OFF) — plus, on firmware 3.15+, **Audio Mixer → Vol Master**
not OFF, since it scales every source. `c64cast --doctor` reports the sampler's state.

## Forced-DAC bitmap video plays ≈12% slow (tempo compensation)

Force `[audio].backend = "dac"` on a **bitmap** display mode (hires / hires_edges
/ mhires) — or run the always-DAC TeensyROM+ — and, uncorrected, video+audio
play slow: **≈12% at correct pitch** with frames written over host DMA, or
**1–5% and flat by the same amount** with frames staged through the REU. c64cast
corrects both; this is how. The default U64 video path (the off-bus sampler above) and
the char modes (petscii/mcm) are unaffected.

Cause: video is slaved to the audio **drain clock** (`AudioStreamer.
position_seconds` → `VideoScene._clock_s`). In bitmap mode the audio worker
shares the single socket-DMA link with heavy REU bank-swap bitmap writes; the
host-DMA servo reads the ring pointer biased under that load and throttles the
worker ≈12% (`clock/wall` ≈ 0.88 mhires vs ≈1.0 petscii, servo-tuning-
independent). The `$D418` **output** rate stays ≈ `sample_rate` (a pure 1000 Hz
tone reads ≈993 Hz → pitch correct), so it's a **pitch-preserving time stretch**:
the ring under-fills and the NMI re-reads/duplicates samples at the right
per-sample rate. No host-side servo tuning fixes both speed *and* smoothness
(servo on = smooth but slow; open-loop = correct tempo but skips — both
confirmed by ear). With `[audio].use_reu_pump` on, a video's sound goes
through the REU pump instead, which c64cast keeps at the right speed and pitch.

With REU-staged frames the copies instead cost the NMI player single ticks, so
the sound slows and drops in pitch together (a 1000 Hz tone plays at about
952 Hz on an Ultimate 64). There c64cast resamples the sound, which corrects
both. The rest of this section is the host-DMA case.

Fix: because the stretch is pitch-preserving, **pre-compress the content in the
time domain by the inverse factor** so it nets to real time. `[audio].
dac_bitmap_tempo_hires` / `dac_bitmap_tempo_mhires` drive it. Unset (the
default), each resolves to the speed fraction `s` measured for the connected
hardware. With REU-staged frames: **0.962 hires / 0.952 mhires** on an NTSC
Ultimate 64, **0.947 / 0.944** on a PAL one, and **0.98** on a TeensyROM+ whose
writes are not locked to the sample store. With host-DMA frames: **0.89 hires / 0.88 mhires** on a U64-II NTSC and on a TeensyROM
writing unsliced, **1.0** (no compensation) on a TeensyROM+ whose writes are locked to the sample store, **0.97** on one slicing without the lock at the default slice shape, and from a few seconds in the scene follows the `s` it measures (clock/wall) unless the field is set: for the gated bitmap+DAC path,
`AVFileSource` time-compresses the audio pitch-preserving by `1/s` via an
`atempo` filter graph and stamps each rebased video PTS `c` (seconds on the content timeline: the file position, less `start_s` for the initial pass) at `offset + c × s` (`offset` 0 until a retune). The existing
drain-clock A/V sync (which reads ≈`s`) then lands both content streams at real
time, in sync, pitch intact. `clock/wall` telemetry still reads ≈`s` **by design**
(it gauges the drain rate; the compensation makes *content* real-time, not the
drain clock). Set the field to `1.0` to disable. Other platforms (U64+PAL, U2P,
PAL generally) have different `s` — measure per platform with
`scripts/diags/mhires_tempo_clock_ab.py` (with `--tr-slicing` to pick a
TeensyROM+ write mode). This is orthogonal to the
`[audio].pitch_mult_*` NMI-rate knobs (which correct *pitch*, not tempo). See the
`video.py` tempo-compensation note in [architecture.md](architecture.md).

## A TeensyROM+ in an Ultimate needs Bus Operation Mode set to Writes

A TeensyROM+ in the cartridge port of a C64 Ultimate or Ultimate 64 can play
with a constant hiss under the audio until one setting is changed on the
**Ultimate** side. It is not a c64cast knob, and no `[audio]` / `[dsp]` shaping
substitutes for it:

**F2 → Cartridge and ROM Settings → Bus Operation Mode = `Writes`**

The choices are `Quiet` (the firmware default), `Writes`, `Dynamic` and
`Dyn. & Writes`; the last also serves, since it includes writes. Ultimate 64
firmware 3.15 and C64 Ultimate firmware 1.2.1 add a fifth, `Compatibility`, which the firmware also sets up
with writes enabled; `Writes` remains the tested setting. Back out with
<kbd>RUN/STOP</kbd> and save when asked — this one has to persist in the
machine's own settings, because c64cast cannot provision it live the way it does
the REU and the sampler: on this rig the connection is `tr://` to the
TeensyROM+, and c64cast has no link to the Ultimate whose setting it is.

Worth setting whenever a TeensyROM+ shares a machine with an Ultimate, not only
when audio is enabled — the always-DAC `$D418` stream (see the tempo section
above) is where the difference is loudest, not the only thing crossing that port.
Verified on C64 Ultimate firmware 1.1.0.

## Bus Operation Mode = `Writes` also blocks cartridge-port launches

The same setting cuts the other way for a device that *launches* programs from
the cartridge port. An Ultimate II+ sitting in an Ultimate 64's (or C64
Ultimate's) cartridge port cannot start a PRG via its `run_prg` REST runner
or the DMA socket's DMARUN: both load through the firmware's boot cartridge,
which asserts RESET over the cartridge port, and under
`Bus Operation Mode = Writes` the host machine does not honor it. The request
succeeds, nothing errors, and the machine never restarts into the program.

So a cartridge-port U2+ is a *config-read-only* target for c64cast: the REST
config surface and probes all answer, but SID/PRG playback never starts.
Useful for checking configuration and connectivity; any playback behavior has
to be verified with the U2+ in an ordinary C64, where its cartridge-port RESET
works.

## REU-staged video on a TeensyROM+ needs WriteREU firmware and REU emulation on

On a TeensyROM+, `[video].use_reu_staged = auto` stages `hires`/`mhires`
through the REU bank-swap only when two things hold. First, the firmware has to
answer WriteREU (`0x64FA`). Second, REU emulation has to be running: Special IO
set to an REU in the TeensyROM menu. When either is missing, video stays on host
DMA and the log says why. On mhires, staging cuts the video's DMA onto the C64
bus from about 290 KiB/s to about 1 KiB/s. The frames still cross the USB link,
written into the REU instead.

The character modes and the REU audio pump stay on host DMA on a TeensyROM+
regardless. Its REU emulation acts on register writes the C64 makes, never on
ones the host DMAs in, and both of those paths program the registers from the
host.

The firmware also has to keep every REU register write the C64 makes while the
host is talking to it. Teensyduino 1.61.0 masks all interrupts while it queues
a USB transfer, and a C64 write to `$DF02` at that moment is lost. The next
transfer then starts where the previous one ended. A staged mhires color
transfer that starts there runs on into CIA1 and sets its data direction
registers wrong, which the KERNAL reads as SHIFT held down. Firmware that
guards its USB transfers with the interrupt priority mask (BASEPRI) instead,
leaving the PHI2 interrupt running, keeps those writes; use a build that does.

## SID playback uses a C64-side player PRG, not `runners:sidplay`

`WaveformScene` deliberately avoids the U64 firmware's
`POST /v1/runners:sidplay` endpoint: firmware 3.14d hijacks the HDMI
scaler with its own "ULTIMATE C-64 SID PLAYER" UI while that runner is
active, which covers c64cast's oscilloscope visualization. There's no
documented way to suppress the UI.

Instead, `api.run_sid_player()` DMAs the SID payload to its declared
load address + a small hand-encoded 6502 player (plus a SHIFT-driven
re-INIT stub), then runs a matching `10 SYS <player_base>` BASIC stub
over the DMA socket's DMARUN. The player and stub are **relocated per-tune**
by `_choose_player_layout` — the default location is `$C300` (so the
BASIC stub is `SYS 49920`), and it is taken whenever the bundle clears
every `_layout_fits` check. In the order the code applies them, per
block: the `$0820`-`$D000` bounds, audio's `$C000`-`$C2FF` region, the
payload extent, any byte the supplied footprint marks, and then —
once, after both blocks — the player/stub mutual overlap. Fail any one
and the bundle is relocated to free RAM the tune doesn't touch (the
waveform scene passes a footprint and picks the largest hole the tune
never writes; the generic path tries page-aligned just past the
payload and then, if that does not fit, page-aligned just below it,
and raises `ValueError` if neither does), with the SYS argument
rebuilt to match. Note which path is tried first: the largest-hole
preference is a real margin against a write pattern a footprint sample
never reached, but it belongs to the relocation path, and the default
path taken ahead of it has none — see
[sid.md](architecture/sid.md#waveformpy--sidemupy--sid_host_emupy--sid-oscilloscope-scene).

The real 6510 sets the CPU port (`$01`) bank config around each call
(see below), calls INIT once, installs an IRQ that calls PLAY then
chains to kernal `$EA31` (so keyboard scan at `$028D` + cursor-blink
suppression survive), and then spins forever in a tight `JMP *`. The
player intentionally never returns to BASIC: most SID INIT routines
clobber zero-page locations BASIC depends on, so an RTS would land
back in the interpreter with corrupted state and print `?SYNTAX ERROR`
on screen. The kernal IRQ keeps firing regardless, so PLAY runs at the
system rate and `$028D` keeps updating for the keyboard poller. Audio
still comes from the real SID chip.

**Pre-blank before the kick (Ultimate only).** The DMARUN kick soft-resets
the C64, and like any reset it has a reset-latency window during which the
VIC still holds the *outgoing* scene's mode/bank/bitmap — so without a guard,
launching the SID player over a previous hires/mhires scene (another
waveform, or a video/generative bitmap scene) briefly flashes that scene's
leftover bitmap RAM before the kernal reinitializes VIC and `WaveformScene`
re-engages its own bitmap mode. `Ultimate64API._launch_sid_player` blanks the
display (`blank_display()`, DEN off) immediately before DMA'ing the SID
blobs, the same guard `reset()` uses for the same reason. The TeensyROM
backend never does this (see the vector-swap note below): its "kick" doesn't
reset the machine, and turning DEN off there wedges the cycle-clean DMA on
TeensyROM firmware before v0.9.

### Per-call memory banking (`$01`)

The player banks the 6510 CPU port at `$0001` **per call**, matching the
U64's own player: it rests at `$37`, switches to the right bank around
`JSR init`, restores `$37`, then switches again around `JSR play` and
restores `$37` before chaining to the kernal IRQ tail. `_init_bank_for`
and `_play_bank_for` in [api.py](../c64cast/hw/api.py) pick each value
independently (init-bank from the load-end page, play-bank from the
play-addr page):

* **`$37` (default + resting)** — BASIC ROM + KERNAL ROM + I/O all mapped.
  Used for ordinary tunes, including ones that deliberately *read* BASIC
  ROM as a data table (e.g. Galway's Comic Bakery), and is the environment
  tunes assume *between* calls.
* **`$36`** — BASIC ROM banked **out** (`LORAM=0`), KERNAL + I/O kept.
  Used for the call (init and/or play) whose entry point lives **under
  BASIC ROM** (`$A000-$BFFF`). Without it, `JSR init` would execute BASIC
  ROM bytes instead of the tune — e.g. Matt Gray's Hyperion 2 (load/init
  `$AE2A`) lands on the ROM's SYNTAX-error stub at `$AF08` and prints
  `?SYNTAX ERROR IN 10` (the `SYS` line), with no music. KERNAL stays
  mapped so the `$EA31` IRQ chain still works.

Banking per call, rather than once, is what makes this work across the
corpus. The two simpler schemes each break a real tune:

* An *unconditional* `$36` breaks Comic Bakery and Last Ninja 2, which
  read BASIC ROM as data.
* A *per-tune-but-permanent* `$36` — set once at INIT, never restored —
  crashes tunes like Election ≈24 s in, because they assume the `$37`
  resting environment between PLAY calls.

Nor can the choice be made once per tune offline: a tune with data under
ROM and entry points in RAM needs both banks, and which one it needs is
not decidable from the header. The re-INIT stub (SHIFT subtune cycling)
carries the same per-call banking.

Known limitations:

* **PSID only.** RSIDs expect their own raster IRQ and don't cooperate
  with kernal chaining — they're refused with a clear error.
* **`load_addr` must be ≥ `$0820`.** The BASIC SYS stub occupies
  `$0801-$0811`; SIDs that load any lower are refused (the threshold
  is rounded up to `$0820` for safety margin).
* **`play_addr` must be non-zero.** Tunes whose INIT installs their own
  IRQ instead of exposing a PLAY entrypoint are refused.
* **No code/data under KERNAL ROM (`$E000-$FFFF`).** The player keeps
  KERNAL mapped to chain its `$EA31` IRQ tail, so it can't bank KERNAL
  out to expose RAM there — such tunes are refused. (Tunes under *BASIC*
  ROM at `$A000-$BFFF` **are** supported; see "Per-call memory banking"
  above.)

`WaveformScene`'s oscilloscope can't read SID register state back from
the U64 — the FPGA SID is faithful to real hardware, so `$D400-$D418`
is write-only and reads return open-bus zeros. The Socket DMA protocol
has no general-memory-read opcode either. So
[sid_host_emu.py](../c64cast/sid/sid_host_emu.py) runs the same SID file
in parallel on a host-side [py65](https://github.com/mnaberez/py65)
6502 emulator, trapping writes to `$D400-$D418` into a 25-byte shadow
that the render thread consumes. Audio still comes from the real SID
on the U64; the host emulator's audio (if any — most SID PLAYs only
write `$D4xx`) is discarded. The host emulator ticks PLAY at the
tune's PLAY rate and derives its tick count from wall-clock time since
audio started, so the two do not drift. The PSID validation above is
shared, so if `run_sid_player` refuses a tune, `SidHostEmu` refuses
the same tune with the same error.

The player MC defaults to `$C300` because `$C000-$C2FF` is taken: `big_text`'s
raster handler and shadows at `$C000-$C01F`, then
[audio_handlers.py](../c64cast/audio/audio_handlers.py)'s NMI DAC at `$C020`,
REU pump at `$C100` and REU mic tracker at `$C200`; the relocation picker refuses any layout that would
overlap that region. `WaveformScene.setup()` calls `audio.stop()` before
SID setup so the NMI handler is silent during playback, but the bytes
remain installed for any later scene that re-arms audio.

### Multi-SID (2SID/3SID) tunes: split scope, best-effort U64 audio

A multi-SID PSID writes to extra SID chips at fixed `$Dxxx` addresses
declared in its v3/v4 header (`secondSIDAddress` `$7A`, `thirdSIDAddress`
`$7B`; each byte `b` → base `$D000 | b<<4`), or in the longer list of an
unofficial websid header (version `$4E`, up to eight SIDs). `WaveformScene` auto-detects the
count (`sid_host_emu.detect_sid_addresses`, with an `_<N>SID.sid` filename
fallback when the header understates it) and shows a **split scope** — one
side-by-side window per chip in each voice row. The single host `SidHostEmu`
shadows every chip's register bank (the one 6502 already writes them all), so
the display is always correct regardless of hardware.

**Audio is best-effort on the U64 and unavailable elsewhere.** The tune's
writes only make sound where the U64 has a SID mapped to that exact address,
so `_apply_sid_hw_config` maps the U64's UltiSID cores (and sockets) to the
tune's own addresses before the player's INIT runs
([asid_sidmap.plan_sid_map_for_addresses](../c64cast/sid/asid_sidmap.py)). The
firmware exposes ≤2 sockets (`$D400`/`$D420`) + 2 UltiSID cores sharing one
range split (`1/2` → `$40`-aligned, `1/4` → `$80`-aligned; stride `$20`), so
consecutive layouts (`$D400/$D420/$D440`) and two-page layouts
(`$D400`+`$D500`) realize exactly; a scattered set needing three core windows
(`$D400`+`$DE00`+`$DF00`) can't, and falls back to the canonical
`plan_sid_map` layout (some chips silent — the scope stays correct). The prior
config is snapshotted and restored on teardown ([sid_hw_config.py](../c64cast/sid/sid_hw_config.py)).
Backends without a SID config API (TeensyROM) skip this: every chip's scope
still renders, and on a stock machine only `$D400` is audible. **A C64 with an
internal dual-SID mod is the exception** — an ARM2SID, SIDFX or DualSID answers
at a second address (commonly `$D420`/`$D500`) in the machine's own hardware, so
a multi-SID tune plays on both chips with no routing at all: the tune writes to
both addresses and the chips are already there. Nothing on such a link can
detect that, so `[hardware].host_sid_chips` declares it and the resolved-audio
line reports per chip; undeclared, c64cast assumes the single-chip case.
Single-SID tunes never touch the
config (one window, byte-identical to before). Verified on U64-II hardware:
`Enchanted_Forest_3SID.sid` → 3 windows, all 9 voices audible as each chip
enters.

### SID Player Autoconfig: chip model matching, not just addressing

Multi-SID address routing (above) only guarantees a chip is *audible*
somewhere — it says nothing about whether that chip *sounds like* what the
tune expects. A `.sid` file's PSID header can separately declare which chip
model (6581/8580) each voice was composed for
(`sid_host_emu.SidHeader.sid_models`); without checking it, c64cast just
plays the tune on whatever chip currently answers its address, silently
wrong-sounding when that chip's model doesn't match. `--sid-model` /
`[ultimate64].sid_model` (`"auto"` by default) ports the 1541ultimate
firmware's own "SID Player Autoconfig" into c64cast's playback path: before
`run_sid_player`, `sid_autoconfig.apply_sid_autoconfig` compares the header's
per-chip requirement against what's actually socketed
(`sid_hw_config.detect_socket_models`) and, if they don't match, swaps to the
other physical socket if it has the right chip, else falls back to an
UltiSID FPGA core set to a fixed representative filter curve (`"6581"` /
`"8580 Lo"`).

On an **Ultimate II+** the same setting drives a much shorter path
(`emusid_mixer.apply_emusid_model`): that machine has no sockets and no cores
to fall back to, so each emulated SID snooping a tune chip is simply set to
the requested model — `Filter Curve` and `Combined Waveforms` together, since
a side split between the two emulates neither chip. Nothing is displaced and
nothing can fail for want of matching hardware. The host C64's own SID is the
exception, below.

**Real-hardware limitation inherited from firmware: a genuinely fixed
physical 6581 or 8580 chip cannot be reconfigured to the other model.**
Autoconfig can only *route around* a mismatched chip — swap which socket
answers the address, or fall back to the emulated UltiSID core — it can
never transmute the chip itself. A system with two physical sockets and both
populated with the same model (e.g. two 6581s, as measured on the dev U64
used to build this feature) can never satisfy an 8580-tagged tune from a
socket; it always falls back to UltiSID for that case, same as a
single-socket or bare-UltiSID board would. `--sid-model off` disables header
inspection entirely (matches firmware's `CFG_PLAYER_AUTOCONFIG` disabled
state); an explicit `--sid-model 6581`/`8580` forces that model for every
chip in the tune, ignoring what the header says.

The same limitation bounds the U2+ path from the other side. Model matching
there is total *on the emulations* and impossible on the **host C64's own
SID**, which plays the tune in parallel on the machine's own audio output. So
a mismatched tune on a U2+ resolves to matched emulations plus one unmatched
physical chip, and the resolved-audio line reports both routes rather than
declaring the tune matched.

**Verifying U2+ emu-SID audio by ear requires the cartridge's own output.**
The two routes leave the setup on different cables: the emulated SIDs are
audible only on the **Ultimate II+'s green audio jack**, while the C64's AV
output (a 1702, or RF to a television) carries the machine's **real, internal**
SID. A model change that is confirmed at the config level therefore sounds like
*nothing happened* through the monitor — you are listening to the one chip no
setting can touch. Observed during this feature's hardware verification: an
8580-tagged tune still sounded thin and scratchy on the 1702 after the
emulation had been correctly set to 8580, and sounded as authored on headphones
into the green jack. The U64 has no such split — it is the Commodore, and its
own output carries the chips it configures.

**The host chip's model can only ever be declared, never read.** Nothing in
the machine reports it, so `[hardware].host_sid_model` defaults to the
NTSC=6581 / PAL=8580 convention and **warns once per run** that it is guessing,
because every model verdict on that route rests on the guess. The convention is
frequently wrong (NTSC machines carrying an 8580 are common). Setting the field
to `"6581"`/`"8580"` states it as fact and silences the warning; `"unknown"`
opts out of host-chip verdicts entirely. A machine with an internal dual-SID
mod is declared per chip with `[hardware].host_sid_chips` instead, which
supersedes the single-valued field and its guess.

**The two outputs never mix inside the device, and each is complete.** Internal
SID audio is not routed through the expansion port, so the green jack carries
only what the Ultimate itself generates (emulated stereo SID, Ultimate Audio
sampler, tape, drive sounds — selectable in its config menu) and the AV output
carries only the machine's own chips. They are two independent renderings of
the same tune, not one signal reaching you twice. Pick the one you mean to
listen to; there is nothing to balance between them.

**The U2+'s snoop cannot tell an I/O write from a write to the RAM below it.**
The emulated SIDs take CPU writes off the cartridge port, which carries no
signal distinguishing an access to `$D400-$D7FF` from one to the RAM
underneath. A tune whose payload or working buffers live in that RAM therefore
sprays clicks, pops and stray notes into the emulated SIDs — on the Ultimate's
audio output only; the C64's own output is fed by real chips that decode
properly. `run_sid_player` warns when a tune's *payload* lands there (a
warning, never a refusal: the tune plays correctly and only one listening path
is affected), but a tune that merely uses that RAM at run time cannot be
detected from the header. This also inverts the usual fidelity argument on a
dual-SID machine: for the second chip, the machine's own output is the more
faithful path, not the emulated one.

### ASID buffered ring player (cycle-accurate multispeed)

`AsidScene`'s default *coalesced* path folds incoming ASID register frames into
per-chip shadows and flushes one `$D400-$D418` block write per chip at ≤60 Hz
(host socket DMA). That's fine for single-speed tunes but **drops intermediate
frames** on multispeed content (`0x31` up to 16×, or a small `frame_delta_us`
pushes frames far faster than 60 Hz): arpeggios, fast vibrato, and
gate-off→gate-on hard restarts get mangled, and every flush is a bus-halting,
wall-clock-jittered burst.

The *buffered* path (`asid_buffered_player`, default `auto`) fixes this on the
U64 by moving frame consumption onto the C64. The host serializes each frame
into a fixed-size slot and REUWRITEs it (bus-clean) into a REU ring ahead of a
**computed** read head; a 6502 player fired by CIA #1 Timer A at the ASID
cadence plays the slots due and applies the writes honoring the `0x30`
write-order + inter-write waits — no frames dropped, decoupled from host jitter.
It is the open-loop producer-ahead-of-read-head pattern the FPGA sampler uses
(the C64 crystal is exact, so no servo and **no C64→host reads during
playback** — it obeys the "don't rapid-poll the U64 during capture" rule) with
an IRQ ring consumer modeled on the REU audio pump. `AsidScene` runs no `$D418`
DAC, so the whole `$C000` page and the REU are free for it. See
[asid_player.py](../c64cast/sid/asid_player.py).

It needs a bus-clean `reu_write` (`profile.supports_reu`): an Ultimate, or a
TeensyROM+ whose firmware answers WriteREU with REU emulation running.
The ring must fit too: an Ultimate's REU needs 4 MB or more.
`auto` engages it where such an REU exists and stays coalesced otherwise; `on`
forces it (warns + falls back without one); `off` always coalesces. A
backend without one keeps the coalesced path unchanged (and its display is
never blanked). A buffered run folds the ASID ring into the REU auto-provisioner
(`hw_provision.wants_reu`), so the REU is enabled + sized like the sampler's.

**v1 limitations (documented, not over-engineered):**

* **Frame-fit ceiling.** The handler's per-frame cost (per-op overhead + `0x30`
  waits, summed across all chips) must fit the frame period, and an overrun does
  not queue politely — another frame is due before the handler finishes one, so
  the 6510 spends its time in the ASID IRQ, the sound falls behind, and the
  kernal tail (jiffy clock, `SCNKEY`) runs only once every eight frames. The wire-supplied half
  of that cost is **bounded**: a `0x30` recipe caps at 28 pairs with each
  register named once (so one chip's frame can never serialize past
  `MAX_OPS_PER_CHIP`, and a slot that still has to truncate logs it), and the
  recipe's inter-write waits are scaled down to fit the consume period before
  the slot is packed, with a one-time warning. What remains is the op cost
  itself: a dense 8-SID frame at a high multispeed can outrun the period with
  every wait already at zero. Realistic content fits — it's how the tune runs
  natively — and the register writes are never dropped to make it fit, because
  a mangled tune is worse than a slow kernal chain teardown undoes anyway.
* **Consume rate is clamped to ~15-1000 Hz.** The ceiling is 16× the video rate
  (all the `0x31` speed multiplier can express); the floor is the slowest
  cadence a 16-bit CIA latch can realize. A host asking for more gets the bound
  and a warning, because `cia1_latch_for_rate` clamps the latch rather than the
  rate — an unclamped `frame_delta_us = 1` became the fastest timer the CIA can
  run, which the 6510 cannot service and the host cannot feed.
* **Coarse cycle delay.** The on-C64 busy-wait approximates each `0x30`
  `wait_cycles` within a few cycles (≈`DELAY_CYCLES_PER_UNIT` per unit) — far
  better than dropped/instant, a refinement target if it ever matters audibly.
* **Frame grouping** assumes chip 0 (`0x4E`) is written every frame in
  multi-SID (the emit boundary); single-SID is unaffected. Costs one frame of
  constant latency.
* **Real-time cadence, open-loop lead.** The ASID host feeds frames in real time
  at exactly the consume cadence, so the ring's write-ahead lead can never *grow*
  past the startup prebuffer (unlike the FPGA sampler, whose demuxer races ahead
  of real time). The prebuffer is therefore seeded to the full lead for maximum
  jitter cushion; a genuine producer stall pads a **hold** (the SID holds its
  last state — graceful, no echo). Two consequences learned on hardware: the
  player **arms lazily** — the read-head clock + `$0314` swap wait for the
  prebuffer, or the read head runs away before the host starts streaming and
  every real frame lands in an already-consumed slot; and a `0x31` speed message
  is honored **before** arming, or the player would arm at the wrong (initial
  video-rate) cadence and decimate the tune to that rate. HW-verified on the
  U64-II: at 2× multispeed the buffered audio modulates at exactly 2× the
  coalesced path's rate (spectral-flux measured).

### TeensyROM: pure-DMA `$0314` vector-swap launch (no `run_prg`)

The host-side orchestration above (parse / layout / build / divider
auto-tune / subtune re-INIT) is backend-agnostic and shared via
`_SidPlayerMixin` in [api.py](../c64cast/hw/api.py); only the **kick** —
how control reaches the player — differs per backend, behind the abstract
`_launch_sid_player`. The Ultimate runs the `SYS` stub over DMARUN
(a synchronous soft reset that preserves RAM, then RUNs). The TeensyROM
has no synchronous run-PRG: `LaunchFile` resets the C64 and boots
**asynchronously**, and its timing-sensitive fast-LOAD is corrupted by the
badline-gated DMA reads of a concurrent `$028D` keyboard poll (and the
scope's bitmap bring-up raced the still-completing boot). Working around
the boot meant a fixed boot settle, a bus-silent launch lock, a `$C000`
trampoline + pre-uploaded `SYS` stub, and a verify-during-boot read — a
pile of fragile boot-race hacks.

So the TR doesn't boot at all. After cycle-clean bring-up the C64 runs the
IRQ-enabled BASIC clear-loop with the **stock kernal IRQ chaining through
`$0314`**, so the player is started exactly like a subtune cue
(`cue_song_reinit`): DMA the payload + player MC + re-INIT stub, then
atomically DMA-swap `$0314/$0315` to the re-INIT stub. The next kernal IRQ
runs the stub once — `JSR init` (banking `$01` per-call), restore `$D418`,
install `$0314` → the player's PLAY handler, `JMP $EA31` — and every
subsequent IRQ runs PLAY. The clear-loop the IRQ returns to keeps looping
harmlessly underneath; the player MC's own `SEI…JMP *` entry is never used
on this path, only its PLAY-handler tail. **No reset, no boot, no fast-LOAD
window to corrupt** — the whole class of boot-race workarounds is deleted,
and the display the caller set up survives the launch.

That last property is what makes the oscilloscope correct: a SID scene's
job is to show the waveforms *during* playback, not just play a tune. So
`run_sid_player(defer_audio=True)` loads the player **silent** (no `$0314`
swap yet); `WaveformScene` paints the hires scope (`_setup_hires`); then
`begin_sid_audio()` fires the `$0314` swap that actually starts INIT/PLAY —
the scope is on screen before the first note. (On the Ultimate, the DMARUN kick
re-inits VIC to text mode, so the bitmap is asserted *after* the player as
it always was, and `begin_sid_audio()` is a no-op there — the gap is one
frame.) The scene anchors its host-emu scope clock to `sid_audio_start_time()`,
which each backend records at the instant audio actually started.

The vector-swap launch requires the IRQ-enabled idle, so it's gated on
`profile.supports_read` (cycle-clean fw v0.7.2.5+ — ReadC64Mem and the
cycle-clean DMA shipped together). On older firmware the spin-stub idle
masks IRQs, so the swap would never fire — `run_sid_player` raises
`BackendCapabilityError` rather than play silently. (The TR also has no
REUWRITE opcode, so [session.py](../c64cast/app/session.py) coerces any `use_reu_pump`
/ explicit `use_reu_staged = true` opt-in off on a no-REU backend, routing
audio through the host-DMA NMI DAC and video through host-DMA; `--doctor`
reports the same.)

## Flicker blending flashes at 25/30 Hz, and cameras can't see it

`[color].flicker_tolerance` makes the `hires` and `mhires` modes hold two screen pages and
alternate them at the VIC field rate, so the eye fuses each cell's pair of
hardware colors into a shade the machine cannot draw. It is `"off"` by default,
and there are two reasons worth reading before turning it on.

It needs a RAM Expansion Unit that can hold the frames, which c64cast turns on
for the run on an Ultimate 64. Without one, or with `[video].use_reu_staged =
false`, the scene plays unblended and the log says so. The on-C64 menu's panel
cannot be drawn over REU-staged pictures, so <kbd>SPACE</kbd> pauses a blended
one instead of opening it.

In mhires only two of a cell's four colors can blend — the two the screen byte
carries. The third lives in color RAM at `$D800`, which both fields read from
the one copy, and the background is a single register; both stay real colors.
It still pays better there than in hires, and on photographs rather than only
on gradients, because four colors across a 4-pixel-wide cell leave spatial
dither much less room to work with.

**It is a flashing image.** Each color is shown every other field, so a blended
region alternates at **25 Hz on PAL and 30 Hz on NTSC** — inside the frequency
band recognized as a photosensitive-seizure risk (ITU-R BT.1702). What makes
alternation hazardous is luminance modulation depth, which is exactly the same
quantity that decides whether a pair reads as a *color* or as *flicker*. So
`[color].flicker_max_luma_delta` is a safety control and nothing else: at the
0.075 default only ~21 of the 120 possible pairs clear it.

**It warns rather than refuses.** Past 0.10 it says pairs are starting to read
as luminance flicker; past 0.12 it warns again, that being where modulation
depth approaches the 20%-of-peak-white flash criterion the guidance is written
around — and then proceeds either way. It clamped at 0.12 in an earlier build,
which put a computed threshold above pairs a person had looked at and accepted;
on the VIC-II rendering that withheld five of the eight pairs scored as fusing
cleanly. Going past 0.12 is a deliberate decision to show a flashing image at a
depth the guidance cautions against, so don't do it for anything an audience
will see. NTSC's 30 Hz fuses noticeably better than PAL's 25 Hz.

**A lower cap is not less flicker.** Brightness distance turned out to be a poor
predictor of whether a pair actually fuses — scored by eye over every admitted
pair it correlates at r=+0.26, and the pair with the *smallest possible*
separation visibly flickers while one near the top of the range reads as almost
nothing. Nothing else computed from the two colors did better; a red-orange
"warmth" axis, fitted to an earlier run, reached r=+0.32 and was removed when a
blind sitting showed it excluding five of the eight steadiest pairs.

So the knob that buys steadiness is `[color].flicker_tolerance`, and it is not a
metric at all — every pair the safety cap allows was scored by eye, blind, and
the setting picks how far down that scale to go. `"clean"` takes only the pairs
that fused, `"subtle"` adds mildly unsteady ones, and `"visible"` takes pairs
that are *meant* to be seen flickering — an effect you chose, not a palette
upgrade, and not for an audience. Pairs scored worse than that are recorded but
offered by no setting: they reconstruct no better than `"visible"` does, so
there is nothing to trade the flicker for.

Expect a smaller widened palette than the raw pair count suggests: of the 33
pairs the hard cap admits on an Ultimate 64, only 8 read as fused — 24 effective
colors at `"clean"`, and 21 of those at the default luma cap, since three of the
eight need it raised toward 0.12. The scoring was done on an Ultimate 64, so
pairs another `host_palette` brings under the cap but that sitting never judged
are excluded rather than guessed at.

**It does not survive being filmed.** A capture card records individual fields,
so it captures the flicker rather than the fusion — a 30 fps capture of a
50/60 Hz alternating display samples one page, or beats between them, and looks
far worse than the plain palette would. This is not hypothetical: it is why the
technique's best-known use, Dragon Breed's dragon, looks broken in 30 fps
longplays and correct in 50 fps ones. If your output is a capture card, this
feature costs you quality rather than adding it.

c64cast's own `[preview]` window and `[recording]` MP4 are the exception, and for
once they are *more* faithful than a camera: they reconstruct from the outbound
write stream rather than filming the screen, so they fuse the two pages
arithmetically and show the blended color with no flicker at all. Use those to
judge the result, not a capture of the HDMI output.

Because of the second point, this also can't be checked the usual way with the
`hw-visual-verify` skill. Capture at 60 fps and average consecutive frame pairs
offline, then compare against the preview's render.

**Two frames at once, on the Ultimate II+ and the TeensyROM+.** The host-DMA
`double_buffer` writes each frame into the VIC bank off screen and lets the C64
flip to it at the next safe vblank. Flicker blending does not use it. On an Ultimate 64 the C64
reports each flip back over the DMA link, and the next frame waits for it. The
other machines cannot report one, so a frame that starts before the flip is
written into the picture on screen, showing the frames before and after it
together with a jagged seam. Measured on an Ultimate 64 without the report, that
was at most 1 frame in about 940.

## Preview window fidelity + limits

`[preview] enabled = true` opens a desktop window mirroring the C64. It is a
*reconstruction*, not a capture: [`framebuffer.py`](../c64cast/video/framebuffer.py)
shadows the memory writes c64cast sends and re-renders them host-side. What
that costs you:

* **Only the modes c64cast draws** — standard text, MCM text, hires bitmap,
  multicolor bitmap. Sprites, raster splits, and anything a running C64
  program draws for itself aren't modeled.
* **Launcher scenes show nothing.** A `.prg`/`.crt` renders on the C64 with no
  host-side pixel writes at all, so the window (and the recording) stay blank.
* **Kawari scenes show nothing.** `kawari160` and `kawari320` draw into the
  VIC-II Kawari's own video memory, which the mirror does not model.
* **It shows a frame once the C64 has been told about it**, not once the VIC has
  drawn it. A page flip and an REU copy both finish on the C64, in an IRQ the
  host cannot see, so the window leads the monitor by up to a few fields.
* **Text needs a real CHARGEN dump** — see below.
* **It is not visual verification.** Proving what the VIC actually put on
  HDMI needs a capture device (the `hw-visual-verify` skill), not this.

Two mechanical constraints, both from cv2's HighGUI:

* **The window lives on the main thread.** Desktop windows may only be created
  and serviced from the process's main thread — a hard Cocoa requirement on
  macOS, where an off-thread `namedWindow` raises "Unknown C++ exception from
  OpenCV code" out of the first call. Playlists all run on worker threads, so
  `session._pump_previews_until_done` pumps the window from the parked main
  thread. (This is why the window is *not* a background thread like the
  recorder: the pre-cv2 pygame implementation was threaded, and therefore
  never actually worked on macOS.)
* **A headless opencv build has no GUI.** `namedWindow` then throws; the
  window logs an error, disables itself, and the session runs on.

Closing the window is not a stop signal — playback continues headless, and
the run stays stoppable: the join it falls through to polls, so Ctrl+C and
SIGTERM still reach their handler (see `session.join_bounded`).

## Char ROM substitution

The C64 character ROM supplies every glyph c64cast draws as C64 text —
the text overlays on bitmap modes, `big_text`, the on-C64 menu, the
oscilloscope's labels, and the preview + recording renderers, which turn
screen-code bytes back into 8×8 pixel cells.

c64cast reads it off your own machine on the first run and caches it at
`~/.local/share/c64cast/roms/chargen.bin` (see
[the reference guide](reference/06-under-the-hood.md#the-character-rom),
and `--dump-char-rom` /
`--install-char-rom`). Until that has happened — or on a backend that
can't run the dump stub — `framebuffer.py` falls back to a built-in
**8×8 ASCII font**: text stays readable, but it is not the C64 font, and
PETSCII line-art and shaded blocks are approximations at best. That
fallback is what "the scroller looks blocky/wrong" means in practice.

Set `[preview] charset_path` (or an overlay's `charset_path`) to force a
specific file; leave it unset to use whatever c64cast resolved.

## Ultimate 64 firmware version

This project is developed against U64 firmware 3.x. The test Ultimate 64-II
runs 3.15a (`GET /v1/info` → `firmware_version 3.15a`, `fpga_version 125`,
`core_version 1.50`), after 3.14d and 3.14e. The Programmer's Reference's
["What Each Firmware Can Do"](reference/06-under-the-hood.md#what-each-firmware-can-do)
has the features c64cast probes the firmware for at runtime, and what it does
on a machine that does not answer.
Two transports are in play:

* **Socket DMA (TCP port 64)** carries every memory write — opcode
  `0xFF06 DMAWRITE`. Needs two toggles, in two different menus: F2 →
  Network Settings → Ultimate DMA Service → Enabled, *and* F2 → Memory
  Configuration → Command Interface → Enabled. The second gates command
  dispatch even when the listening socket is open, so with it off the
  connection succeeds and the first IDENTIFY never comes back; the CLI
  names both toggles in the error either way. The same unanswered IDENTIFY
  is what a second client sees while another one holds the service (a
  second c64cast, or a `--serve` daemon running a show), so the error names
  that cause first.
* **REST** carries the operations that have no DMA equivalent:
  * `GET /v1/machine:readmem` — keyboard poller, waveform scene,
    U64-ping overlay
  * `PUT /v1/machine:reset` — between scenes
  * `PUT /v1/machine:reboot` — in place of the reset after a `.crt`
    cartridge, which a reset would start again
  * `POST /v1/runners:run_crt` — a `launcher` scene's `.crt` cartridge
  * `GET /` — startup reachability probe

Older firmware may rename or omit endpoints; newer firmware sometimes
tightens parameter validation. If a previously-working setup starts
500ing, run `--skip-probe` to bypass the reachability check and watch
the REST traffic (`-vv` logs a line per HTTP request).

What you will *not* see there is the polling: the Commodore-key poll reads
`$028D` ten times a second for the whole run bar launcher scenes, the launcher
scene's idle detector reads at the same rate while it plays, and the host-DMA
audio servo reads the ring pointer once per chunk (≈12/s). Those are held out
of `-vv` because they are unconditional and say nothing about the request you
are chasing; `-vvv` includes them, which is what to reach for when the poll
itself is the suspect.

`AudioStreamer` **shares** the render path's `Ultimate64API` instance
rather than opening its own. The U64 DMA service is single-connection
only: a second concurrent TCP accept on port 64 succeeds, but its
IDENTIFY round-trip gets no reply while the first connection is open.
On firmware before 3.15 the first connection was observed to block new
ones for a few seconds after it closed; on 3.15a a new connection after
a clean close is served at once (about 7 ms including IDENTIFY).
Firmware 3.15 and 3.15a, and C64 Ultimate 1.2.1, also close a DMA
connection that has sent nothing for one second; 3.16 keeps it open, so an
idle c64cast holds the service until its show ends. `SocketDMAClient` checks for that close before every
command and reopens the connection first, so the write is not lost
(c64cast#520; details in
[hardware-io.md](architecture/hardware-io.md#apipy--ultimate64api--socket_dmapy--socketdmaclient)).
Sharing the API instance is safe because `SocketDMAClient` serializes
every command on the wire via an internal lock. The combined rate reaches
the ≈200/sec DMA ceiling on a heavy scene, though. A 30 fps
video in host-DMA `mhires` on an Ultimate 64 at 3.15a sent 185–206
commands a second: 116–123 render writes, 30–47 page-flip commit polls
(`read_debug_register`) and 39–41 sampler REU writes; with
`[audio].backend = "dac"` the audio drip's writes replaced the sampler's
and the total ran 188–200. The same video staged through the REU, with
flicker blending on, sent 161–164. The playlist heartbeat's `writes=`
counts render and DAC writes only, not the REU writes or the polls.

## Writes go over Socket DMA, not REST

Every memory write goes over the **Ultimate DMA Service** on TCP port
64 — a persistent socket protocol, opcode `0xFF06`. There is no client
write queue to tune: the TCP send buffer is the queue.

REST is used only for the operations that have no DMA equivalent (see
the firmware section above): `readmem`, `reset`, `run_crt`, the startup
probe. Those are low-rate and one-shot.

Measured on U64 Elite II + firmware 3.x + wired LAN:

| Transport  | Per-write latency (avg / p50 / p95) | Sustained writes/sec |
|------------|-------------------------------------|----------------------|
| REST       | 14.0 ms / 14.8 ms / 19.9 ms         | ≈71/s                |
| Socket DMA | 5.3 ms / 5.0 ms / 6.8 ms            | ≈200/s               |

The persistent socket is what removes the per-write TCP handshake. The
DMA service is single-connection only ([socket_dma.cc](https://github.com/GideonZ/1541ultimate/blob/master/software/network/socket_dma.cc)
accepts one connection at a time), so video and audio paths share a
single `Ultimate64API` instance and let `SocketDMAClient`'s per-command
mutex serialize them on the wire. `Ultimate64API.flush()` is
implemented as a trailing IDENTIFY round-trip — when it returns, every
prior DMA command on the socket has been drained by the server.

### Why REST can't carry writes

Two firmware-level properties of the U64's REST server cap it at
**≈50-70 writes/sec sustained**, no matter how many client threads are
thrown at it. Both measured against U64 Elite II on firmware 3.x over
wired LAN in 2026-05; re-measure if a firmware release claims keep-alive
or throughput improvements.

* **Every response includes `Connection: close`.** The server refuses
  HTTP keep-alive, even when explicitly asked via a request header.
  This means `requests.Session` cannot pool connections — every PUT /
  POST pays a fresh TCP handshake. The measured floor is **≈14 ms per
  request sequential** (p50 14.8 ms, max 20 ms over 50 samples), of
  which most is TCP setup, not actual write processing.
* **The server serializes concurrent requests internally.** Running
  N=8 parallel writers over the same `requests.Session` produces
  effective throughput of 65 writes/s — slightly *worse* than the
  sequential rate of 71/s, because the requests just queue at the
  server with extra TCP-setup overhead. Per-request latency under
  concurrency scales linearly with worker count (8 workers → ≈115 ms
  per request), which is the signature of a single-threaded server
  draining a FIFO.

Under real workload (audio NMI firing, VIC raster IRQs, GIL pressure)
the sequential floor rises from 14 ms to ≈20 ms per request, putting the
sustainable rate at the lower end of that range. Parallelizing the
writer cannot lift it either: a single-threaded server draining a FIFO
turns extra workers into extra TCP setup, which is what the N=8
measurement above shows.

**Design rules, which DMA raises the ceiling on but does not retire**:

* **Reducing write *count* is the only real lever.** `write_regs`
  coalesces N contiguous register writes into one PUT; use it
  liberally. `write_region` skips writes when the buffer is unchanged
  vs. the per-region cache; this is why static char-mode scenes are
  cheap (most frames write nothing). Any new code path that issues
  N small writes per frame should be a yellow flag.

  The reason count is the lever, measured: **payload is free below
  ~2.1 KB**. A write of 8 bytes and a write of 2 KB both cost ~5.2 ms,
  and only past that knee does cost start rising (~1.85 µs/byte). So
  splitting one write into two doubles its price no matter how few bytes
  each carries, while widening a write to cover a clean gap is free.
  That is the whole basis of `write_region`'s chunking decision — see
  [the cost model in the architecture notes](architecture/hardware-io.md#the-chunking-decision-is-per-link-because-the-two-links-are-opposites),
  and re-measure with `scripts/diags/link_cost_model.py`. **It is a
  per-link fact, not a general one**: the TeensyROM+ charges ~0.29 ms
  per write and is otherwise all payload, so there bytes are the lever.
* **A scene targeting >30 fps with ≥2 writes/frame will saturate the
  pipe.** big_text at 50 fps with 1 write/frame is the canonical
  example — it produces exactly 50 writes/s, so on REST every frame's
  enqueue blocks on the previous frame's request. The mitigation is to
  cap such a scene at `target_fps = 30`, or redesign so per-frame state
  lives in U64 RAM and is consumed by a raster IRQ, leaving Python to
  write only when something macro-level changes.
* **`--profile` reports the live transport.** The summary line is
  `u64 dma latency: n=N avg=… p50=… p95=… max=… ms reconnects=N` — the DMA path, not
  REST. Re-measuring REST means pointing the writes at `requests.put`
  in a scratch branch; nothing in the shipped code exercises it.

There is a sharper reason than throughput to keep writes off REST: a
`POST /v1/machine:writemem` was observed to **wedge the Ultimate's web
server**. Afterwards the unit still answered ping and the DMA socket on
port 64 kept working normally, but every HTTP request was accepted and
then dropped (curl exit 56) for 25+ minutes, until a power cycle. That
takes `readmem`, `reset` and `run_crt` down with it — i.e. everything
c64cast genuinely needs REST for. Socket DMA is not merely the faster
write path; it is the one that doesn't put the REST surface at risk.

## SID PLAY rides the kernal jiffy IRQ, which is ~60 Hz on both standards

The C64-side SID player chains PLAY onto the kernal's CIA #1 Timer A
IRQ. That interrupt is a wall-clock service (TI$, SCNKEY, cursor blink),
**not** a frame interrupt, so the KERNAL programs it to ≈60 Hz on PAL as
well as NTSC. A PAL vsync tune played through it therefore runs **+19.7%
fast** — on a PAL machine too. Changing the Ultimate's System Mode does
not fix this; it changes φ2, which is pitch, not tempo.

`[ultimate64].sid_play_rate` (default `"auto"`) reprograms the latch to
the tune's own frame rate. `"off"` restores the old behavior if you are
used to hearing PAL tunes at NTSC speed, and an explicit number in Hz
pins every vsync tune to one rate. CIA-timed (multispeed) tunes always
self-time from their own INIT and are never overridden.

Full mechanism, including why the latch is written after INIT rather
than before: [docs/architecture/sid.md](architecture/sid.md) → "System
timing".

## Not every capture device survives 576p50

PAL machine timing at the Ultimate's SD scan resolution puts 576p50 on
the HDMI wire, and capture devices disagree about whether that is
acceptable. Of two tested on the same machine and cable, one produced a
torn/rolling picture in every PAL-timed mode and the other locked
cleanly at ~25 fps delivered.

Raising **HDMI Scan Resolution** to HD (720p) or FullHD (1080p) fixed
the failing device: what the capture card sees is the upscaler's output,
not the C64's native timing. `[ultimate64].hdmi_scan_resolution` defaults
to `"auto"`, which raises SD to HD only when `sid_video_mode` retimed the
machine — c64cast cleans up after its own change and leaves a machine it
didn't retime alone. The four "PC" scan modes are passed through from the
firmware but have not been tested under PAL timing.

If a video mode ever leaves you with no picture at all: hold **C= and P**
(PAL) or **C= and N** (NTSC) at Ultimate boot to force System Mode back.
Every video-output write c64cast makes is live + volatile, so a power
cycle clears it regardless.

### Composite output pays a different price than HDMI

Retiming the machine changes the analog signal in a way the upscaler
hides from HDMI. c64cast preserves the chroma encoding across a switch,
so a set that decoded color before still can — but the **field rate**
changes with the timing, and a single-standard analog display may simply
not lock to it.

An NTSC-timed machine retimed to PAL emits `NTSC-50`: NTSC color at
50 Hz. A PAL-timed one retimed to NTSC emits `PAL-60`: PAL color at
60 Hz. `PAL-60` is the friendlier of the two — most multi-standard sets
and capture devices handle it — while `NTSC-50` is rarer and more likely
to come out monochrome or unstable. A pure NTSC set fed `PAL-60`
generally locks sync and loses color.

Audio is unaffected as a signal path; it leaves by the same connector
either way. Its *pitch* changes, because φ2 did, which is the point.

If you run composite and picked one of the `/L` modes for its locked
color subcarrier, note that a `sid_video_mode` run gives that up: every
`/L` mode is a hybrid, and retiming a hybrid always lands on the other
standard's plain mode, which has no locked form. Teardown restores it.

## `WaveformScene` duration

The U64's sidplay endpoint doesn't tell us when a tune ends, and the
SID file itself doesn't carry song-length data. Ways to know how long
to play a track:

1. Set `duration_s = N` in the scene config (overrides any DB lookup).
2. Configure `[playlist] songlengths_file = "assets/sids/C64Music/DOCUMENTS/Songlengths.md5"`
   and leave `duration_s` at the default. The HVSC SongLengths DB is
   keyed by an MD5 of the SID **data payload** (not the header) and
   covers most HVSC tunes — the file ships inside a full HVSC unpack at
   `C64Music/DOCUMENTS/Songlengths.md5`.
3. Do nothing: if you unpacked HVSC under `assets/sids/` (either the
   whole `C64Music/` tree or just its contents), `songlengths_file` is
   auto-detected — see `assets/sids/README.md`. This is what quick
   playback (positional `MEDIA` args, no `--config`) relies on, since it
   has no `[playlist]` section to set the field in.

If none of these apply, the waveform scene defaults to 180 s — usually
wrong for a specific tune.

## The SID scope guesses at a tune that keeps rolling dice

The scope draws from its own copy of the tune. Where a tune picks its notes from
a value only the C64 has, such as the raster line, c64cast reads the choice back
from the machine, about a second after it is made. A tune that makes such a
choice many times a second plays notes the scope does not show. On a TeensyROM+
whose firmware cannot read memory, no choice is read back.

## `WaveformScene` defaults to half the video rate (DMA ceiling)

`WaveformScene` renders 3 voice bitmap strips per frame, and because the
trace moves every frame the per-region delta cache skips almost nothing, so
each frame is ≈3 near-full strip uploads. At the full video rate (60 NTSC /
50 PAL) that is **≈170 writes/s** — right at the ≈200/s DMA ceiling.

HW-verified 2026-06-09 on a real Ultimate-64: at ≈170 writes/s into a
**bank-2-relocated** display (bitmap at `$A000-$BFFF`, the relocation target
used when the SID payload overlaps bank 0's bitmap — see the bank 0↔2
relocation note) the U64 **power-cycles itself mid-tune** (reproduced with
`Times_of_Lore`, a 2× multispeed Galway tune: clean for ≈50-90 s, then the
DMA socket drops, the screen blacks out, and the machine physically powers
off). A bank-0 tune at the same ≈170/s ran clean, and the *same* bank-2 tune
at half rate (≈90 writes/s) played its full 7:40 length cleanly — so the
trigger is the **combination** of high write rate and writes landing in the
bank-2 region, and the host can only avoid it by lowering the write rate. A
C64 powering itself off from legal memory writes is a U64 firmware/FPGA
fault, not something the host causes through valid DMA.

**Firmware 3.15a does not fix it.** Its release notes list DMA and badline
timing fixes, so the repro was run again on 2026-10-03 on a U64-II with
firmware 3.15a (FPGA `125`, core `1.50`). Times_of_Lore song 1 ran at 60 fps
with its display on bank 2, at ≈170-176 writes/s. The machine powered off
≈67 s in, stopped answering ping and REST, and stayed off until it was
power-cycled by hand.

Since then the waveform scene picks one display bank for all of a tune's
subtunes, so Times_of_Lore now lands on bank 1 (`$6000`). On that bank the
same tune at 60 fps, ≈155 writes/s, played its full 7:40 on 3.15a. Other
tunes still land on bank 2: Galway's `Rastan` is one.

**On firmware 3.16 the repro no longer powers a machine off.** On 2026-12-28 the
same tune was put back on bank 2 at 60 fps (FPGA `126`, core `1.51`). An
Ultimate 64-II, the kind of machine that failed on 3.15a, played its full 7:40
twice at ≈160 writes/s, and a first-generation Ultimate 64 Elite played it once
in full and twice more for 2:30 at ≈160-170. The 3.15a failure came at
≈170-176 writes/s, slightly above those runs, so this is good evidence of a fix
and not proof. The default stays at half rate: at 60 fps the scope also drops
frames, and the C64 fell about 1 s behind it over two minutes.

Mitigation (shipped): `WaveformScene.target_fps` defaults to **half** the
system video rate (**30 NTSC / 25 PAL**) instead of the full rate. An
oscilloscope reads fine at half-rate, a half-integer divisor keeps the
render an exact submultiple of the video standard (so the wallclock
phase-lock stays clean), and it halves DMA to ≈90 writes/s with comfortable
headroom. The host-emulator poll rate (`_reg_poll_hz`) is independent and follows
the tune's PLAY rate so the scope still tracks every PLAY tick. An
explicit `target_fps` in the CLI/TOML still overrides the default — but
raising a bank-2 tune back toward 60 fps risks the power-off above.

## Bitmap video/webcam scenes default lower when digitized audio streams

The same DMA-ceiling reasoning applies to the frame-pushing scenes that can
drive the 4-bit `$D418` digitized-audio DAC — `video`, live `webcam`, and a
`generative` scene with `audio_source = "mic"`. A bitmap display (hires /
hires_edges / mhires) re-uploads a full ≈9-10 KB frame every frame, and each
DMA write halts the C64 bus for the duration of the transfer. When the
digitized-audio DAC is *also* streaming (the audio worker writing the ring +
the NMI consuming it), the two write streams compete for the bus and the
picture tears at the full system rate.

Defaults (all overridable with an explicit `target_fps`):

* **Bitmap + digitized audio → 20 fps** (both NTSC and PAL). The aggressive
  cap that keeps the combined DMA load under the bus-halt ceiling. A `video` in
  a Kawari mode takes the half rate below instead: its pushes already
  wait for the machine, which leaves the audio its share of the link.
* **Always-fresh source + digitized audio → 20 fps in *any* mode**, char modes
  included. `generative` and live `webcam` render a new frame every tick, so
  unlike `video` they have nothing to dedup: a char mode still rewrites the
  whole screen (plus color RAM on `mcm`) every frame, over the same DMA socket
  the audio ring uses. An `mcm` generative scene with DAC audio is a noisy mess
  at 60 fps and clean at 20 (HW 2026-07-25). Sampler audio is off-bus and does
  not trigger this.
* **Bitmap, no digitized audio → half rate (30 NTSC / 25 PAL).** A muted
  bitmap video / no-mic bitmap webcam still pushes full frames, so it gets the
  same half-rate treatment as `WaveformScene`.
* **Bitmap video on the Ultimate Audio sampler → full system rate
  (60 NTSC / 50 PAL).** The FPGA PCM sampler plays straight from REU with zero
  bus involvement *and* forces the bus-clean REU-staged (bank-swap) video path,
  so neither bus-halt cap above applies. The full-rate value is a *ceiling*:
  because `VideoScene` only re-pushes a frame when the source yields a new one
  (dedup), the effective push rate equals the source video's fps — a 24 fps clip
  pushes 24/s, a 60 fps clip 60/s — i.e. source-rate playback, capped at the VIC
  refresh. HW-verified on .64 (no added shimmer on real ≤30 fps content; audio
  clean at a genuine 60/s push).
* **Char modes (petscii / blank) → unchanged.** A 1 KB screen that the
  per-region delta cache mostly skips is cheap, so these keep the playlist
  system default (60 NTSC / 50 PAL).

These caps (`scene_factory._frame_push_default_fps`) are worth revisiting once the
firmware no longer halts the CPU on DMA writes — see the U64 zero-halt DMA
path notes.

## `LauncherScene` runs a real program and only watches for input

The `launcher` scene resets the U64, runs a `.prg` (the DMA socket's
DMARUN) or `.crt` cartridge (`/v1/runners:run_crt`) chosen
by extension, and then hands the whole machine to it. From that point the
program owns the VIC, SID, and CIAs — c64cast stops painting; the scene
only polls for player input and times out. `teardown()` resets the machine
so the next scene starts clean. After a `.crt` that reset is a
`machine:reboot`, because `run_crt` leaves the cartridge in and a plain
`machine:reset` would start it again. Consequences worth knowing:

* **`duration_s` is an idle timeout, not a runtime.** It resets on player
  input, so an actively-played game stays up and an untouched demo runs the
  full window. `min_duration_s` is a floor; the optional `max_duration_s` is
  a hard ceiling that advances regardless of input (unset = no cap, so a
  game played non-stop never advances on its own).

* **The modifier keys do nothing under a launcher.** From before the program
  starts until the next scene sets up, c64cast neither reads `$028D` nor acts
  on Commodore / CTRL / SHIFT: a launched program uses that byte for its own
  ends, and a CTRL bit it set would skip the scene. A pause from MIDI or the web
  console still resumes on a C= press, since that pause resets the machine
  to the kernal. <kbd>SPACE</kbd> does not pause there either. The modifiers do not count as "player active" either.
  `input_source`
  picks what *does* count: `cia` ($DC00/$DC01 joystick bits, default),
  `kernal` ($00C5 last-key + $00C6 buffer length), `auto` (both), or `none`.
  A joystick direction or fire button counts on every poll while it is held,
  so a player holding one keeps the scene up. The keyboard bytes count only
  when they change between two polls, so a keyboard buffer the program never
  drains (a full one sits at `$C6 = 10` for good) is one input, not a player
  at the keys.

* **Idle detection is best-effort.** A program that runs its own
  keyboard-matrix scan drives `$DC00` as an output, so `cia` reads can race
  that scan — producing false "activity" (the scene won't advance until
  `max_duration_s`) or missing a keypress. `kernal` mode is clean but only
  works while the program leaves the kernal IRQ intact (BASIC games,
  kernal-friendly demos); it's blind once a program installs its own IRQ —
  which most action games and demos do. There is no universally-reliable
  "any input" signal under an arbitrary program; joystick games on `cia`
  are the most dependable case.

  > **Unverified:** whether the U64's DMA `readmem` of `$DC00` returns the
  > live I/O register or RAM-under-I/O. The `cia` path depends on it. If a
  > hardware test shows it doesn't read the live register, switch the
  > default to `kernal`/`auto`.

* **Single program only.** No disk (`.d64`/`.d81`), tape (`.t64`/`.tap`),
  or multi-disk games — there's no mounting or disk-swap. Cartridge-type
  support depends on the firmware; PAL/NTSC is not switched; the local
  preview/recording windows show nothing (no host-side pixel writes).

* **`bypass_audio_lock` lets several players hear their own games.** In
  ensemble mode at most one system normally holds the exclusive audio slot,
  so an audio-bearing scene on another system is skipped while it's taken
  (the audio lock in [`c64cast/app/ensemble.py`](../c64cast/app/ensemble.py)).
  That's wrong for
  interactive launchers — two people at two machines both want to play and
  hear their own game. Setting `bypass_audio_lock = true` on a launcher
  makes it neither claim nor wait on the slot, so multiple launchers run
  concurrently, each driving its own SID. No effect on a single-system run.

* **TR launch/upload errors surface the firmware's reason.** When the TR NAKs a
  command, `teensyrom_dma._expect_ack` now captures the trailing text the
  firmware emits and puts it in the raised error — `TRBusyError` on a `"Busy!"`
  reply to PostFile or DeleteFile (a program is running / the menu handler isn't active), and the literal
  text (`"Not enough room"`, `"File already exists."`, …) appended otherwise —
  instead of a bare token code. This is what makes the failure below diagnosable.

  > **TR launcher upload corruption — not seen since the link resync.** On the
  > TeensyROM a poll read sharing the serial/TCP link with the launcher's
  > `reset()` + PostFile used to desync the stream and make the next PostFile
  > drop a byte, so the `.prg` loaded one byte short (`?SYNTAX ERROR`). The
  > link now resyncs after a part-failed command, and the keyboard poller no
  > longer reads across the launcher's reset+upload. A 600-launch soak on TR+
  > Release_v0.9 (`scripts/diags/tr_launcher_soak.py`: 300 cycles with a poller
  > reading `$028D` straight through reset+upload, 300 without) loaded every
  > program byte for byte. With the poller reading through the upload, 4 of the
  > 300 launches failed with a link timeout instead, and none did without it;
  > a playlist keeps the poller out of that window.

## WLED pixel sink (`wled` scene) needs an external sender

The `wled` scene (WLED bridge Mode 2) turns the C64 into a virtual LED matrix
that receives a realtime pixel stream. c64cast is the **receiver** — it does not
generate the pixels. A sender must push frames to it: **LedFx**, **xLights**,
**Jinx!**, **Glediator**, or another WLED device configured to sync. The WLED
mobile app is a *controller* (it drives WLED devices) and **cannot emit a pixel
stream**, so it can't feed this scene — use it for Mode 1 (the control surface),
not Mode 2. With no sender running, the sink shows nothing until the first
packet, then holds the last frame received.

* **The matrix size is a real config knob.** `sink_width`/`sink_height` (default
  320×200) must match the pixel layout the sender is configured for — a WLED
  sender streams a fixed pixel count, and the sink assembles exactly that. A
  mismatch renders garbage or a partial frame (the assembler clips rather than
  erroring). The display mode then downscales whatever size you pick to the C64
  grid, so a small matrix (e.g. 64×48) is perfectly fine and much lighter on the
  wire — 320×200 RGB is 192 KB/frame, which is a lot of UDP for 20 fps.
* **Both standard ports are bound at once** (DDP 4048 + WLED realtime 21324). If
  another process already holds one, the scene logs the bind error and
  self-aborts so the playlist advances — it does not crash the run.
* **E1.31/sACN is deliberately not implemented** (a documented follow-up).
  Multi-universe reassembly (170 px/universe) is a lot of protocol surface for a
  format LedFx and xLights can both emit as DDP instead, so DDP + WLED-realtime
  cover the ecosystem for far less code.

## WLED presets: cross-scene recall from the third-party app is best-effort

WLED "presets" (bridge Mode 1) capture the current look and recall it in one tap.
Recall is exact for a **same-scene** preset (the scene already live, params apply
immediately). For a preset that targets a **different** scene, there's a timing
gap: the scene jump isn't instant (the target scene tears down + sets up), so the
stored sliders/palette/colors applied at recall time land on the *outgoing* scene
and are lost when the new one comes up.

c64cast's own `/` control page handles this correctly — it re-fires the preset
over its WebSocket once the target scene is live, so the params land on the new
scene (this is why the `/` page uses `/ws` rather than polling). But the
**third-party WLED app** just POSTs `{ps:N}` and can't orchestrate that wait, so
a cross-scene recall from the app is **best-effort**: the scene jumps and power/
brightness restore, but the sliders/palette/colors may not stick. There is
deliberately **no server-side polling/daemon thread** to paper over this (it was
considered and dropped as the plan's flagged risk) — recall the preset from the
`/` page for a perfect cross-scene restore, or drive same-scene presets from the
app.

## MIDI live-tune DJ transport: pad chords need note mappings, not MMC

The Phase 3 `loop_slot` pad workflow (recall a saved loop on a plain press,
save the current loop while Stop is held, clear a slot while Record is held —
see the `transport.py` notes in
[architecture/control.md](architecture/control.md)) relies on `TransportSession` seeing both a press AND a
release for whichever button (Record or Stop) is being held down. **MIDI
Machine Control (MMC) has no release concept at all** — a SysEx transport
frame (`F0 7F <dev> 06 <cmd> F7`) always dispatches as a single momentary
event (`pressed=True`), so an MMC-mapped Record/Stop button fires its own
one-shot action correctly (arm a loop / close-pause-quit) but can never
reliably chord with a pad: `TransportSession._chord_active` auto-expires a
held flag after 5 seconds specifically so one MMC press can't wedge every
later pad press as a false "clear" for the rest of the session — but that's
a safety net, not a substitute for a real hold. **Map Record and Stop as
regular MIDI notes or momentary `cc` buttons** if you want the save/clear pad chords; an MMC mapping still works
fine for plain Record-arm / Stop-close-pause-quit presses and for the loop
toggle and play-pause actions, which need only the press.

RW and FF work from MMC too, but as a switch rather than a hold: one press
starts the scrub and the next press stops it. A program change behaves the same
way. Pressing the other direction switches to it, and the scrub also ends when
its scene ends, starts over or leaves the screen. MMC Stop and Play do not end
it; they do what they are mapped to. Map RW and FF as notes or `cc` buttons to
scrub only while a button is held.

## MIDI live-tune transport audio resync: splice latency

Phase 4 makes a video's audio keep playing across every transport splice
(`[midi_control].loop_audio = "on"`, the default). A few properties are by
design, not bugs:

- **Splice click.** There is no crossfade in v1. Both the DAC and sampler
  splice boundaries are DC-silence (NEUTRAL), so any click at a seek/loop wrap
  is only the *content* discontinuity (the new position's waveform not matching
  the old), not a NEUTRAL step. An obvious v2 improvement is a ≈5 ms host-side
  fade-in on the first post-flush chunk.
- **DAC splices cut over after the constant ring latency.** On the 4-bit
  `$D418` DAC path (`[audio].backend = "dac"`), `flush()` does not stomp the
  ring at a seek/loop wrap — the servo-held ≈4096-byte gap (≈0.34 s) is
  constant output latency, so the not-yet-heard approach to the splice point
  finishes playing while fresh audio lands behind it. The video holds for that
  latency and cuts over with the audio, so a seek takes effect ≈0.34 s after
  the key press, every time. With `[audio].use_reu_pump` on it is ≈0.5 s.
- **Sampler splices play ≤ `FLUSH_GUARD_S` (0.15 s) past the splice point.**
  The sampler `flush()` leaves a small guard between the computed read head and
  the first rewritten byte (covers open-loop read-head jitter + REUWRITE
  latency), so pre-splice content plays at most ≈0.15 s past the cut. This is
  also where the open-loop consumed-estimate drift (≈0.16 s per 10 min worst
  case) is absorbed; a very-late-scene splice could in principle show an
  artifact if that drift ever exceeds the guard.
- **`loop_audio = "mute"` is the permanent fallback.** It reproduces the
  Phase-2 escape valve bit-for-bit (audio mutes for the rest of the scene's run
  the moment transport is touched, and the clock switches to a self-owned wall
  anchor). Use it if the resync splices ever misbehave on unusual
  hardware/firmware.

## The record-armed border is a poke over the display mode's own

The Phase 3 record-armed red border (`VideoTransportControls.set_record_border`
in [video_transport.py](../c64cast/scenes/video_transport.py)) writes `$00`
when the loop leaves the armed state, then drops the mode's `$D020` cache
entry, so a mode whose border is not black puts its own back on its next push.
A mode that pushes `$D020` (hires, mcm, petscii, blank) replaces the red while
the loop is still armed whenever that push sends.

## `backgrounds.py` constants are screen codes, not PETSCII

PETSCII and the VIC screen-code encoding diverge above 0x40 — e.g. the
`@` character is PETSCII 0x40 but screen code 0x00. Anything that
writes directly to $0400 (overlays, backgrounds) deals in screen codes,
not PETSCII. The helper `overlays.ascii_to_screen()` does the
conversion for ASCII text, which is the common case.

If you copy a constant out of a PETSCII reference table and notice it's
painting the "wrong" character, that's the gap. Convert it.

## `C64_PALETTE_BGR` is OpenCV BGR order

[palette.py](../c64cast/video/palette.py) stores the C64 palette as BGR
(blue, green, red) tuples because OpenCV's frame format is BGR. If you
ever extract a color from this table to display somewhere that expects
RGB (matplotlib, PIL, a web page), swap channels first or you'll get
yellow where you wanted blue.

## Color shaping (`[color]`) is pre-quantization only in 3 of 4 modes

The global `[color]` stage — a per-channel gain (`channel_boost`) plus
hue-band corrections (`hue_corrections`) — runs before nearest-color
quantization in MCM, MultiHires, and PETSCII, biasing the palette match
toward C64-friendly hues. Hi-res mode skips it because its monochrome-
per-cell pipeline is already binary.

`channel_boost` defaults to `[1.3, 1.2, 1.0]` (BGR): blue/green lift, red
left neutral. The lift can tint a stretched gray wall or beige case cyan,
but dropping it on MCM and MultiHires grayed the whole picture on hardware,
and PETSCII glyphs thin out without it. Red is deliberately not cut: an A/B
on real TRON frames showed a `0.9` red only raised perceptual (Lab) error
and starved warm colors (yellow/red/purple), with no benefit to the blues
the cut was meant to favor. Override per-config via `[color].channel_boost`.
One hue band is built in: bright, saturated gold and
amber is lifted so it lands on yellow or orange instead of brown;
`hue_corrections_replace_defaults = true` drops it. On a `hardware_palette`
fitted to the source, the built-in gain and band are left out and only what
`[color]` sets applies.

This stage is orthogonal to `palette_mode`, which only chooses the VIC-II
per-cell slot-allocation strategy. If you tune `[color]` and only some modes
change, that's why (hires ignores it). `[color].dither` is a separate,
independent pre-quantization stage that DOES apply to hires (as well as mcm
and mhires) — see the section below.

### `[color].auto_fit` — per-source adaptive fit (on by default)

`channel_boost` and `hue_corrections` are the *same* nudge for every video.
`auto_fit` (default **true**) is their per-source adaptive sibling: for
**video and slideshow scenes only**, c64cast gathers one luma histogram + mean
saturation from the source and derives a
contrast (levels) stretch plus a gentle saturation lift that expands the content
to *fill* the C64 tonal + chroma range. The quantizer's target is always the
fixed 16 colors and content that huddles in a corner of the gamut (dark, flat,
or low-chroma — the common case for vintage videos) otherwise leaves most
of the 16 colors unused and reads as muddy and monochromatic; the fit pushes it
out so more of the palette gets used.

It is **faithful** — a luma stretch applied to all channels preserves hue (it
expands what's there, it does not recolor — that's the deliberately-stylized
follow-up, not this), and the saturation lift is floored at 1.0 (never
desaturates). It is **do-no-harm**: black/white points come from the 1st/99th
luma percentiles (outlier-robust), a minimum-span floor caps the contrast gain
(≈8×) so a near-flat frame doesn't blow noise up to full contrast, and a
well-exposed source resolves to an identity fit (no-op). `auto_fit_strength`
(0..1) lerps the whole transform toward identity — `auto_fit_strength = 0.0` is
equivalent to off, handy for an A/B.

**Where it runs:** a slideshow computes one `ColorFit` per image. A video
converges online: it starts neutral and folds each of its first
`ONLINE_FIT_WARMUP_FRAMES` (48, ≈2 s) new frames into the fit. With
`auto_fit_shots` (default **true**) it also refits at each shot cut, warm-up
or not, from the new shot's frames already waiting in the decode buffer, held
to at most `auto_fit_shot_max_rise` times the opening's 48-frame contrast and
saturation, so by default a cut can only relax the fit, and then moved
`auto_fit_shot_relax` (default 0.5) of the way from the opening's fit to that
held fit; without it the
opening's fit holds for the rest of playback. Only when `force_palette` or a
`hardware_palette` fitted to the source already runs the blocking whole-file pre-scan does the video take its
fit from that pass instead. Either way the scene installs the fit on the display
mode via `set_color_fit`;
the mode applies it as the first step of `compose`/`render`, *after* the cheap
downscale, so per-frame cost is a luma shift and one saturation pass. Webcam scenes never call
`set_color_fit` (a per-frame fit would flicker), so the
path is a no-op there — `_color_fit` stays `None`. See
`palette.ColorFitAccumulator` / `apply_color_fit` and `video.prescan_source_color`.

## Floyd-Steinberg/Atkinson dither is a per-pixel Python loop — fine for stills, not for forced-on video

`[color].dither` (default `"auto"`) adds spatial dithering to mhires/mcm/hires
before quantization. `"ordered"` (the Bayer 8×8 pattern) and `"blue_noise"`
(a 64×64 void-and-cluster mask, `dither.py`) are both a single vectorized
array op and hold realtime frame rates with no added shimmer — `"auto"` picks
`"blue_noise"` for every motion scene (video/webcam/generative), since it has
the same cost and stability as `"ordered"` but no visible grid/cross-hatch
structure; `"ordered"` stays available as an explicit choice. `dmcm` draws
every method but `"none"` as `"ordered"`. `"floyd-steinberg"`
and `"atkinson"` are a **sequential per-pixel error-diffusion loop** (`dither.py`):
each pixel's quantization error is pushed onto its not-yet-visited neighbors,
which is inherently non-vectorizable (every pixel's candidate distances depend
on its predecessors' diffused error). `"auto"` only ever picks these for
**static** scenes (slideshow — composed once per image, so the per-pixel cost
is a non-issue), never for video/webcam/generative.

You *can* force `dither = "floyd-steinberg"` (or `"atkinson"`) onto a motion
scene explicitly, but two things follow: it's slower per composed frame (a
Python loop over every cell's in-cell pixels, vectorized across cells but not
across pixels-within-a-cell), and because each frame re-diffuses from scratch
with no persisted state, the pattern is **independent frame to frame** — unlike
the ordered family's fixed, position-deterministic offset, so it reads as
shimmer on video even though any single frame looks great. This is a
deliberate trade the config lets you make (e.g. a slow-motion or mostly-static
video clip may look fine), not a bug — see the `[color].dither` note under
`modes/` in docs/architecture.md for the mechanism.

## BASIC clear-and-loop is how the cursor stays hidden

`api.run_basic_clear_loop()` runs `10 PRINT CHR$(147) : 20 GOTO 20`
over the DMA socket's DMARUN at startup and on resume; a
TeensyROM+ link launches the same program its own way and repairs it
over DMA when the launcher leaves it unlinked at `$0801`. The
`PRINT CHR$(147)` clears the screen + homes the cursor; the infinite
`GOTO 20` keeps BASIC out of the editor's direct-input mode, which is
what keeps the kernal cursor-blink IRQ suppressed (the editor is what
toggles `$CC`; while BASIC is busy looping, the blink never re-arms).
**Don't poke `$CC` and screen RAM directly from Python** — the kernal
cursor IRQ at `$EA87` races the write and re-paints stale state. Let
BASIC own it.

## Licensing of SIDs, videos, and ROMs

c64cast ships **none** of the following — you provide them:

* **SID files** — HVSC is the canonical archive. The HVSC license
  permits free non-commercial use; commercial use requires per-tune
  permission from each composer. Don't blindly include HVSC tunes in
  a Twitch VOD if you ever plan to monetize.
* **Videos** (the `video` scene type) — your problem.
  If you're playing a Coca-Cola ad at VCFSW for nostalgia, fair use is
  probably defensible; on a recorded stream the publisher may disagree.
* **CHARGEN ROM** — Commodore copyright. c64cast ships no ROM bytes in
  the repo, the sdist, the wheel or a release asset, and downloads none:
  `--dump-char-rom` reads the character ROM out of the machine in front
  of you and writes it to your own data dir. The built-in ASCII fallback
  exists so the codebase runs without one at all.

## "Why doesn't `--list-devices` show my webcam?"

OpenCV on macOS sometimes fails to enumerate AVFoundation cameras
without `Privacy & Security → Camera` permission granted for the
terminal running the script. Grant the permission once, then
`--list-devices` will show numbered entries.

On Linux, the device index corresponds to `/dev/video<N>` — a USB
camera that re-enumerates may shift indices between reboots.

## Optional-deps groups can silently degrade

Installed without extras, the package imports fine but most features
are disabled. Failure modes:

* `[audio] enabled = true` without `[mic]` extra → the run
  refuses to start, with an error naming the `mic` extra.
* `type = "video"` without `[video]` extra → the scene logs
  "PyAV unavailable; video scene cannot play <file>" and ends.
* `[control]` enabled without `[control]` extra → control plane
  silently disabled with a warning.
* `type = "midi"` without `[midi]` extra → scene setup raises
  `RuntimeError("MidiScene requires mido + python-rtmidi")`.
* `type = "obs_status"` overlay without `[obs]` extra → loader rejects
  the overlay with a clear `RuntimeError` at config load.

If something feels missing, check `c64cast --doctor`'s EXTRAS section, then
reinstall naming every extra you want at once — extras don't accumulate:
`uv tool install --force 'c64cast[all]'`. See
[the User's Guide, "Installing c64cast"](guide/04-setting-up.md#installing-c64cast).

## Single-scene mode is automatic, not opt-in

When the loaded playlist defines exactly **one** scene, the Playlist
auto-enters single-scene mode: no interstitial, and the one scene loops
forever via teardown+setup.

Two surprises:

1. `[playlist] interleave_videos = true` with a single-scene config and a
   populated videos directory **does not insert videos** — the loader logs an
   info line and short-circuits because inserting a video would promote
   the playlist to 2 scenes and silently defeat the mode.
2. CTRL key presses (and HTTP `POST /skip`) play another of the scene's own
   files, or do nothing when it has only one.

If you want interleaved videos, or a skip that changes scene, define at least
2 scenes in your config.
