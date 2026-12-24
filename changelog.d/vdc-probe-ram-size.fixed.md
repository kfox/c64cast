- **`scripts/diags/vdc_probe.py` reports 64 KiB of video RAM on a C128 that has
  it.** It could report 16 KiB, and its poke test could fail its readback,
  because the VDC was sent new data before it had stored the last byte. The
  other VDC diagnostic tools use the same code and get the same fix.
