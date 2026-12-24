# assets/logos/

Plain-text PETSCII art for the `logo` overlay. Each file is a multi-line
text block that gets blitted into screen/color RAM at a corner or at an
explicit row/col.

## Example

```toml
[[scenes.overlays]]
type = "logo"
file = "assets/logos/ccug.txt"
corner = "bottom-left"
fg_color = "white"
```

## Format

- One row per line, max 40 chars wide (anything longer is clipped).
- Save the file as UTF-8. Use printable ASCII for letters and digits, and the
  characters U+0080 to U+00FF as raw screen codes for graphics (U+00A0 solid
  block, U+00AE top-left arc, etc.).

The overlay uses the helper `overlays/__init__.py:art_to_screen()` to
translate characters to screen codes, then writes the result via the
delta-cache so static logos generate ~0 traffic after the initial paint.
