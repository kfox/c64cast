- **Bitmap scenes no longer show noise on an Ultimate whose REU is smaller than
  16 MB.** Staged frames live near the top of a 16 MB REU, and the C64 cannot
  read them back from a smaller one. With `[ultimate64].auto_reu` on, a run
  with bitmap scenes now grows an REU that is switched on to 16 MB and puts
  your size back when it ends. If the REU stays too small, staged video,
  `[audio].use_reu_pump` and the buffered ASID player fall back to their
  host-DMA paths, and the log says why.
