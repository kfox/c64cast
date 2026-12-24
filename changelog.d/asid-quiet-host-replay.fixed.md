- **An ASID stream that goes quiet, or is held up by the network, no longer
  replays old notes.** On the buffered ring player, a few seconds without
  frames (the host paused, or a stall on the link) let the C64 read past the
  newest frame. It then repeated about eight seconds of old ones, and new frames
  played that late. After a stall the sound now picks up where the host has got
  to, with every register as the host last set it.
