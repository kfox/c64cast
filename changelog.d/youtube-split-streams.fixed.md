- **YouTube links play without a JavaScript runtime.** YouTube often withholds
  or refuses the one format that carries picture and sound together, and the
  link then failed with "Requested format is not available" or a 403. c64cast
  now plays the separate picture and sound streams as one, at 360p where the
  site has it, and keeps the combined format as the fallback. `--doctor` still
  suggests a JavaScript runtime, which that fallback needs.
