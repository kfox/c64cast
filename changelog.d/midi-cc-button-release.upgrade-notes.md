- **If a MIDI controller's buttons send CCs and latch (127 on one press, 0 on
  the next), set `latching = true` on their `[[midi_control.cc_map]]` entries,**
  or run `c64cast --midi-setup` again if you use a learned profile. Without it
  they now act only on every other press. Leave it out for `transport.rw`,
  `transport.ff`, `joystick`, `mouse_button` and `gate` clips. Momentary
  buttons, notes, and knobs need no change.
