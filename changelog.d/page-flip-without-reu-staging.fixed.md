- **Bitmap scenes on an Ultimate no longer tear when REU staging is off.**
  `[video].double_buffer = "auto"` now turns the host-DMA page flip on for
  every bitmap scene that is not staged through the REU, whatever the machine.
  It used to stay off on an Ultimate, so a scene with the REU disabled or
  `use_reu_staged = false` was drawn straight onto the visible screen. The
  on-C64 menu now draws its panel into the screen bank a page flip shows.
