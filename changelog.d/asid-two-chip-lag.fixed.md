- An ASID stream played through the buffered player no longer falls further and
  further behind its host. It did when the C64 was busy enough to miss timer
  ticks: with two SID chips at 120 frames a second, the sound was over two
  seconds late after 15 seconds.
