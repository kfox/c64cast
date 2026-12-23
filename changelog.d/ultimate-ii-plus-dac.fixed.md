- **The 4-bit DAC no longer loses the connection on an Ultimate II+.** c64cast
  sent writes faster than the cartridge could take them, and its DMA service
  stopped answering 10–13 seconds into a scene. It now waits for the cartridge
  and sends audio ahead of the picture, in larger pieces, which sounds rougher
  than on an Ultimate 64.
- **On an Ultimate II+, a video in any mode but `petscii` and `mcm` always
  plays its sound through the sampler.** The DAC corrupted the C64 there: the
  Kawari modes froze, and `mhires` read key presses nobody made. `[audio].backend
  = "dac"` now logs a warning and uses the sampler, whose sound comes out of the
  cartridge's own jack. With no sampler available the scene does not start, and
  the message says how to enable it. Microphone and webcam audio is left out in
  these modes, with a warning.
- **The sampler skips less beside `kawari320` on an Ultimate II+.** Its writes
  now go ahead of the picture's.
- **Interleaved videos and performance clips turn on the Ultimate's sampler or
  REU for the run when they need it**, as configured scenes do. `--doctor` and
  the `[wled].broadcast` warning count performance clips too.
