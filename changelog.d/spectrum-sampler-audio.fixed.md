- **The spectrum overlays move over a video again on an Ultimate 64.**
  `spectrum_bitmap` and `spectrum_petscii` drew nothing over a video or a
  `reactive = false` audio file played through the Ultimate Audio sampler,
  because they listened to the idle 4-bit DAC. They now read the audio the
  scene is playing, at the moment it is heard. On a scene that plays no sound
  they log their "no data source" warning instead of staying silent about it.
