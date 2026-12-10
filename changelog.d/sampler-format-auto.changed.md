- **The Ultimate Audio sampler picks a format the link can carry.**
  `[audio].sampler_sample_rate` and `[audio].sampler_bits` now default to
  `"auto"`: the best format whose ring writes leave the picture most of the
  link. An Ultimate 64 still plays 16-bit 44100 Hz; an Ultimate II+, whose link
  is about three times slower per byte, plays 16-bit 22050 Hz, where CD-quality
  audio used to starve video to a few frames a second and drop out. The run
  logs the format and its share of the link. A number in either setting still
  pins it.
