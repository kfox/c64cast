- **`[audio].use_reu_pump` now covers network videos, and streams local ones.**
  A video played from a URL used to send its sound to the 4-bit DAC over the
  network link even with the pump on, and a local file's sound was loaded whole
  before it started. Both now stream through the REU as they play, which rides
  out a stall of about two seconds. A local video starts sooner, keeps the
  right speed and pitch in every display mode, and keeps its sound past 20
  minutes. Seek, pause and A/B loop work with the pump on, so mapping a
  `transport.*` MIDI action no longer turns it off.
- `[audio].reu_pump_governor` now applies to the REU microphone pump only. A
  video's sound is always governed.
