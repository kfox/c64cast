- `[color].flicker_tolerance` now stages its frames through the RAM Expansion
  Unit, so blended `mhires` video no longer tears in its colors and no longer
  loses frames waiting for each page flip. It works beside
  `[audio].use_reu_pump` too. It needs an REU: with none, or with
  `[video].use_reu_staged = false`, the scene plays unblended and the log says
  so. The on-C64 menu's panel is no longer drawn over a blended picture.
