"""The header art against Claude Code 2.1.296's own logo: same cells, same colors per
color level. The reference cells were read from Claude Code's output on a pyte screen."""
import sys
from pathlib import Path

import pyte
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from clawd_top import TEXT_COL, color_level, header_lines  # noqa: E402

GLYPHS = [" ▐▛███▛█", "▝▜██████▀", " ▝▝   ▝▝"]
BLACK_BG = [range(2, 8), range(2, 7), range(0)]  # cells drawn on a black background: the eyes are holes in it
LEVELS = {  # env → (pyte body fg, pyte black bg)
    "truecolor": ({"COLORTERM": "truecolor", "TERM": "xterm-256color"}, "d77757", "000000"),
    "256": ({"TERM": "xterm-256color"}, "d78787", "000000"),
    "16": ({"TERM": "xterm"}, "red", "black"),
}


def render(env, cols=60):
    screen = pyte.Screen(cols, 4)
    stream = pyte.ByteStream(screen)
    for i, line in enumerate(header_lines(cols, "/work", env)):
        stream.feed(f"\x1b[{i + 1};1H{line}".encode())
    return screen


@pytest.mark.parametrize("name", LEVELS)
def test_cells_match_claude_code(name):
    env, fg, black = LEVELS[name]
    screen = render(env)
    for y, glyphs in enumerate(GLYPHS):
        row = screen.buffer[y]
        assert "".join(row[x].data for x in range(len(glyphs))) == glyphs
        for x, ch in enumerate(glyphs):
            if ch != " ":
                assert row[x].fg == fg, (y, x)
            assert row[x].bg == (black if x in BLACK_BG[y] else "default"), (y, x)
    assert screen.display[0][TEXT_COL:].startswith("Claude Code")
    assert screen.display[1][TEXT_COL:].startswith("/work")
    assert screen.display[3].startswith("─" * 60)


def test_color_level_follows_claude_codes_choice():
    assert color_level({"COLORTERM": "truecolor"}) == 3
    assert color_level({"COLORTERM": "24bit", "TERM": "xterm"}) == 3
    assert color_level({"TERM": "xterm-256color"}) == 2
    assert color_level({"TERM": "xterm"}) == 1
    assert color_level({}) == 1
