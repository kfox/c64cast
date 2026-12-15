- **A scene that ends mid-sound on the Ultimate Audio sampler no longer leaves
  a level on the output.** The sampler held the last sample it played until the
  next scene's sound started, then dropped to zero with a click. The output now
  fades to zero in about 75 ms when a scene stops, when a video is paused, and
  before the sound restarts after a network outage.
