- **On a TeensyROM+, a PAL SID tune no longer plays 20% fast at random.** c64cast
  reads the C64's timer to tell whether a tune sets its own tempo, and it read
  for less than one turn of it. About three launches in ten were misjudged, and
  the tune kept the machine's 60 Hz instead of its own 50.
