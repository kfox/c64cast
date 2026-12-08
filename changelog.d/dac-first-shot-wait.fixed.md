- **A video with DAC sound and `hardware_palette` no longer waits out a 4 s
  limit before it starts.** The wait for the first shot's colors needed 2 s of
  decoded video, more than the DAC path reads ahead while the sound is held.
  The colors are now fitted to the frames already read.
