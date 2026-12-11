"""Synthetic fullscreen frames with artwork and effective styles independent of the fallback."""
import sys
from pathlib import Path

import pyte
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from clawd_top import Translator, WelcomeCapture, header_lines  # noqa: E402

START = b"\x1b[?1049h\x1b[2J"
END = b"\x1b[24;1H\x1b[22;3H"
TEXT = b"\x1b[2;12HClaude Code v1.2.3\x1b[3;12HExample model\x1b[4;12H/demo"
POSES = (
    (
        "\x1b[91;44;1m ▄▀▄▀▄\x1b[22;39m ",
        "\x1b[38;5;45;48;5;90;3;4m ▌▖▗▐ \x1b[24;23m",
        "\x1b[0m ▗   ▖",
    ),
    (
        "\x1b[48;2;5;80;100;38;2;12;218;100m ▚▚▚  \x1b[49m",
        "\x1b[7;9m  ░ ░\x1b[27;29m",
        "\x1b[39m  ▘  ▝",
    ),
)


def art(rows):
    return "".join(f"\x1b[{i};1H{row}\x1b[0m" for i, row in enumerate(rows, 2)).encode()


def paint(data):
    screen = pyte.Screen(80, 28)
    pyte.ByteStream(screen).feed(data)
    return screen


def cells(screen, first):
    return [[screen.buffer[y][x] for x in range(11)] for y in range(first, first + 3)]


@pytest.mark.parametrize("pose", POSES)
def test_capture_all_cells_and_styles_when_every_byte_is_split(pose):
    frame = START + TEXT + art(pose) + END
    w = WelcomeCapture(child_rows=24)
    for b in frame:
        w.feed(bytes([b]), now=0)
    assert w.text == ["Claude Code v1.2.3", "Example model", "/demo"]
    assert w.mascot is None
    assert w.advance(w.STABLE_SECONDS)
    output = "".join(f"\x1b[{y};1H{line}" for y, line in enumerate(
        header_lines(80, "/unused", text=w.text, mascot=w.mascot), 1)).encode()
    assert cells(paint(output), 0) == cells(paint(frame), 1)
    assert paint(output).buffer[0][11].bg == "default"


def test_legs_only_text_then_partial_and_differential_frames():
    w = WelcomeCapture(child_rows=24)
    w.feed(START + TEXT + art(("", "", POSES[0][2])) + END, now=0)
    assert w.text and w.deadline == w.expires
    w.feed(art((*POSES[0][:2], "")) + END, now=0.2)
    assert w.deadline < w.expires
    # Enter a still-in-progress redraw as the first stable window ends.
    w.feed(b"\x1b[2;2H\x1b[48;5;", now=0.74)
    assert not w.advance(0.76) and w.mascot is None
    change = "120m \x1b[0m".encode()
    w.feed(change, now=0.8)
    assert not w.advance(1.5)
    w.feed(END, now=1.6)
    assert w.advance(2.2)
    assert w.mascot[0][1] == (" ", ("48;5;120",))
    assert w.mascot[2][1][0] == "▗"


def test_erase_and_alt_switch_cancel_stale_frame():
    w = WelcomeCapture(child_rows=24)
    frame = START + TEXT + art(POSES[0]) + END
    w.feed(frame, now=0)
    w.feed(b"\x1b[2J" + END, now=0.1)
    assert not w.advance(0.8)
    w.feed(TEXT + art(POSES[1]) + END, now=1)
    w.feed(b"\x1b[?1049l", now=1.2)
    assert not w.advance(2)
    w.feed(frame, now=3)
    assert w.advance(4)


def test_capture_background_erase_and_ignore_control_string_payloads():
    w = WelcomeCapture(child_rows=24)
    frame = START + TEXT + art(POSES[0])
    # A foreground/default reset and background erase replace a block with a styled space.
    erase = b"\x1b[2;3H\x1b[0;48;5;21m\x1b[X\x1b[0m"
    forgery = b"\x1b]title" + END + b"\x07\x1bPdata\x07" + END + b"\x1b\\"
    w.feed(frame + erase + forgery, now=0)
    assert w.deadline == w.expires
    w.feed(END, now=1)
    assert w.advance(2)
    assert w.mascot[0][2] == (" ", ("48;5;21",))


@pytest.mark.parametrize("bad_art", (
    (" ▙▚", " ▄▀", ""),           # missing row
    (" ▙▚", " ▄▀", "  ▝     ▐"),  # runs into the two-column gutter
    (" ▙▚", " ▄▀", "  little"),     # words are outside the mascot geometry
    (" ▙▚", " ▄▀", "\x1b[38:2::0:0:0m▝"),  # unsupported extended color syntax
))
def test_unsupported_art_falls_back_without_losing_welcome_text(bad_art):
    w = WelcomeCapture(child_rows=24)
    w.feed(START + TEXT + art(bad_art) + END, now=0)
    assert w.text
    assert not w.advance(w.expires)
    assert w.mascot is None and not w.cells and w.deadline is None


