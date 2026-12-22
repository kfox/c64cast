- **Two MIDI controllers with similar names each get their own profile.** With
  profiles saved for "Launchpad" and "Launchpad 2", connecting the first one
  loaded the second one's mappings; a profile saved for exactly this port now
  wins. `--midi-setup` also gave every port whose name has no Latin letters or
  digits the same file, so setting up a second controller overwrote the first.
