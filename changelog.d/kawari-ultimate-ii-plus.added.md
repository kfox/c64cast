- **`kawari160` and `kawari320` now work with a VIC-II Kawari driven through an
  Ultimate II+.** The frames go into the cartridge's REU, which c64cast turns
  on for the run, and the C64 copies them into the Kawari on its own. A new
  picture shows every two fields in `kawari160` and every four in `kawari320`.
  Over an Ultimate II+ a video keeps one palette throughout, while a slideshow
  still gets its colors per slide. A Kawari scene with its audio on is refused
  while `[audio].use_reu_pump` is on, since both need the same IRQ vector.
