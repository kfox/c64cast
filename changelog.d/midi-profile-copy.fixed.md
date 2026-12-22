- **A copy of a controller profile no longer hides the profile itself.** With
  `controller_profile = "auto"` and a second file for the same controller, such
  as a backup, a show could load the copy and ignore what `--midi-setup` had
  saved.
