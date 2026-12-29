---
number: 5
---

# Going Further

Everything so far has been about one Commodore, running by itself. This
chapter is about the ambitious end of c64cast: several machines working as
one screen, playing a playlist live like an instrument, and connecting the
Commodore to the modern lighting ecosystem. None of it is necessary. All of
it is fun.

## Driving Several Commodores at Once

One c64cast process can run any number of Commodores simultaneously, each
with its own connection, its own audio, and its own playlist. Together they
become a video wall.

The arrangement has one master file listing the systems, and one ordinary
configuration file per machine:

```toml
# master.toml
[ensemble]
systems = [
    { name = "left",   config = "left.toml"   },
    { name = "middle", config = "middle.toml" },
    { name = "right",  config = "right.toml"  },
]

[interstitial]
duration_s = 3.0
```

```bash
c64cast --config example:ensemble/master
```

Two things are worth knowing before you build one.

**The order of `systems` is meaningful.** It describes the physical left-to-
right arrangement of the screens. c64cast uses it to spread content across
the wall, so listing them out of order produces a wall that is out of order.

**Each system file works on its own.** Every entry in `systems` points at a
complete, standalone configuration, so you can debug one screen in isolation
with `--config left.toml` before asking three of them to cooperate.

Settings in the master file cascade down to the individual systems, filling
in anything they have not set for themselves. That way the interstitial
style, the color pipeline and the control settings are written once rather
than three times.

The real reward is coordination. c64cast can treat the whole wall as a
single canvas: a `big_text` message scrolls off the right edge of one screen
and onto the left edge of the next, arriving as one continuous line of
letters across three physical Commodores.

## Playing c64cast Live

A running playlist can be driven from a MIDI controller, which turns
c64cast into something closer to a performance instrument than a media
player.

```toml
[midi_control]
enabled = true
port = ""
osd = "bottom"
```

With a controller connected you can jump between scenes, cycle styles, pause
and scrub video in place, set loop points and trigger them from drum pads,
and turn knobs that adjust the color pipeline live: dithering, palette,
motion smoothing, and any parameter of the current generator or effect. The
`osd` setting puts a brief readout on the Commodore's screen as you turn
something, so you can see what you are changing without looking away.

Leaving `port` empty opens the first MIDI input c64cast finds. If you have more
than one, put part of your controller's name there: `port = "launchpad"`.

