"""WelcomeCapture: the text Claude Code draws beside its logo, mirrored into the header."""
import sys
from pathlib import Path

import pyte

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from clawd_top import Translator, WelcomeCapture, header_lines  # noqa: E402

B, E, OFF, G = "\x1b[38;5;174m", "\x1b[48;5;16m", "\x1b[39m\x1b[49m", "\x1b[38;5;246m"
# the shape Claude Code 2.1.296 emits: words placed with CHA, rows by CR LF
CC_LIKE = (
    "\x1b[?1049h\x1b[2J\x1b[H\x1b(B\r\n"
    f" {B}▐{E}▛███▛█\x1b[12G{OFF}\x1b[1mClaude\x1b[19GCode\x1b[22m\x1b[24G{G}v9.9.9\x1b[39m\x1b(B\r\n"
    f"{B}▝▜{E}█████\x1b[49m█▀\x1b[12G{G}Model\x1b[18G9\x1b[20Gwith\x1b[25Ghigh\x1b[30Geffort\x1b[37G·\x1b[39GPlan\x1b[39m\r\n"
    f"{B} ▝▝\x1b[7G▝▝\x1b[12G{G}/work/dir\x1b[22G·\x1b[24G/rc active\x1b[39m\r\n"
    "\r\n\x1b[5;1H────\r\n❯ "
).encode()
EXPECTED = ["Claude Code v9.9.9", "Model 9 with high effort · Plan", "/work/dir · /rc active"]


def test_reads_the_three_rows():
    w = WelcomeCapture()
    assert w.feed(CC_LIKE)
    assert w.text == EXPECTED


def test_split_at_every_byte():
    for cut in range(1, len(CC_LIKE)):
        w = WelcomeCapture()
        done = w.feed(CC_LIKE[:cut]) or w.feed(CC_LIKE[cut:])
        assert done and w.text == EXPECTED, cut


def test_clear_before_done_starts_over():
    w = WelcomeCapture()
    half = CC_LIKE.index("Model".encode())
    assert not w.feed(CC_LIKE[:half] + b"\x1b[2J\x1b[H")
    redraw = CC_LIKE[CC_LIKE.index(b"\x1b[H") + 3:].replace(b"v9.9.9", b"v9.9.8")
    assert w.feed(b"\r\n\r\n" + redraw + b"\x1b[24;1H")  # two rows lower, no alt-screen switch; ends at the prompt
    assert w.text[0] == "Claude Code v9.9.8"


def test_clear_drops_old_cells():
    w = WelcomeCapture()
    longer = CC_LIKE.replace(b"v9.9.9", b"v9.9.9-before")
    assert not w.feed(longer[:longer.index("Model".encode())] + b"\x1b[2J\x1b[H")
    assert w.feed(CC_LIKE[CC_LIKE.index(b"\x1b[H") + 3:].replace(b"v9.9.9", b"v1.2.3"))  # same place, shorter
    assert w.text[0] == "Claude Code v1.2.3"  # no "-before" left over from before the clear


def test_line_erase_drops_old_cells():
    w = WelcomeCapture()
    longer = CC_LIKE.replace(b"v9.9.9", b"v9.9.9-before")
    head = longer[:longer.index("Model".encode())]
    redo = b"\x1b[2;24H\x1b[Kv1.2.3\x1b[3;12H"  # partial redraw: erase the rest of row 2, a shorter version, back
    assert w.feed(head + redo + CC_LIKE[CC_LIKE.index("Model".encode()):])
    assert w.text[0] == "Claude Code v1.2.3"


def test_text_before_an_animated_logo():
    """Seen on Claude Code 2.1.296 (pyte outer terminal, fresh config): the first frame draws the 3 rows first and
    the logo in another animation pose, without ▐; a later frame draws ▐ one row lower; the rows aren't redrawn."""
    first = (
        "\x1b[?1049h\x1b[2J\x1b[H\r\x1b[11C\x1b[1B\x1b[1mClaude Code\x1b[24G\x1b[22m"
        f"{G}v9.9.9\r\x1b[1B\x1b[11CModel 9\r\x1b[1B\x1b[11C/work/dir\x1b[39m"
        f"\x1b[H\r\x1b[1B{B} ▝▝   ▝▝ {OFF}\x1b[24;1H\x1b[22;3H"
    ).encode()
    pose = f"\x1b[H\r\x1b[1B         \r\x1b[1C\x1b[1B{B}▐{E}▛\x1b[7G▛█{OFF}\x1b[24;1H\x1b[22;3H".encode()
    w = WelcomeCapture()
    assert w.feed(first) or w.feed(pose)
    assert w.text == ["Claude Code v9.9.9", "Model 9", "/work/dir"]


