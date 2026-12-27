- **Tunes with a "websid" header play and draw the SIDs they declare.** This
  unofficial PSID header (version `$4E`) lists more than three SIDs. c64cast
  read it as a version 4 header, so a two-SID tune gained a third SID that was
  not there, a four-SID tune lost some of its own, and no extra SID got the
  chip model it asks for. Up to eight SIDs are now read, each with its own model.