> [!TIP]
> There is more here than one section can cover: a tempo and beat grid, a
> clip-launch grid with lit pads on controllers that support it, and a layerable
> effect chain. You can also drive the whole thing from a phone across the room —
> that is [The Browser Console](#the-browser-console), later in this chapter. The
> [Programmer's Reference Guide](https://github.com/kfox/c64cast/tree/main/docs/reference)
> documents each in full, and its
> [Performance Card](https://github.com/kfox/c64cast/tree/main/docs/card)
> is two printed pages of the same thing for the desk beside your controller.

## Mapping Your Controller

Every pad, knob and fader sends a numbered MIDI message. Mapping is deciding
what c64cast does when each one arrives. There are three ways to do it:

- **In the browser console**, where you press a control and pick what it does.
  This is the easiest, and it covers every action.
- **With a wizard in the terminal**, for the commonest actions.
- **By hand**, in your playlist file, when a mapping belongs to one show and not
  to the controller.

The first two save the same profile, so you can start with one and carry on with
the other. Entries you write yourself are added on top.

You need the `midi` feature, and `wizard` for the terminal wizard. `[all]` in
Chapter 1 already installed both. You do not need the Commodore: all of this can be done with the
controller and a computer.

### Before You Start

A few settings on the controller itself, usually changed in its maker's editor
program, save trouble later:

- **Pads and buttons should be *momentary***: on while you hold them, off when
  you let go. Send notes if you can: c64cast can light only pads that send
  notes, and a clip's `pad` cannot be a control change (CC). A button that sends
  a CC works otherwise: a value of 64 or more is the press, and anything lower
  is the release.
- **A *latching* CC button** sends 127 on one press and 0 on the next. If yours
  cannot be made momentary, it needs one extra setting, `latching = true`. The
  console and the wizard add it for you.
- **Knobs and faders should send CCs with absolute values**, 0 at one end and
  127 at the other.
- **An endless encoder set to relative** is good for one job, scrubbing a video.
  For anything else, set it to absolute.
- **Every control needs its own number.** Two pads sending the same note are the
  same pad as far as c64cast can tell.

### Map It in the Browser Console

Connect the controller to the computer that runs c64cast. That may not be the
one you are looking at: the console on a phone maps the controller plugged into
the host. Start the console as in [The Browser Console](#the-browser-console),
and open its **MIDI** tab.

1. **Pick the controller**, if more than one is listed. If you connected it just
   now, press **Look again**.
2. **Press Learn, then a button**, or turn a knob. The console says what it
   heard, such as `Note 36` or `CC 21, a knob`. For a button that sends a CC, it
   may ask whether your finger is off it, or have you tap it once more. That is
   how it tells a momentary button from a latching one.
3. **Choose an action.** Fields for whatever the action needs appear below it: a
   parameter for a knob, a scene number, a slot. Scenes count from 0.
4. **Press Add mapping**, then go on to the next control. Learning continues
   until you press **Stop learning** or leave the tab.
5. **Press Save.** Nothing is kept until you do.

Everything the controller already does is in the **Mappings** list, where you can
edit or remove it. **Enter by hand** adds a control by its number, for a
controller that is not connected. **Pad lights** sets the colors for a controller
whose pads can be lit by notes.

A show reads its mappings when it starts. If one is running when you save, the
console offers to restart it. If the selected configuration would not use the
profile, for example because `[midi_control]` is off, the tab says so.

> [!NOTE]
> A running show may already be using the controller. The console asks before it
> takes over. While you learn, the show keeps playing but ignores the
> controller, and it answers again when you stop.

### Let the Wizard Learn It

To do it in a terminal instead, connect the controller, close any other program that is using it, and run:

```bash
c64cast --midi-setup
```

It goes through these steps, and you can skip any of them:

1. **The port.** Pick your controller, if more than one MIDI input is connected.
2. **Transport buttons.** For each of play, stop, record, rewind, fast-forward,
   loop and the on-screen display, answer `y` and press the button you want, or
   `n` to go on to the next. These work on a video scene, apart from the last.
   For a button that sends a CC, the wizard may ask whether your finger is off
   it, or have you press it once more. That is how it tells a momentary button
   from a latching one.
3. **Knobs and faders.** Answer `y`, then sweep one all the way from end to end.
   Repeat for each, and answer `n` when you have done them all.
4. **What each knob does.** Pick a target for each from a list. The names
   beginning `mode.` adjust the color pipeline, `effect.` the first effect,
   `source.` the generator, and `scene.` an oscilloscope.
5. **Scene-jump pads.** Press a pad, then type the number of the scene it should
   jump to. The first scene in the playlist is 0.
6. **Review.** Remove anything that came out wrong, then choose **Save these**.
   CC buttons are marked `(momentary)` or `(latching)`, except rewind and
   fast-forward, which do not take the `latching` setting.
7. **Pad lights.** If your controller has pads that can be lit by notes, pick the
   output port that lights them.

As it learns each control, it prints what the control sent:

```
    learned note 36 → transport.play_pause
    learned cc 20 → transport.stop (latching)
    learned CC 21 (absolute knob)
```

The result is saved as a *profile* for that controller. Any playlist with
`[midi_control]` enabled picks it up when that controller is connected, so
there is nothing to copy into your files.

> [!NOTE]
> Running the wizard again for the same controller replaces the mappings saved
> before, the ones from the browser console included, so learn everything you
> want in one sitting. Leaving without saving keeps the old ones. To change one
> mapping and keep the rest, use the console.

### What You Map by Hand

The console offers all of these, and the wizard offers none of them. To keep one
in your playlist file instead, write it as a short entry:

| To do this | Use the action | And add |
|---|---|---|
| Skip to the next scene | `skip` | |
| Change the scene's style | `cycle_style` | |
| Pause or resume the show | `toggle_pause` | |
| Tap the tempo | `tempo_tap` | |
| Switch an effect on or off | `fx_toggle` | `slot`, counting from 0 |
| Recall a video loop, or save it with **Stop** held | `loop_slot` | `slot`, counting from 1 |
| Save a look | `look_save` | `slot`, counting from 1 |
| Recall a look | `look_recall` | `slot`, counting from 1 |

Clips have a shorter way: give the clip itself a `pad` number, as in the
example below. Joystick and mouse mappings have
[their own section](#playing-the-machine-from-your-pads).

### Finding a Control's Number

An entry needs the number the control sends. In the browser console, press
**Learn** on the **MIDI** tab and touch the control. Cancel instead of adding a
mapping, and nothing is saved. In a terminal, the wizard will tell you:

1. Run `c64cast --midi-setup` and answer `n` until it asks
   **Learn scene-jump pads?** Answer `y` to that, and to the next question.
2. Press the pad, or sweep the knob from end to end. Type `0` when it asks for a
   scene, and it prints a line such as `learned note 60 → jump scene=0`. The
   part you want is `note 60`. A CC button's line also ends in `(momentary)` or
   `(latching)`; ignore that for a knob.
3. Repeat for each control, writing the numbers down.
4. At the review, choose **Discard all**. Nothing is saved, and a profile you
   made earlier is left alone.

If you have a checkout of the source, there is a quicker way. This prints every
message as it arrives, with the text to paste, and a summary when you press
<kbd>CTRL</kbd>+<kbd>C</kbd>:

```bash
uv run python scripts/diags/midi_monitor.py
```

### Writing an Entry

An entry says which message to listen for, and what to do about it:

```toml
[[midi_control.cc_map]]
type = "note"           # a pad; "cc" for a knob or fader
number = 48             # the number you found
action = "tempo_tap"
```

For a knob, the action is `param` and the `target` is what it turns:

```toml
[[midi_control.cc_map]]
type = "cc"
number = 21
action = "param"
target = "mode.dither_strength"
```

The knob's full travel is fitted to whatever range the target has. Where a
target is a list of choices rather than an amount, a knob picks from the list
and a pad steps through it. Turning a knob whose target the current scene does
not have does nothing, so one mapping can serve a whole playlist. Every target
is listed in the Reference Guide's
[live targets appendix](../reference/25-appendix-f-live-targets.md).

A button that sends a CC is written like a pad, with `type = "cc"`. If it is a
latching one, add `latching = true`, or it will act only on every other press:

```toml
[[midi_control.cc_map]]
type = "cc"
number = 20
action = "skip"
latching = true         # 127 on one press, 0 on the next
```

Leave `latching` out for `transport.rw`, `transport.ff`, `joystick` and
`mouse_button`, which last while you hold them. There a latching button starts
it on one press and ends it on the next.

A transport button that sends MMC, or a program change, never says when you let
go either. Mapped to `transport.rw`, `transport.ff` or a clip with
`launch = "gate"`, it also starts on one press and ends on the next.

> [!WARNING]
> c64cast comes with a few mappings of its own: notes 36 to 39 skip, change
> style, pause and return to the first scene, and notes 40 to 55 jump to scenes.
> Your first `cc_map` entry switches **all** of them off. Add back the ones you
> want. What the wizard learned stays on, and where the two disagree about a
> control, your entry wins.

### A Worked Example

Say you have a pad grid with a row of knobs, and the numbers you found are notes
60 to 65 for six pads and CCs 21 to 23 for three knobs. This file puts two clips
on the first two pads, an effect switch on the third, tempo on the fourth, skip
and pause on the last two, and something to turn on each knob:

```toml
[midi_control]
enabled = true

[performance]
bpm = 120.0

[[performance.clips]]
slot = 1
type = "generative"
source = "tunnel"
pad = 60                # fires on the next bar

[[performance.clips]]
slot = 2
type = "generative"
source = "fire"
pad = 61
launch = "gate"         # plays only while you hold the pad

[[midi_control.cc_map]]
type = "note"
number = 62
action = "fx_toggle"
slot = 0                # the first effect

[[midi_control.cc_map]]
type = "note"
number = 63
action = "tempo_tap"

[[midi_control.cc_map]]
type = "note"
number = 64
action = "skip"

[[midi_control.cc_map]]
type = "note"
number = 65
action = "toggle_pause"

[[midi_control.cc_map]]
type = "cc"
number = 21
action = "param"
target = "source.speed"

[[midi_control.cc_map]]
type = "cc"
number = 22
action = "param"
target = "effect.decay"

[[midi_control.cc_map]]
type = "cc"
number = 23
action = "param"
target = "mode.dither_strength"

[[scenes]]
type = "generative"
source = "plasma"
effects = ["trails"]    # what the third pad switches
duration_s = 0          # stay here until told otherwise
```

Change the numbers to yours, save it as `live.toml`, and check it before you
play it. This needs neither the controller nor the Commodore, and it names the first
entry it cannot use:

```bash
c64cast --config live.toml --doctor --skip-probe
```

You can also edit these entries in [the browser console](#the-browser-console),
in the *Source* tab of its editor. Its **MIDI** tab edits the controller's
profile and leaves the entries in your playlist files alone. A running show does
not pick up changed mappings of either kind; stop it and start it again.

### If a Control Does Nothing

Work down this list:

- **Is the right port open?** When the show starts, the log says
  `midi_control: opened MIDI port` and a name. If it is not your controller, set
  `port`.
- **Is another program holding the controller?** On some systems only one
  program can open it at a time.
- **Is the number right?** Many controllers have several banks or presets, and
  each sends different numbers.
- **Does this scene have that target?** `source.speed` does nothing during a
  video, and `effect.decay` needs an effect that has it.
- **Does it work only on every other press?** The button is latching. Add
  `latching = true` to its entry, tick **Latching button** on the console's MIDI
  tab, or run the wizard again.
- **Is something else using that note?** A clip's `pad` gives way to any other
  mapping of the same note, including the ones c64cast comes with.

### Playing the Machine From Your Pads

Your pads can play a game that a `launcher` scene is running. Each `joystick`
mapping holds one direction or the fire button for as long as the pad is down:

```toml
[[midi_control.cc_map]]
type = "note"
number = 60
action = "joystick"
input = "fire"   # up, down, left, right, fire, fire2, fire3
port = 2             # the joystick port; 2 is the default
```

This needs an Ultimate 64 on firmware 3.15 or newer, or a C64 Ultimate on 1.2.1
or newer, which can press keys and move joysticks on the machine for c64cast. On anything else the pad does
nothing, and the log says why.

An Ultimate 64 on firmware 3.16 or newer, or a C64 Ultimate on 1.2.1 or newer,
can also be given a mouse. An XY pad
moves the pointer like a trackpad, one `mouse_move` entry per axis, and a pad
mapped to `mouse_button` holds a mouse button:

```toml
[[midi_control.cc_map]]
type = "cc"
number = 1            # the cc your XY pad sends for X
action = "mouse_move"
axis = "x"

[[midi_control.cc_map]]
type = "cc"
number = 2            # and for Y
action = "mouse_move"
axis = "y"

[[midi_control.cc_map]]
type = "note"
number = 61
action = "mouse_button"
input = "left"        # left, right, middle
```

The mouse is on control port 1, so keep any `joystick` mappings on port 2.

## Controlling It From Other Things

MIDI is not the only way in.

**The Commodore's own keyboard works.** With no extra configuration, the
Commodore key shows the current scene in the next display mode, from
characters to bitmaps and round again, <kbd>CTRL</kbd>
skips to the next scene, and <kbd>SHIFT</kbd> cycles the current scene's
style — except under a `launcher` scene, where the keyboard belongs to the
game. The sound plays on through a change of mode, and the scene keeps the one you
chose until you quit.

<kbd>SPACE</kbd> pauses the show and a second tap resumes it, unless you turn on the
`[menu]` section: then it opens a menu on the Commodore itself for adjusting
the running scene, which is a pleasing thing to demonstrate. The menu's first
row is PAUSE, so <kbd>SPACE</kbd> and then <kbd>RETURN</kbd> pauses, and
<kbd>SPACE</kbd> resumes. In a display mode the menu can't be drawn over,
<kbd>SPACE</kbd> goes on pausing by itself.

On an Ultimate that includes `hires` and `mhires`, unless you ask for the
menu there:

```toml
[video]
use_reu_staged = false

[menu]
enabled = true
```

The price is some tearing in the colors of a moving `mhires` picture, and no
flicker blending. The Reference Guide has
[the details](../reference/07-inputs-and-outputs.md#the-on-c64-menu).

A pause freezes the picture and the sound where they are, and resuming picks
up from the same moment. The Commodore key works on the frozen picture too: each
press shows it in the next display mode, still paused. A `midi` or `asid` scene goes quiet while the player or
the host carries on, and the resume joins in where they have got to. A
`launcher` scene cannot be held that way, nor can a rare few SID tunes: pausing one stops it and clears the screen, and resuming starts
it again. The Commodore key resumes one of those, as there is no picture to
change; on an Ultimate <kbd>SPACE</kbd> does nothing there.

**A small web service** can be enabled with the `[control]` section,
offering endpoints to pause, resume, skip and reload. It is the practical
way to wire c64cast into a stream deck, a home automation system, or a
button by the door. Binding `host` to anything but loopback needs a `token`
set too — see the Reference Guide's [Locking It](../reference/07-inputs-and-outputs.md#locking-it)
for why and how.

**A browser** does all of that and a great deal more; it has
[its own section](#the-browser-console) below.

**Hand gestures** work if you have a webcam and the optional `vision`
feature: pinch to pause, swipe to skip, open hand to cycle. It is exactly as
silly and as delightful as it sounds.

**A hangup signal** picks up an edited playlist without interrupting playback,
which is useful for a long-running installation you want to change in place.
Send it with `kill -HUP`, and the new scenes start at the next scene boundary.
Settings that were fixed when c64cast started — the connection, the audio path,
the camera — still need a restart.

## The Browser Console

Everything so far has assumed you are at a terminal. You do not have to be.

```bash
c64cast --serve
```

This changes what the program *is*. Instead of running one playlist and
exiting, it becomes a host: it holds the Commodore and starts, stops and
switches shows when something asks it to. That something can be your phone.

It needs the `web` feature, which `[all]` in Chapter 1 already installed. On
startup it prints a link with its own password in it:

```
web console: open http://127.0.0.1:8123/api/login?token=…
```

Open that on any device on your network — replacing `127.0.0.1` with the
computer's own address — and the password is remembered on that device from then
on. Set `[web].host = "0.0.0.0"` if you want it reachable from a phone rather
than only from the machine it runs on.

> [!WARNING]
> Anyone holding that link can start, stop and edit shows, which means running
> whatever those files describe. Treat it as the password it is. To let somebody
> just *watch*, use the read-only link described at the end of this section.

### The Four Screens

**Session** is the host itself: which configuration is loaded, what the
Commodore is doing, every playlist the host can see, and buttons to start,
switch, reload and stop. Point it at your playlists once —

```toml
[web]
config_roots = ["~/shows"]
```

— and it lists everything in there. Leave `config_roots` empty and it uses
wherever you launched the host from.

**Configs** is an editor, and this is the part that saves the most typing. Pick
a file and you get a form: every setting the file changes, with the same
one-line explanation `--describe` prints, a control suited to its type — a
switch, a picker of exactly the values it accepts, a color field that draws the
sixteen C64 colors as swatches — and a `live` mark on the ones a running show
would pick up without restarting. Nothing is written until you press **Save**,
and a save that would produce a file that will not run is refused, with the
reason, and the file untouched.

You can add scenes here too: **Add scene** makes a blank one of the type you
pick, and **Duplicate** copies a scene you have already tuned, which is the
quick way to say "another clip like that one". There is still a *Source* tab
with the raw TOML for the few things a form cannot do — changing a scene's
`type`, editing an overlay, or keeping the comments you wrote by hand.

**Live** is the screen to have open while a show is playing. At the top is the
Commodore's own picture, in the browser. It is not c64cast's idea of the frame:
the Ultimate 64's FPGA taps the VIC's output directly and sends it over the
network, taking no C64 cycles, so it is what the machine actually painted —
right even for a game running under the launcher. Press **Watch** to start it
and **Stop** when you are done, because it is a couple of megabytes a second
while it runs.

> [!NOTE]
> The live picture is an Ultimate 64 feature. An Ultimate II+ is a cartridge in
> somebody else's C64 and has no VIC of its own to tap; a TeensyROM+ has no
> video path at all. Both say so in the panel rather than showing you a blank
> box. Everything else on this screen works on all three.

Below it: the tempo with a **Tap** button, pause, resume and skip, the clip
grid, the effect rack, the playlist with a tap to jump straight to any scene,
and **Tune** — the color pipeline, the generator's knobs, a scope's gain. Tune
shows what the *current scene* actually has, so it changes shape as the show
advances and never offers you a slider that does nothing.

**MIDI** is where a controller learns what to do:
[Map It in the Browser Console](#map-it-in-the-browser-console), earlier in this
chapter.

Live also works from the keyboard, so driving a set doesn't mean aiming a mouse
at a pad every time. Press **?** to show or hide the list on screen:

| Key | Does |
|---|---|
| Space | Pause / resume |
| `t` | Tap tempo |
| `n` | Skip to the next scene |
| `f` | Freeze / unfreeze the video |
| `l` | Toggle the A/B loop |
| `[` / `]` | Rewind / fast-forward, held |
| `1`–`8` | Launch that clip slot |
| `?` | Show or hide this list |

These are live everywhere on the screen except while a text field, a select or
a button has the caret or the focus — so tabbing to a button and pressing Space
still activates *that* button rather than pausing the show out from under you.

### Keeping What You Tuned

A run started from a terminal asks "save these changes?" as it exits. A host has
no terminal to ask on, so it asks here instead: under the Tune knobs is a record
of every color change since the show started, where it began and where it is
now, and one tap writes them into the configuration the show is running from.
**Discard** drops the offer and leaves the show alone.

It is a patch of the file rather than a rewrite, so anything else you edited in
the meantime survives. A change with nowhere to go — a palette tuned on a clip
your file does not contain — is listed as *runtime only* rather than written
somewhere it does not belong.

### Sharing It

To let somebody watch without handing over control, open **Session** and ask for
a read-only link. It follows the show and can do nothing else: no start, no
stop, no tuning, no edits. Hand that one out.

### If the Console Will Not Load

The console is built and shipped inside c64cast, so there is normally nothing to
install. If you are running from a checkout of the source rather than an
installed copy, the bundle may never have been built — the host says so at
startup and serves the older `/perf` page instead, which has no dependencies of
its own and covers the whole performance surface. `make web` builds the full
console, and that is the only part of c64cast that needs Node.

The [Programmer's Reference Guide](https://github.com/kfox/c64cast/blob/main/docs/reference/07-inputs-and-outputs.md)
documents every route and every panel in full.

## The LED Bridge

c64cast connects to the WLED lighting ecosystem in three separate
directions, all configured in one section:

```toml
[wled]
broadcast = "disabled"
listen = "disabled"
name = "c64cast"
```

**Broadcasting out.** Turn on `broadcast` and c64cast drives real LED
strips and matrices from the music the Commodore is playing. It takes the
level, per-voice notes and onsets straight from the SID and sends them to
your lights. Note what is absent: no microphone. The lighting is driven from
the actual synthesizer state rather than from a listening device, so it is
perfectly in time.

**Listening in.** Turn on `listen` and c64cast announces itself on the
network as a WLED device. The WLED phone app finds it, and Home Assistant
finds it, and from there the app's effects select your scenes and its
sliders adjust your live parameters. Controlling a Commodore 64 from a
lighting app that has no idea what it is talking to is a fine joke that
also happens to be useful.

**Receiving pixels.** The `wled` scene from Chapter 3 makes the Commodore
itself the LED matrix, receiving a live pixel stream from LedFx or xLights.

## Recording What You Made

Every time a scene starts, c64cast writes a complete description of it to
the log: the display mode, the color settings, the hardware, and where the
material came from, including a SID tune's real name and author from its
file header.

The record deliberately excludes your Commodore's address and any password,
because it is designed to be published. Run with `--log-file` to keep it:

```bash
c64cast --config my-playlist.toml --log-file run.log
```

Each entry is one line of JSON, so anything that reads JSON can turn it into a
video description. The repository carries a
[small script](https://github.com/kfox/c64cast/blob/main/scripts/scene_config_to_description.py)
that renders one as a pasteable block, if you would rather not write your own.

## Where To Go Next

You have reached the end of the guided part. From here:

- [**The Programmer's Reference Guide**](https://github.com/kfox/c64cast/tree/main/docs/reference)
  is the second volume: every scene, every knob and every register, with ten
  appendices, nine of them generated from the code. It is the book to open when you know what
  you want and need to know exactly what it is called.
- **`c64cast --list-examples`** lists the runnable demonstration of
  every scene and every overlay that ships inside c64cast (browsable
  [on GitHub](https://github.com/kfox/c64cast/tree/main/c64cast/examples)).
- [**`docs/architecture.md`**](https://github.com/kfox/c64cast/blob/main/docs/architecture.md)
  explains how it all works inside, and why certain things are the way they
  are.
- [**`docs/caveats.md`**](https://github.com/kfox/c64cast/blob/main/docs/caveats.md)
  is the collected hard-won knowledge about the hardware's sharper edges.

Thank you for reading. Go and put something strange on a Commodore.
