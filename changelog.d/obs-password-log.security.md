- **The OBS WebSocket password is no longer written to the log.** Connecting the
  `obs_status` overlay logged it in plain text, on the terminal and in the
  `--log-file`, at the default verbosity. If you have shared such a log, change
  the password in OBS.
