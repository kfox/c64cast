- **A MIDI button that sends a CC now acts once per press.** Letting go of the
  button counted as a second press, so `skip` skipped twice, `toggle_pause`
  paused and resumed, `transport.rw`/`ff` kept scrubbing after release, and a
  `gate` clip never ended. A CC value of 64 or more is now a press and anything
  lower a release; knobs and faders are unaffected. A button that latches (127
  on one press, 0 on the next) takes the new `latching = true` in its `cc_map`
  entry, and `--midi-setup` works out which kind each button is.
