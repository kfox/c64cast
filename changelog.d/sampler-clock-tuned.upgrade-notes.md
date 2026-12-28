- **Remove `[audio].sampler_clock_hz` if you tuned it yourself.** c64cast now
  counts the ticks that setting was making up for, so a value found by ear on
  v0.8.1 or earlier plays off-speed, and one below 6250000 can cut the sound
  off. The old default, 6160000, is handled for you.
