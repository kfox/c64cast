- **The Kawari modes no longer show stray wrong pixels over a TeensyROM+.** Half
  of each `kawari160` or `kawari320` frame passed through C64 memory that lies
  under the KERNAL ROM, where the TeensyROM+ gets a few bytes in ten thousand
  wrong. Frames now go through memory with no ROM over it.
