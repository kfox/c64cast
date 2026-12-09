- **A Kawari behind an Ultimate changes its colors with the slide, not seconds
  later.** Each palette push used to read every color back over REST, which
  left the old slide in the next slide's colors for about seven seconds. Over
  an Ultimate the palette is now written without the read-back; over a
  TeensyROM+ it is still checked.
