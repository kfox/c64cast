- **Sound no longer goes silent partway through a video on an Ultimate II+.**
  Beside a `kawari160` or `kawari320` picture the Ultimate Audio sampler played
  0.78% faster than c64cast reckoned, ran out of the audio it had been cleared
  to play after about 40 seconds, and stayed silent for the rest of the scene
  with nothing logged. c64cast now counts every tick the sampler spends on a
  sample, which also stops sound drifting from the picture on an Ultimate 64-II
  or Ultimate II+ at other `[audio].sampler_sample_rate` and `sampler_bits` settings.
