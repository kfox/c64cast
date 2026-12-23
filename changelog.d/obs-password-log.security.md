- **The OBS WebSocket password is no longer written to the log.** Connecting the
  `obs_status` overlay printed it in plain text on the terminal, at the default
  verbosity. Releases before 0.5.0 also wrote it to the `--log-file`; later ones
  redacted it there. If you have shared such a log, change the password in OBS.
