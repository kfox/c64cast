- **A SID tune can no longer destroy an `mcm` picture, or be destroyed by it.**
  `mcm` keeps its character set at `$3000`, and a generative scene with
  `audio_source = "sid"` accepted a tune that loads there: the picture's upload
  then overwrote part of the tune. The scene now refuses that pairing when the
  config loads, as it already did for the bitmap modes, and the small player
  program stays clear of the character set too. `petscii` uses no memory beyond
  the text screen, so it suits the most tunes.
