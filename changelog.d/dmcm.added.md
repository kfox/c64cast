- **`display = "dmcm"`: 160×200 video from multicolor characters, on any C64.**
  The 256 characters are redrawn for every frame, so a frame is 4 KB instead
  of the 10 KB `mhires` sends. On a TeensyROM+ with sound, video plays at 20
  frames a second where `mhires` plays at 10, and it never tears. Colors are
  coarser than `mhires`: three for the whole screen, plus one of the first
  eight in each cell. It works for video, webcam, generative, WLED and
  slideshow scenes, and `display = "random"` can pick it. Text overlays do not
  work on it.
