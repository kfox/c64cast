- **A second press now ends a `gate` clip launched by a program change or MMC.**
  Those messages have no release, so a second press only launched the clip again
  and nothing on that control could end it. It now ends the clip and returns to
  what it interrupted, or cancels a launch still waiting for its beat or bar. A
  `latching = true` CC button does the same. Notes, momentary CC buttons and the
  web console still play a `gate` clip only while held.
