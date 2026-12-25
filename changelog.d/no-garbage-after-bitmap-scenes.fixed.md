- **A SID, MIDI or ASID scope no longer flashes garbage as it ends.** For about a
  tenth of a second before the next title card, the C64 drew its own low memory
  as a picture. A video with flicker blending did the same,
  and so did a scope as it started on a tune that leaves no room for it in the
  usual part of memory. The title card also turned text mode on before it cleared
  the screen, so the colors of a bitmap scene showed as characters for a moment.
- **A bitmap scene no longer flashes characters as it starts.** It cleared the
  screen while text mode was still on, which drew rows of `@`, and the
  double-buffered video modes turned the bitmap on before they cleared it.
- **A cut from a bitmap scene to a text mode no longer flashes the old picture.**
  With no title card between them, `petscii` and `blank` drew it in red for a
  moment, and `mcm` drew its character set over it.