def test_waits_while_the_cursor_is_inside_the_rows():
    w = WelcomeCapture()
    head = CC_LIKE[:CC_LIKE.index("/work/dir".encode()) + 5]  # stops inside the third row
    assert not w.feed(head)
    assert w.feed(CC_LIKE[len(head):])
    assert w.text == EXPECTED


def test_unrelated_title_like_output_is_ignored():
    cases = [
        b"\x1b[2;12HClaude Code is great\r\n\x1b[12Gsecond row\r\n\x1b[12Gthird row\x1b[20;1H",  # no version
        b"\x1b[2;1HClaude Code v1.2.3\r\nsecond row\r\nthird row\x1b[20;1H",  # wrong column
        b"\x1b[2;12HClaude Code v1.2.3\r\n\x1b[12Gsecond row\r\n\x1b[12Gthird row\x1b[20;1H",  # no mascot cells
        f"\x1b[2;1H {B}▐{E}▛███▛█{OFF}\x1b[12GClaude Code is great\r\n\x1b[12Ga\r\n\x1b[12Gb\x1b[20;1H".encode(),  # no version
        f"\x1b[2;1H {B}▐{E}▛███▛█{OFF}\x1b[12GClaude Code v1.2.3 and more\r\n\x1b[12Ga\r\n\x1b[12Gb\x1b[20;1H".encode(),
        f"\x1b[9;1H {B}▐{E}▛███▛█{OFF}\x1b[12GClaude Code v1.2.3\r\n\x1b[12Ga\r\n\x1b[12Gb\x1b[20;1H".encode(),  # too low
        f"\x1b[2;1H {B}▐{E}▛███▛█{OFF}\x1b[12GClaude Code v1.2.3\r\n\x1b[20;1H".encode(),  # rows below missing
    ]
    for data in cases:
        w = WelcomeCapture(limit=len(data) - 1)
        assert not w.feed(data), data
        assert w.done and w.text is None  # gave up: the placeholder stays


def test_out_of_range_cursor_positions_are_bounded():
    w = WelcomeCapture()
    huge = b"\x1b[999999999;999999999H" + b"x" * 1000 + b"\x1b[1;999999999999G" + b"y" * 1000
    huge += b"\x1b[" + b"9" * 5000 + b"G" + b"z"  # an overlong CSI is skipped whole
    huge += b"\x1b[999999999C" * 100 + b"\x1b[999999999B" * 100
    assert not w.feed(huge)
    assert len(w.cells) <= WelcomeCapture.ROWS * WelcomeCapture.COLS
    assert all(r < WelcomeCapture.ROWS and c < WelcomeCapture.COLS for r, c in w.cells)
    assert w.feed(b"\x1b[H" + CC_LIKE)  # still recognizes the real layout afterwards
    assert w.text == EXPECTED


def test_gives_up_quietly_without_a_logo():
    w = WelcomeCapture(limit=1000)
    assert not w.feed(b"plain shell output\r\n" * 100)
    assert w.done and w.text is None


def test_header_mirrors_with_claude_codes_style():
    env = {"TERM": "xterm-256color"}
    screen = pyte.Screen(60, 4)
    stream = pyte.ByteStream(screen)
    for i, line in enumerate(header_lines(60, "/ignored", env, text=EXPECTED)):
        stream.feed(f"\x1b[{i + 1};1H{line}".encode())
    assert [screen.display[i][11:].rstrip() for i in range(3)] == EXPECTED
    assert screen.buffer[0][11].bold and not screen.buffer[0][23].bold  # "Claude Code" bold, version grey
    assert screen.buffer[0][23].fg == "949494" and screen.buffer[1][11].fg == "949494"


def test_translator_redraws_header_once_mirrored():
    t = Translator(4, 24, 80, lines=header_lines(80, "/x", {"TERM": "xterm-256color"}), welcome=True)
    t.setup()
    out = t.feed_output(CC_LIKE)
    assert "v9.9.9".encode() in out.split(b"\x1b[?1049h", 1)[1]  # the header redraw carries the mirrored rows
    assert t.counts["welcome_mirrored"] == 1
    assert t.feed_output(CC_LIKE.replace(b"v9.9.9", b"v1")) and t.counts["welcome_mirrored"] == 1  # once only
