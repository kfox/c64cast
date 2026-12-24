- **`[audio].use_reu_pump` now covers network videos.** A video played from a
  URL used to send its sound to the 4-bit DAC over the network link even with
  the pump on. It now streams through the REU, which rides out a stall of
  about two seconds, and plays at the right speed and pitch in every display
  mode.
