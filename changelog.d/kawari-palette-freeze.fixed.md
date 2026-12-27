- **A Kawari picture no longer freezes when the network drops one write during a
  palette change.** Over an Ultimate, `kawari160` and `kawari320` stop showing
  new frames while the palette changes, and a lost write could leave them
  stopped until the next change.
