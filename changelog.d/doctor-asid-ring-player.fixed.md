- **`--doctor` no longer promises the ASID ring player under
  `asid_buffered_player = "on"`.** It said the scene uses the player, when `on`
  falls back exactly as `auto` does if the REU cannot hold the ring. The setting's
  help also no longer says "U64 only": a TeensyROM+ running REU emulation has the
  player too.
