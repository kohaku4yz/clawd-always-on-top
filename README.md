# clawd-always-on-top

> Dario doesn't know his Claude is always on top.

Keep the Clawd mascot and welcome header visible while fullscreen Claude Code scrolls below them.

![Six pinned Clawd headers: Original, Milk, Yuzu, Matcha, Sky, and Lavender](docs/demo/mascot-color/palette-showcase.png)

The six colors were captured in isolated terminal sessions. The path shown is a synthetic demo path.

## Run

Use Linux or WSL2 with Python 3.10+ and Claude Code configured for fullscreen (`/tui fullscreen`).

```sh
git clone https://github.com/kohaku4yz/clawd-always-on-top.git
cd clawd-always-on-top
python3 clawd_top.py -- claude
```

To recolor the pinned mascot, pass a quoted six-digit HEX value.

```sh
python3 clawd_top.py --mascot-color '#E8E8E8' -- claude
```

Truecolor uses the exact RGB value. ANSI and 256-color terminals use the nearest reference palette entry,
and terminal themes can affect how those entries look. Original follows the native terminal color. The override applies to the pinned copy of the
mascot. Claude Code draws its own mascot below it.

| Color | HEX |
| --- | --- |
| Original | `#D77757` on the reference truecolor terminal |
| Milk | `#E8E8E8` |
| Yuzu | `#F2D36B` |
| Matcha | `#A6C98A` |
| Sky | `#8ECBE8` |
| Lavender | `#B9A0E8` |

## What stays pinned

![Side-by-side synthetic PTY demonstration. Output advances in both terminals while the Clawd header stays fixed on the right.](docs/demo/synthetic-scroll.gif)

The demo uses the bundled fake child. The wrapper reserves four rows above the child's terminal,
translates cursor positions and mouse reports, and restores the terminal on exit. Use `--static-title`
to keep the placeholder title, or `--help` to see all options. The wrapper uses only Python's standard
library and sends no telemetry.

## Compatibility

This is an alpha tested with Claude Code 2.1.296 fullscreen on Windows Terminal and WSL2. Classic
mode is unsupported. The pinned header captures the startup layout once. Later model changes and
mascot animation are outside that snapshot. Narrow terminals or unsupported startup layouts use
fallback art. History scrolls inside Claude Code. Other versions and other terminals remain
unverified.

## Tests

```sh
uv run --no-project --with pyte==0.8.2 --with pytest==9.2.0 python -m pytest -q tests/
```

The tests use synthetic input and a real PTY with a fake child. They require no Claude Code
installation, credentials, or model requests.

## License

[MPL-2.0](LICENSE) © kohaku4yz.

See [third-party notices](THIRD-PARTY.md) for the Clawd artwork, Claude Code branding, and demo images.
