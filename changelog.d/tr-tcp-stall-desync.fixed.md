- **A TeensyROM+ on Ethernet no longer gets out of step after a network stall.**
  When the network held the link for more than about two seconds, the replies it
  had held arrived after c64cast had stopped waiting for them and were read as
  the answers to later commands. The keyboard poller could then see SHIFT, C= or
  CTRL held down that nobody pressed, and cycle the picture's color style (into
  grayscale and back), pause the show or skip a scene. c64cast now opens a new
  connection when a command's reply does not come, so a late reply can no longer
  be read as another command's.
