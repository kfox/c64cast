- **A dropped connection no longer crashes or cuts short a streamed video.** On
  a link served in segments, as YouTube's are, losing the network could stop
  c64cast outright while it measured the sound, or end the video early. It now
  asks for the missing part again and plays on. Fast-forwarding to the end, or
  a `t=` past it, lands on the last picture instead of ending the scene.
