- **`[color].hardware_palette` now defaults to `"auto"` in config files, as it
  already did in quick playback.** Video and slideshow scenes on an Ultimate 64,
  a C64 Ultimate or a VIC-II Kawari that can change its colors now get sixteen
  colors fitted to what they show. A video is scanned before it starts, and one
  from a slow server gets a shorter scan. Scenes
  with overlays, `force_palette` or `flicker_tolerance` keep the machine's
  colors, and `hardware_palette = "off"` brings them back everywhere.
