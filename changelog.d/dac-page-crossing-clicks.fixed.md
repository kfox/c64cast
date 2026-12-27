- **Sampled sound over a TeensyROM+ no longer clicks.** While video plays, the
  sample player on the C64 could be interrupted by its own next sample just as
  it moved to the next 256-byte page of its buffer, and it then played one old
  sample. It happened a few times a second on bitmap video. The player now
  keeps the right sample in that spot.
