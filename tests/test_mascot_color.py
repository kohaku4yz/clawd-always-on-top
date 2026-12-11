"""The RGB flag recolors displayed art without modifying the native capture or PTY."""
import fcntl
import os
import pty
import struct
import subprocess
import sys
import termios
from pathlib import Path

import pyte
import pytest

from test_native_mascot import END, POSES, START, SYNC_BEGIN, SYNC_END, TEXT, art, cells, paint

from clawd_top import Translator, header_lines, is_block, mascot_color_sgr, parse_mascot_color, render_cells


ROOT = Path(__file__).resolve().parents[1]
TRUE = {"TERM": "xterm-256color", "COLORTERM": "truecolor"}
MILK = (232, 232, 232)


@pytest.mark.parametrize("value,rgb", [("#e8E8e8", MILK), ("#000000", (0, 0, 0)), ("#FFFFFF", (255, 255, 255))])
def test_exact_hex(value, rgb):
    assert parse_mascot_color(value) == rgb


@pytest.mark.parametrize("value", ["E8E8E8", "#fff", "#E8E8E8FF", "#GG0000", "#E8E8E8 ", "\x1b[31m", "red"])
def test_invalid_cli_flag_fails_before_launch(value, tmp_path):
    marker = tmp_path / "ran"
    run = run_cli(["--mascot-color", value], f"from pathlib import Path; Path({str(marker)!r}).touch()")
    assert run.returncode == 2 and b"expected a color in '#RRGGBB' format" in run.stderr
    assert not marker.exists()


@pytest.mark.parametrize("level,rgb,fg,bg", [
    (3, MILK, "38;2;232;232;232", "48;2;232;232;232"),
    (2, MILK, "38;5;7", "48;5;7"),
    (2, (238, 238, 238), "38;5;255", "48;5;255"),
    (2, (95, 135, 175), "38;5;67", "48;5;67"),
    (2, (0, 0, 0), "38;5;0", "48;5;0"),
    (1, MILK, "37", "47"),
    (1, (255, 0, 0), "91", "101"),
])
def test_palette_mapping(level, rgb, fg, bg):
    assert mascot_color_sgr(level, rgb) == (fg, bg)


def render_header(mascot_color=None):
    out = b"".join(f"\x1b[{i};1H{line}".encode() for i, line in enumerate(
        header_lines(80, "/demo", TRUE, mascot_color=mascot_color), 1))
    return paint(out)


def test_static_art_preserves_styled_spaces_eyes_and_title():
    old, new = render_header(), render_header(MILK)
    for y in range(4):
        for x in range(80):
            c = old.buffer[y][x]
            expected = c._replace(fg="e8e8e8") if y < 3 and x < 11 and is_block(c.data) else c
            assert new.buffer[y][x] == expected


@pytest.mark.parametrize("pose", POSES)
def test_synced_native_snapshot_is_recolored_without_altering_child_or_stored_cells(pose, monkeypatch):
    for name, value in TRUE.items():
        monkeypatch.setenv(name, value)
    frame = START + SYNC_BEGIN + TEXT + art(pose) + END + SYNC_END
    original = Translator(4, 28, 80, lines=header_lines(80, "/demo", TRUE), welcome=True)
    custom = Translator(4, 28, 80, lines=header_lines(80, "/demo", TRUE, mascot_color=MILK),
                        welcome=True, mascot_color=MILK)
    raw = []
    for t in (original, custom):
        stream = pyte.ByteStream(pyte.Screen(80, 28))
        stream.feed(t.setup() + t.feed_output(frame + b"\x1b[34;47m"))
        stream.feed(t.advance_welcome(t.welcome.stable_at) + t.feed_output(b"child"))
        assert t.counts["mascot_mirrored"] == t.counts["welcome_mirrored"] == 1
        cell = stream.listener.buffer[25][2]
        assert (cell.data, cell.fg, cell.bg) == ("c", "blue", "white")
        raw.append(stream.listener)
    assert custom.welcome.mascot == original.welcome.mascot
    assert cells(raw[1], 5) == cells(raw[0], 5)
    for y in range(4):
        for x in range(80):
            c = raw[0].buffer[y][x]
            expected = c
            if y < 3 and x < 11 and is_block(c.data):
                expected = c._replace(bg="e8e8e8") if c.reverse else c._replace(fg="e8e8e8")
            assert raw[1].buffer[y][x] == expected
    assert custom.feed_output(b"more\x1b[0m") == original.feed_output(b"more\x1b[0m")


def test_reverse_preserves_a_default_displayed_background_and_does_not_recolor_spaces():
    art_cells = (("▞", ("7",)), (" ", ("7", "44")))
    screen = paint(render_cells(art_cells, mascot_color_sgr(3, MILK)).encode())
    block, blank = (screen.buffer[0][x] for x in (0, 1))
    assert block.reverse and block.fg == "default" and block.bg == "e8e8e8"
    assert blank.reverse and blank.fg == "default" and blank.bg == "blue"


def test_color_survives_static_title_clear_resize_and_narrow_fallback(monkeypatch):
    for name, value in TRUE.items():
        monkeypatch.setenv(name, value)
    t = Translator(4, 28, 80, lines=header_lines(80, "/demo", TRUE, mascot_color=MILK),
                   welcome=True, mirror_text=False, mascot_color=MILK)
    stream = pyte.ByteStream(pyte.Screen(80, 28))
    stream.feed(t.setup() + t.feed_output(START + TEXT + art(POSES[1]) + END))
    stream.feed(t.advance_welcome(t.welcome.stable_at))
    screen = stream.listener
    assert "pinned header prototype" in screen.display[0]
    assert screen.buffer[0][1].data == "▚" and screen.buffer[0][1].fg == "e8e8e8"
    for seq in (b"\x1b[2J", b"\x1b[?1049l", b"\x1b[?1049h"):
        stream.feed(t.feed_output(seq))
        assert screen.buffer[0][1].data == "▚" and screen.buffer[0][1].fg == "e8e8e8"
    screen.resize(lines=28, columns=7)
    stream.feed(t.resize(28, 7))
    assert screen.buffer[0][1].data == "▐" and screen.buffer[0][1].fg == "e8e8e8"
    screen.resize(lines=28, columns=80)
    stream.feed(t.resize(28, 80))
    assert screen.buffer[0][1].data == "▚" and screen.buffer[0][1].fg == "e8e8e8"


def run_cli(options, child):
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        return subprocess.run([sys.executable, str(ROOT / "clawd_top.py"), *options,
                               "--", sys.executable, "-c", child],
                              stdin=slave, capture_output=True, env={**os.environ, **TRUE}, timeout=8)
    finally:
        os.close(slave)
        os.close(master)


@pytest.mark.parametrize("passthrough", [False, True])
def test_valid_flag_is_visible_only_when_cli_draws_a_header(passthrough):
    options = ["--passthrough"] if passthrough else []
    run = run_cli([*options, "--mascot-color", "#e8E8e8"], "print('child marker')")
    assert run.returncode == 0 and b"child marker" in run.stdout
    assert (b"\x1b[38;2;232;232;232m" in run.stdout) == (not passthrough)
