---
number: 4
---

# Overlays, Color and Display

The last chapter was about *what* goes on the screen. This one is about how
it gets there: how a modern picture becomes something a 1982 graphics chip
can display, what choices you have along the way, and how to stack
information on top of whatever is playing.

## The Nine Display Modes

The VIC-II can arrange its screen in several ways, and each is a different
bargain between resolution and color. c64cast exposes nine, chosen with a
scene's `display` setting.

| Mode | Resolution | The trade |
|---|---|---|
| `mhires` | 160×200 | Four colors per 8×8 cell. Best for photographs and video |
| `hires` | 320×200 | Full resolution, but two colors per cell |
| `hires_edges` | 320×200 | Outlines only, white on black. Made for live cameras |
| `petscii` | 40×25 | Built from the Commodore's own characters |
| `mcm` | 80×50 | Multicolor characters, using an uploaded character set |
| `dmcm` | 160×200 | `mcm` with the characters redrawn every frame. Smooth video |
| `blank` | none | A solid canvas, for overlays to paint on |
| `kawari160` | 160×200 | Any color at any pixel. Needs a VIC-II Kawari and a TeensyROM+ or Ultimate II+ |
| `kawari320` | 320×200 | The same at full resolution. Best for slideshows |

How fast video plays depends on the mode and on the hardware driving it. The
Reference Guide charts the
[measured frame rates](../reference/06-under-the-hood.md#measured-frame-rates).

The quickest way to compare them is on your own picture: press the Commodore key
while a scene runs, and it carries on in the next mode. Chapter 5 has the rest of
the keys.

The important thing to understand about the C64 is that its color limits
are *spatial*, not global. All sixteen colors are available at once, but
only a few of them may appear within any one 8×8 block of pixels. Every
choice below is really a choice about how to spend that budget.

**`mhires` is the default for good reason.** Halving the horizontal
resolution buys four colors per cell instead of two, and for photographic
material that is overwhelmingly the better trade. Use it unless you have a
reason not to.

**`hires` keeps every pixel** and spends the color budget instead. It suits
line art, text, diagrams and anything where a sharp edge matters more than a
hue.

**`petscii` builds the picture out of letters**, picking a character by how
bright each cell is and a color by its hue. The result is unmistakably a
Commodore, and because character modes shift far less data than bitmaps, it
runs at the machine's full frame rate.

**`dmcm` is for video that moves.** It redraws the Commodore's 256 characters
for every frame, so that together they make a 160×200 picture. That is 4 KB a
frame where `mhires` sends 10. On a TeensyROM+ with sound, it plays at 20
frames a second where `mhires` manages 15 on an NTSC machine and 12 on a PAL
one. The colors are coarser than
`mhires`: three are shared by the whole screen, and each cell adds one of the
first eight. If gradients look banded, try `dither_strength = 0.5` under
`[color]`.

**`kawari160` lifts the spatial limit altogether**, on a C64 whose VIC-II
is a Kawari. The Kawari draws a 160×200 picture of its own in which every
pixel may be any of the sixteen colors, with no cells at all, and the
sixteen themselves are fitted to each shot of a video, or to the video as a
whole through an Ultimate II+. It is a
choice you make by name, connected through a TeensyROM+ or an
Ultimate II+; `random` and
quick playback never pick it, and a scene that asks for it on any other
machine is skipped with a message saying why. The Kawari's own picture
hides the ordinary screen, so text overlays are not available on it.

**`kawari320` is the same idea at full resolution**, for photographs. Each
slide gets 320×200 pixels of any color and sixteen colors of its own, which
change together with the picture. Video plays in it too, but with sound it
manages only 8 to 10 frames a second through a TeensyROM+ and 3 to 4 through an
Ultimate II+, about half what `kawari160` does, so
choose it when detail matters more than motion. Letterboxed video is the
faster kind, since the black bars are not sent again. Setting
`sample_rate = 8000` under `[audio]` gains one or two frames a second on a
TeensyROM+, for duller sound.

**Kawari firmware 1.20 makes both faster.** It adds a processor to the
Kawari, and c64cast has it unpack compressed pictures, so less has to cross
the cable. With sound, `kawari160` then plays video at 20 to 28 frames a
second through a TeensyROM+ and 12 to 13 through an Ultimate II+, and
`kawari320` at 12 to 15 and 8 to 10. There is nothing to turn on.

![Figure 4-1. One frame, rendered in four different display modes.](img/fig-4-1-modes.png)

## Color, and How It Is Chosen

Between the source picture and the screen sits a color pipeline, configured
once in the `[color]` section as the show's default — any scene can override
part of it, below:

```toml
[color]
auto_fit = true
dither = "auto"
dither_strength = 0.1
color_match = "auto"
motion_smoothing = "auto"
```

**`auto_fit`** stretches contrast and saturation to suit the source. Real
footage is rarely made for a sixteen-color palette, and letting c64cast fit
the material to the palette first makes a large difference. It is on by
default.

**`dither`** trades spatial noise for apparent color. Without it, a gentle
sky gradient becomes visible bands; with it, the eye blends neighboring
pixels back into the missing shades. Choices are `ordered`, `blue_noise`,
`floyd-steinberg`, `atkinson` and `none`.

**`color_match`** decides what "the nearest color" means. `perceptual`
measures distance the way human vision does, which usually looks better;
`rgb` is a cruder measure that is occasionally more faithful to a specific
palette.

**`motion_smoothing`** applies only to `mhires`. Because that mode picks
four colors per cell per frame, a cell whose contents change can flicker as
its palette is re-chosen. Smoothing damps that at the cost of slight
after-images. `"auto"` uses `0.3` for video and `0.1` for everything else.
Raise it for calm footage; lower it for fast motion.

**`input_smoothing`** applies to `mhires` and `dmcm`. It steadies film grain on
still areas by blending each unmoving pixel with its recent past, and leaves
moving pixels alone. `"auto"` turns it on for video; `0` turns it off.

**`sharpen`** applies to `mhires` and `dmcm`. It crisps soft footage by
sharpening its edges, at the cost of a little extra shimmer along them. For
video, `"auto"` uses `0.6` on `dmcm` and `0.3` on `mhires`, where it turns off
while a palette fitted to the source is showing. Other scenes are not
sharpened, and `0` turns it off. Lower it for a source that is already sharp;
on `mhires`, higher values make close-ups of faces look jagged and can tip
amber tones toward green.

**`flicker_tolerance`** is a different trick entirely: rather than avoiding
flicker, it puts it to work. Two screen pages alternate every video field, so
the eye fuses a cell's pair of hardware colors into a shade the sixteen-color
palette does not have — an old demo-scene technique, off by default because
it is a deliberate look rather than a fidelity upgrade. It needs a RAM Expansion
Unit, which an Ultimate has built in. Widening it past
`"clean"` puts a flashing image on screen at a rate inside the recognized
photosensitive-seizure band, so read
[caveats.md](https://github.com/kfox/c64cast/blob/main/docs/caveats.md#flicker-blending-flashes-at-2530-hz-and-cameras-cant-see-it)
before turning it up. It also does not survive being filmed at 30 fps — a
capture card records the flicker, not the fusion — so judge it in c64cast's
own `[preview]` window or a `[recording]` MP4, not a camera pointed at the
screen.
[The Programmer's Reference Guide](https://github.com/kfox/c64cast/blob/main/docs/reference/04-display-pipeline.md#blending-colors-the-vic-cannot-draw--flicker_tolerance)
has the mechanism and a diagram of it.

Most of these are set to `"auto"` out of the box, which is not a refusal to
choose but a decision made per scene: a still slideshow gets
`floyd-steinberg` dithering, while moving video gets `blue_noise`, because
error-diffusion crawls unpleasantly when the picture moves.

> [!TIP]
> c64cast can recommend a palette for a specific source. Run
> `c64cast --suggest-palette photo.jpg` and it analyzes the image
> and prints the C64 colors that represent it most faithfully, ranked. Feed
> those to `force_palette_colors` for a deliberately restricted look.

### Forcing a Palette

Setting `force_palette` restricts the picture to a chosen number of colors,
or to a specific list of them:

```toml
[color]
force_palette = true
force_palette_colors = [
  "black", "blue", "light blue", "white",
]
```

This is a deliberate stylistic effect rather than a fidelity improvement.
Four cold colors make everything look like a monitor from a submarine
film, and that is sometimes exactly what you want.

### Changing the Machine's Own Colors

An Ultimate 64 on firmware 3.15a or newer, or a C64 Ultimate on 1.2.1 or newer,
can do something no real Commodore can: show sixteen colors of c64cast's
choosing. So can a C64 whose VIC-II is a Kawari with a configurable palette.
There, each video and slideshow image gets a palette fitted to what it actually
contains, with black, white and the grays left alone. To keep the machine's own
colors instead:

```toml
[color]
hardware_palette = "off"
```

A sunset can spend its eleven free colors on oranges and reds instead of
making do with one orange and a brown. The machine's own palette comes back
before any scene that does not use the setting, and when c64cast exits.

The default, `"auto"`, quietly keeps the machine's palette on any other machine
or older firmware, and in a scene that uses `force_palette`, `flicker_tolerance`
or overlays, whose colored text could turn too dark to read. `"source"` insists:
it fits the colors under overlays too, warns where the machine can't do it, and
refuses a config that combines it with `force_palette` or `flicker_tolerance`.
[The Programmer's Reference Guide](https://github.com/kfox/c64cast/blob/main/docs/reference/04-display-pipeline.md#choosing-the-sixteen--hardware_palette)
has the details.

### Mixing Looks Across Scenes

Any `[[scenes]]` block can override part of `[color]` for itself alone, in a
`[scenes.color]` sub-table — the rest of that scene's color settings still
follow the show-wide `[color]` section:

```toml
[color]
dither = "blue_noise"          # the show's default look

[[scenes]]
type = "video"
file = "grayscale_reel.mp4"
display = "mhires"
  [scenes.color]
  force_palette = true
  force_palette_colors = [
    "black", "dark gray", "gray", "light gray",
  ]

[[scenes]]
type = "video"
file = "full_color_clip.mp4"
display = "mhires"
# no [scenes.color] here — uses the [color] default
```

This is how one playlist mixes a grayscale-forced video with an ordinary
full-color one, or any other combination, without a global `[color]` change
in between. Only the fields you set in `[scenes.color]` change; everything
else — including a field you deliberately set *back* to its default — still
does what you told it to.

## Overlays

An overlay is a decoration painted on top of a scene after the scene has
drawn itself. Overlays attach to a scene, several at a time, and paint in
the order you list them:

```toml
[[scenes]]
type = "slideshow"
name = "Photographs"
file = "~/Pictures"
duration_s = 120.0

  [[scenes.overlays]]
  type = "clock"
  row = 0
  fg_color = "white"

  [[scenes.overlays]]
  type = "scrolling_text"
  row = 24
  speed_cells_per_s = 6.0
  messages = [
    { text = "WELCOME", color = "yellow" },
    { text = "COFFEE AT ELEVEN", color = "cyan" },
  ]
```

`row` is the character row to paint on, counting from 0 at the top to 24 at
the bottom, regardless of the scene's display mode. Overlays occupy whole
rows, so keeping them at the top and bottom leaves the picture alone.

### What Is Available

Run `c64cast --list-overlays` for the current catalog. At the
time of writing it holds:

| Overlay | Shows |
|---|---|
| `big_text` | Enormous demo-scene letters sliding across the screen |
| `callsign` | Fixed text in a corner, for a booth or a station ID |
| `clock` | The time, and optionally the date |
| `countdown` | Time remaining until a date you set |
| `logo` | A block of PETSCII art loaded from a text file |
| `marquee` | One string, scrolling continuously |
| `network` | Local address, hostname and link latency |
| `obs_status` | The current OBS Studio scene and dropped-frame count |
| `rss` | A ticker fed from a news feed |
| `scrolling_text` | A row of messages, scrolling one after another |
| `spectrum_bitmap` | An audio spectrum at pixel resolution, on `mhires` |
| `spectrum_petscii` | An audio spectrum drawn as colored bars |
| `weather` | Temperature and conditions, polled in the background |

![Figure 4-2. A slideshow carrying a clock and a spectrum analyzer.](img/fig-4-2-overlays.png)

### Which Overlays Work Where

Not every overlay works on every display mode, because some paint characters
and some paint pixels. To see the whole matrix at once:

```bash
c64cast --compat
```

Two rules cover almost all of it. `big_text` takes over the entire display
while it scrolls, driving the hardware scroll registers directly, so it must
be the only overlay on its scene. And the spectrum analyzer comes in two
versions because character modes and bitmap modes need genuinely different
implementations: use `spectrum_petscii` on character modes and
`spectrum_bitmap` on `mhires`.

## Sound

Audio has two possible paths out of the Commodore, and they are not close in
quality.

The **`$D418` DAC** works on every machine. It abuses the SID's volume
register as a crude digital-to-analog converter, which is how digitized
sound was done on the C64 in period. Written the obvious way that gives four
bits, and c64cast can still do exactly that. Where it knows the chip, it does
something better by default: it parks all three voices as steady sources and
writes the whole register each sample — volume, filter mode, and the
voice-three switch — which lands on roughly 256 distinct output levels. They
are unevenly spaced, so the useful resolution is nearer six or seven bits
than eight, but it is a long way past four.

"Where it knows the chip" matters: those 256 levels are only as good as a
table that matches the silicon they come out of. The Ultimate's emulated SID
ships with one built in, so it gets the better path out of the box. A
physical SID — a chip in a socket, or any machine behind a TeensyROM —
plays through the plain 4-bit path until you run `--calibrate-dac` once to
measure your own chip; [the Programmer's Reference
Guide](https://github.com/kfox/c64cast/blob/main/docs/reference/05-sound-and-music.md#companding--dac_curve)
covers the measurement and what it needs (an audio capture of the C64's
output).

It still sounds rough, because it is still a volume register being wobbled
twelve thousand times a second, and that roughness is most of the charm. It
is the only path available on a TeensyROM, and the path used for microphone
and webcam audio everywhere.

The **Ultimate Audio sampler** is available on the C64 Ultimate, the Ultimate 64
and the Ultimate II+. It is a proper PCM sampler in the FPGA, entirely off the
C64's bus, and it sounds like a normal audio device. On an Ultimate II+ it comes
out of the cartridge's own audio jack, not the C64's.

```toml
[audio]
enabled = true
backend = "auto"
```

Left on `auto`, c64cast uses the sampler when the hardware has one and falls
back to the DAC otherwise. Set `backend = "dac"` to force the rough path
deliberately, which for some material is the more appropriate choice. On an
Ultimate II+ that works only beside `petscii` and `mcm`; in every other mode the
sampler plays anyway, with a warning.

> [!NOTE]
> Because the sampler is off the C64's bus, video scenes using it can run at
> the machine's full frame rate. Scenes streaming audio through the `$D418`
> DAC cap their frame rate lower, because both the audio and the picture are
> competing for the same memory bus. This is a hardware limit, not a
> software one.

You now know how the picture is made. The last chapter is about doing
larger things with it.