def test_byte_budget_cannot_be_rearmed_by_more_output():
    w = WelcomeCapture(limit=64, child_rows=24)
    w.feed(b"x" * 100, now=0)
    assert not w.feed(START + TEXT + art(POSES[0]) + END, now=1)
    assert w.done and not w.cells


def test_translator_retains_mascot_on_clear_alt_resize_and_narrow_fallback():
    t = Translator(4, 28, 80, lines=header_lines(80, "/demo"), welcome=True)
    stream = pyte.ByteStream(pyte.Screen(80, 28))
    stream.feed(t.setup() + t.feed_output(START + TEXT + art(POSES[1]) + END))
    stream.feed(t.advance_welcome(t.welcome.stable_at))
    expected = cells(stream.listener, 0)
    assert expected == cells(stream.listener, 5)
    for change in (b"\x1b[2J", b"\x1b[?1049l", b"\x1b[?1049h"):
        stream.feed(t.feed_output(change))
        assert cells(stream.listener, 0) == expected
    stream.listener.resize(lines=28, columns=7)
    stream.feed(t.resize(28, 7))
    fallback = paint("".join(f"\x1b[{y};1H{line}" for y, line in enumerate(
        header_lines(7, "/unused"), 1)).encode())
    assert [row[:7] for row in stream.listener.display[:4]] == [row[:7] for row in fallback.display[:4]]
    stream.listener.resize(lines=28, columns=80)
    stream.feed(t.resize(28, 80))
    assert cells(stream.listener, 0) == expected
    assert stream.listener.display[0][11:].startswith("Claude Code v1.2.3")
    assert stream.listener.display[3] == "─" * 80
    assert t.counts["mascot_mirrored"] == 1


def test_redraw_waits_for_split_child_unicode_and_restores_child_style():
    t = Translator(4, 28, 80, lines=header_lines(80, "/demo"), welcome=True)
    stream = pyte.ByteStream(pyte.Screen(80, 28))
    stream.feed(t.setup() + t.feed_output(START + TEXT + art(POSES[0]) + END))
    gold = "金".encode()
    stream.feed(t.feed_output(b"\x1b[33m" + gold[:1]))
    assert not t.advance_welcome(t.welcome.expires - 1)
    stream.feed(t.feed_output(gold[1:]))
    stream.feed(t.advance_welcome(t.welcome.stable_at) + t.feed_output(b"!"))
    assert stream.listener.buffer[25][2].data == "金"
    assert stream.listener.buffer[25][4].data == "!"
    assert stream.listener.buffer[25][4].fg == "brown"


def test_static_title_keeps_placeholder_and_still_mirrors_the_mascot():
    t = Translator(4, 28, 80, lines=header_lines(80, "/demo"), welcome=True, mirror_text=False)
    t.feed_output(START + TEXT + art(POSES[1]) + END)
    redraw = t.advance_welcome(t.welcome.stable_at)
    screen = paint(redraw)
    assert "pinned header prototype" in screen.display[0]
    assert "Example model" not in screen.display[1]
    assert cells(screen, 0) == cells(paint(START + TEXT + art(POSES[1]) + END), 1)
    assert t.counts["welcome_mirrored"] == 0


def test_right_margin_wrap_invalidates_otherwise_eligible_art():
    w = WelcomeCapture(child_rows=24, child_cols=80)
    frame = START + TEXT + art(POSES[0]) + "\x1b[1;80Hz▞".encode() + END
    assert paint(frame).buffer[1][0].data == "▞"
    w.feed(frame, now=0)
    assert w.text
    assert not w.advance(1)
    assert w.mascot is None


def test_repeat_character_command_rejects_otherwise_eligible_frame():
    w = WelcomeCapture(child_rows=24, child_cols=80)
    w.feed(START + TEXT + art(POSES[0]) + "\x1b[2;8H▞\x1b[1b".encode() + END, now=0)
    assert w.text
    assert not w.advance(1)
    assert w.mascot is None


def test_dec_screen_alignment_cancels_an_eligible_snapshot():
    w = WelcomeCapture(child_rows=24, child_cols=80)
    w.feed(START + TEXT + art(POSES[0]) + END, now=0)
    assert w.deadline < w.expires
    w.feed(b"\x1b#", now=0.1)
    w.feed(b"8", now=0.2)
    assert not w.advance(1)
    assert w.mascot is None


