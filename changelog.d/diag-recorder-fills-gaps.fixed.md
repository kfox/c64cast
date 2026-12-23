- **`scripts/diags/run_and_capture.py` no longer records audio that plays
  fast.** Buffers the capture device dropped were missing from the WAV, which
  sounded like a tempo bug in c64cast. They are now recorded as silence, and
  the run prints how much was filled and warns when the WAV is shorter than
  requested. The other diagnostic tools that record through ffmpeg do the same,
  except `capture_fidelity_probe.py`, which measures the drops.
