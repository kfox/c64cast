- **A TeensyROM+ run started right after another no longer loses the keyboard
  and the Kawari's colors.** The TR menu announces the SID it loads after a
  reset, and a run that began within a second or two of the previous run's
  closing reset could read that announcement as a reply. It then assumed
  firmware without memory reads: no physical-keyboard control, NTSC timing on
  a PAL machine, and the stock palette instead of the Kawari's. c64cast now
  ignores the announcement.
