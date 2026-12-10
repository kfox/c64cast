- **`kawari160` and `kawari320` now work with a VIC-II Kawari driven through an
  Ultimate II+.** Only the bytes each frame changed cross the link, in one
  write into the cartridge's REU, which c64cast turns on for the run, and the
  C64 copies them into the Kawari on its own. Frames the link or the C64
  cannot keep up with alongside the audio are dropped rather than queued.
  Over an Ultimate II+ a video keeps one palette throughout, while a slideshow
  still gets its colors per slide. A Kawari scene with its audio on is refused
  while `[audio].use_reu_pump` is on, since both need the same IRQ vector.
