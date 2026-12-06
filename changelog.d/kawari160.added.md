- **`display = "kawari160"`: a 160×200 picture in which every pixel may be any
  of sixteen colors, on a C64 whose VIC-II is a Kawari.** The Kawari draws it
  from its own video memory, so there are no 8×8 cells limiting which colors
  sit together, and the sixteen are fitted to each shot of a video unless
  `hardware_palette = "off"`. Video runs at 14 to 20 frames a second with audio
  and never tears. It needs a TeensyROM+ connection and is only used when
  named: `display = "random"` and quick playback never pick it, and on any
  other machine the scene is skipped with the reason.
