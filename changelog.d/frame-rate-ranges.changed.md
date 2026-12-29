- "Measured Frame Rates" in the Programmer's Reference Guide gives the slowest
  and fastest clip for `mhires` on an Ultimate 64 and for every `kawari160` and
  `kawari320` row, and marks the rows whose frames the VIC-II Kawari's
  co-processor unpacks. The TeensyROM+ rows now count frames on the screen
  instead of frames sent, so `mhires` reads 15 where it read 20, and they add PAL,
  `hires`, `petscii` and `mcm`.
