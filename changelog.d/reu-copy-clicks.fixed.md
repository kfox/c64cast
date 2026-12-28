- **Hires and mhires video on a TeensyROM+ sounds as clean with its REU on as
  with it off.** Copying each frame out of the REU made the sample player on
  the C64 miss about 90 samples a second, and each one was a click. These
  scenes now play their sound at 10 kHz, as they already did without the REU,
  and the copy moves 10 bytes at a time in a faster loop. An mhires video that
  showed 10 frames a second now shows about 15. To keep the old rate, set
  `sample_rate = 12000` under `[audio]`.
