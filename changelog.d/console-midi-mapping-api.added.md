- **The web console's API can learn and save MIDI controller mappings.** With a
  full token, `/api/midi` lists the host's controllers and their saved
  profiles, and the routes under it report what a control sends and save its
  mapping. A controller that a running show uses can be borrowed to learn it,
  and goes back to the show afterwards.
