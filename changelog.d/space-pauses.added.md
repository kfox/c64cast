- **SPACE on the C64 pauses and resumes.** With the on-C64 menu on
  (`[menu].enabled = true`), SPACE opens the menu, whose new first row is PAUSE:
  press RETURN on it. Where the menu cannot be drawn (mcm, dmcm, the Kawari
  modes, a bitmap staged in the REU) SPACE pauses directly, and it always
  resumes. After pausing a `launcher` scene on an Ultimate, only the Commodore
  key resumes. To use the menu in a `hires` or `mhires` scene on an Ultimate, set
  `[video].use_reu_staged = false`; moving `mhires` pictures then tear in one of
  each cell's colors, and `[color].flicker_tolerance` does nothing.