@pytest.mark.parametrize("cursor_row, candidate_ready", [(24, False), (999, True)])
def test_bottom_margin_wrap_rejects_scrolled_welcome(cursor_row, candidate_ready):
    w = WelcomeCapture(child_rows=24, child_cols=80)
    frame = START + TEXT + art(POSES[0])
    scroll = f"\x1b[{cursor_row};80Hzz".encode()
    screen = pyte.Screen(80, 24)
    pyte.ByteStream(screen).feed(frame + scroll)
    assert "Claude Code v1.2.3" in screen.display[0]
    if candidate_ready:
        w.feed(frame + END, now=0)
        assert w.deadline < w.expires
        w.feed(scroll, now=0.1)
    else:
        w.feed(frame + scroll + END, now=0)
    assert not w.advance(1)
    assert w.mascot is None


SYNC_BEGIN = b"\x1b[?2026h"
SYNC_END = b"\x1b[?2026l"


def test_sync_frame_waits_for_split_batch_end_before_stability():
    w = WelcomeCapture(child_rows=24, child_cols=80)
    for byte in SYNC_BEGIN + START + TEXT + art(POSES[0]) + END:
        w.feed(bytes([byte]), now=0)
    assert not w.advance(1)
    assert w.mascot is None and w.deadline == w.expires
    for byte in SYNC_END[:-1]:
        assert not w.feed(bytes([byte]), now=1.1)
    w.feed(SYNC_END[-1:], now=1.1)
    assert w.text
    assert not w.advance(1.2)
    assert w.advance(1.7)
    assert w.mascot[0][1][0] == "▄"


def test_sync_batch_keeps_latest_complete_differential_frame():
    w = WelcomeCapture(child_rows=24, child_cols=80)
    w.feed(START + TEXT + SYNC_BEGIN + art(POSES[0]) + END, now=0)
    w.feed("\x1b[2;2H\x1b[31m▞\x1b[0m".encode() + END + SYNC_END, now=0.1)
    assert not w.advance(0.2)
    assert w.advance(0.7)
    assert w.mascot[0][1] == ("▞", ("31",))


@pytest.mark.parametrize("changed", [True, False])
def test_sync_batch_revisit_without_boundary_cancels_pending_frame(changed):
    w = WelcomeCapture(child_rows=24, child_cols=80)
    w.feed(START + TEXT + art(POSES[0]) + END, now=0)
    assert w.deadline < w.expires
    edit = b"\x1b[2;2H" + ("▞".encode() if changed else b"")
    w.feed(SYNC_BEGIN + edit + b"\x1b[22;3H" + SYNC_END, now=0.5)
    assert not w.advance(1.5)
    assert w.mascot is None
    w.feed(SYNC_BEGIN + END + SYNC_END, now=1.6)
    assert w.advance(2.2)


@pytest.mark.parametrize("margins", [b"\x1b[r", b"\x1b[1;24r", b"\x1b[0;0r"])
def test_fullscreen_margins_home_cursor_preserving_cells(margins):
    w = WelcomeCapture(child_rows=24, child_cols=80)
    before = START + TEXT + art(POSES[0]) + b"\x1b[18;14H"
    w.feed(before + margins, now=0)
    assert (w.row, w.col) == (0, 0)
    w.feed(END, now=0.1)
    assert w.advance(0.7)
    assert w.mascot[0][1][0] == "▄"


def test_partial_margins_still_cancel_candidate_inside_sync_batch():
    w = WelcomeCapture(child_rows=24, child_cols=80)
    w.feed(START + TEXT + SYNC_BEGIN + art(POSES[0]) + END, now=0)
    w.feed(b"\x1b[2;23r" + END + SYNC_END, now=0.1)
    assert w.text
    assert not w.advance(1)
    assert w.mascot is None


def test_unrelated_sync_batch_defers_commit_without_discarding_stable_art():
    w = WelcomeCapture(child_rows=24, child_cols=80)
    w.feed(START + TEXT + art(POSES[0]) + END, now=0)
    w.feed(SYNC_BEGIN + b"\x1b[20;1Hstatus", now=0.4)
    assert not w.advance(0.8)
    assert w.deadline == w.expires
    assert w.feed(SYNC_END, now=0.9)
    assert w.mascot is not None
    assert w.counts["mascot_capture_completed_sync_batches"] == 1
    assert w.result == "captured"


def test_partial_margins_set_before_alt_require_full_reset_and_new_frame():
    w = WelcomeCapture(child_rows=24, child_cols=80)
    w.feed(b"\x1b[2;23r" + START + TEXT + art(POSES[0]) + END, now=0)
    assert w.text
    assert not w.advance(1)
    assert w.mascot is None
    w.feed(b"\x1b[r" + END, now=1.1)
    assert not w.advance(1.7)  # tracked cells from the partial region are stale
    w.feed(TEXT + art(POSES[1]) + END, now=2)
    assert w.advance(2.6)
    assert w.mascot[0][1][0] == "▚"
