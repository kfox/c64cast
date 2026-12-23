- **A misbehaving OBS connection no longer freezes the `obs_status` overlay or
  fills memory.** A server that sent its reply a byte at a time held the overlay
  on its last lines for as long as it kept sending, and one that sent an endless
  message used up memory at over a gigabyte a second. Each poll now has ten
  seconds and one megabyte, after which the overlay reads `OBS OFFLINE` and
  reconnects.
