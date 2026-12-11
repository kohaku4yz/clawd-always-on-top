#!/usr/bin/env python3
"""clawd-always-on-top: keep a Clawd startup snapshot pinned at the top of the terminal while a
fullscreen child (Claude Code) runs below it, via a PTY wrapper.

  clawd_top.py [--strategy translate|decom] [--counts FILE] -- <command> [args...]
  clawd_top.py --passthrough --counts FILE -- <command>    # no header: only count escape-sequence classes

The child gets a real controlling terminal (pty.fork: setsid + TIOCSCTTY) whose height is the terminal's minus the
header. The outer terminal keeps a scroll region below the header. Two strategies:
- decom: outer origin mode (DECOM) on, so the terminal itself offsets the child's cursor addressing. No output
  rewriting except the child's own margins and erases. Valid only while the child never sets DECOM or margins.
- translate: outer DECOM follows the child's; a stateful VT parser shifts absolute rows (CUP/HVP/VPA, DECSTBM) by the
  header height while the child's DECOM is off.
Both map input reports back: SGR/X10 mouse rows (header clicks dropped) and cursor-position reports.

--counts writes JSON counts of sequence classes at exit (no raw bytes, no text).
Stdlib only. No telemetry or model calls.
"""
import argparse
import errno
import fcntl
import json
import os
import pty
import re
import select
import signal
import stat
import struct
import sys
import termios
import time
import tty
import unicodedata
from collections import Counter

ESC = 0x1B
# The mascot exactly as Claude Code 2.1.296 draws it: the same cells, the eyes cut out
# as black-background holes, and the same color choice per terminal color level.
PALETTE = {  # level: (body, eye background, secondary text), the SGR parameters Claude Code emits
    3: ("38;2;215;119;87", "48;2;0;0;0", "38;2;153;153;153"),  # COLORTERM=truecolor|24bit
    2: ("38;5;174", "48;5;16", "38;5;246"),  # a 256-color TERM
    1: ("31", "40", "37"),  # anything else
}
TEXT_COL = 11  # the title starts in this cell (0-based), as Claude Code's does

# Reference xterm palette. A terminal theme can replace its ANSI entries.
ANSI_RGB = (
    (0, 0, 0), (205, 0, 0), (0, 205, 0), (205, 205, 0),
    (0, 0, 238), (205, 0, 205), (0, 205, 205), (229, 229, 229),
    (127, 127, 127), (255, 0, 0), (0, 255, 0), (255, 255, 0),
    (92, 92, 255), (255, 0, 255), (0, 255, 255), (255, 255, 255),
)
CUBE_LEVELS = (0, 95, 135, 175, 215, 255)
XTERM_RGB = (ANSI_RGB + tuple((r, g, b) for r in CUBE_LEVELS for g in CUBE_LEVELS for b in CUBE_LEVELS)
             + tuple((n, n, n) for n in range(8, 239, 10)))


def parse_mascot_color(value):
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        raise argparse.ArgumentTypeError("expected a color in '#RRGGBB' format")
    return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))


def mascot_color_sgr(level, rgb):
    """Return foreground and background codes for the nearest reference RGB."""
    if level == 3:
        suffix = "2;" + ";".join(map(str, rgb))
    else:
        palette = XTERM_RGB if level == 2 else ANSI_RGB
        index = min(range(len(palette)), key=lambda i: sum((a - b) ** 2 for a, b in zip(palette[i], rgb)))
        if level == 1:
            fg = 30 + index if index < 8 else 90 + index - 8
            return str(fg), str(fg + 10)
        suffix = f"5;{index}"
    return f"38;{suffix}", f"48;{suffix}"


def color_level(env):
    """The color level Claude Code picked in the three measured cases: COLORTERM truecolor → 3, a 256-color TERM
    → 2, otherwise 1."""
    if env.get("COLORTERM", "").lower() in ("truecolor", "24bit"):
        return 3
    return 2 if "256" in env.get("TERM", "") else 1


def mascot_rows(level, color=None):
    body, eye, _ = PALETTE[level]
    b, e, off = f"\x1b[{body}m", f"\x1b[{eye}m", "\x1b[39;49m"
    painted = f"\x1b[{color[0]}m" if color else ""
    space = b if color else ""
    return [
        f"{b} {painted}▐{e}▛███▛█{off}",
        f"{b}{painted}▝▜{e}█████\x1b[49m█▀{off}",
        f"{b} {painted}▝▝{space}   {painted}▝▝{off}",
    ]


MASCOT_WIDTHS = (8, 9, 8)  # visible cells of each mascot row


def header_lines(cols, cwd, env=None, text=None, mascot=None, mascot_color=None):
    """The 4 header rows. `text`: the 3 rows Claude Code draws beside its own logo (WelcomeCapture), mirrored with
    its styling (bold product name, grey rest). The placeholder title and art are independent fallbacks."""
    level = color_level(os.environ if env is None else env)
    dim = f"\x1b[{PALETTE[level][2]}m"
    pad = [" " * (TEXT_COL - w) for w in MASCOT_WIDTHS]
    color = mascot_color_sgr(level, mascot_color) if mascot_color is not None else None
    m = mascot_rows(level, color)
    if mascot and cols >= TEXT_COL:
        m, pad = [render_cells(row, color) for row in mascot], [""] * 3
    if text:
        first = text[0]
        name = "Claude Code" if first.startswith("Claude Code") else ""
        rows = [f"\x1b[1m{name}\x1b[22m{dim}{first[len(name):]}\x1b[39m",
                f"{dim}{text[1]}\x1b[39m", f"{dim}{text[2]}\x1b[39m"]
        return [f"{m[i]}{pad[i]}{rows[i]}" for i in range(3)] + [f"{dim}" + "─" * cols + "\x1b[39m"]
    return [
        f"{m[0]}{pad[0]}\x1b[1mClaude Code\x1b[22m {dim}· pinned header prototype\x1b[39m",
        f"{m[1]}{pad[1]}{dim}{safe_text(cwd)}\x1b[39m",
        m[2],
        f"{dim}" + "─" * cols + "\x1b[39m",
    ]


def safe_text(text):
    return "".join(ch if ch.isprintable() else " " for ch in text)


def cell_width(ch):
    if unicodedata.category(ch) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def is_block(glyph):
    return len(glyph) == 1 and "\u2580" <= glyph <= "\u259f"


FOREGROUND_CODES = {38, *range(30, 38), *range(90, 98)}
BACKGROUND_CODES = {48, *range(40, 48), *range(100, 108)}


def recolor_cell(style, color):
    if "7" in style:  # SGR reverse swaps the displayed foreground and background.
        channel, replacement = BACKGROUND_CODES, color[1]
    else:
        channel, replacement = FOREGROUND_CODES, color[0]
    return tuple(code for code in style if int(code.partition(";")[0]) not in channel) + (replacement,)


def render_cells(cells, color=None):
    """Emit only the captured glyphs and normalized SGR parameters."""
    parts, previous = [], ()
    for glyph, style in cells:
        if color and is_block(glyph):
            style = recolor_cell(style, color)
        if style != previous:
            parts.append("\x1b[" + ";".join(("0", *style)) + "m")
            previous = style
        parts.append(glyph)
    return "".join(parts) + "\x1b[0m"


# Each supported attribute has one effective value. Foreground/background are separate slots.
SGR_SET = {1: "bold", 2: "faint", 3: "italic", 4: "underline", 5: "blink", 6: "blink",
           7: "inverse", 8: "conceal", 9: "strike", 21: "underline", 53: "overline"}
SGR_OFF = {22: ("bold", "faint"), 23: ("italic",), 24: ("underline",), 25: ("blink",),
           27: ("inverse",), 28: ("conceal",), 29: ("strike",), 39: ("fg",), 49: ("bg",),
           55: ("overline",)}
BLANK = (" ", ())


class WelcomeCapture:
    """Bounded top-left cell tracker for the fullscreen Claude Code startup layout."""

    ROWS, COLS = 8, 160
    MAX_SEQ = 128
    STARTUP_SECONDS = 8.0
    STABLE_SECONDS = 0.55
    ANCHOR = re.compile(r"Claude Code v\d+\.\d+\.\d+\S*$")

    def __init__(self, limit=1 << 20, child_rows=None, child_cols=None, mirror_text=True):
        import codecs
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.limit, self.seen = limit, 0
        self.child_rows, self.child_cols = child_rows, child_cols
        self.wrap_pending = False
        self.mirror_text = mirror_text
        self.expires = time.monotonic() + self.STARTUP_SECONDS
        self.state, self.seq = "ground", []
        self.row = self.col = 0
        self.cells = {}
        self.attrs, self.style = {}, ()
        self.saved = None
        self.alt = self.sync = self.bottom = False
        self.unsupported = self.partial_margins = False
        self.candidate = self.candidate_row = self.stable_at = None
        self.done = False
        self.text = self.mascot = None
        self.counts = Counter()
        self.result = None

    @property
    def deadline(self):
        if self.done:
            return None
        if self.sync or self.stable_at is None:
            return self.expires
        return min(self.expires, self.stable_at)

    def feed(self, data, now=None):
        """Return whether the header changed, independently for text and mascot."""
        if self.done:
            return False
        realtime = now is None
        now = time.monotonic() if realtime else now
        room = self.limit - self.seen
        self.seen += len(data)
        for start in range(0, min(room, len(data)), 256):
            if now >= self.expires:
                break
            for ch in self.decoder.decode(data[start:min(start + 256, room)]):
                self._char(ch)
            if realtime:
                now = time.monotonic()
        return self.advance(now)

    def advance(self, now):
        if self.done:
            return False
        changed = False
        parsed = self.state == "ground" and not self.decoder.getstate()[0]
        if now < self.expires and parsed and not self.sync:
            if self.mirror_text and self.text is None:
                found = self._rows()
                if found and not found[1] <= self.row <= found[1] + 2:
                    self.text = found[0]
                    changed = True
            if self.candidate is not None:
                if self.stable_at is None:
                    self.stable_at = now + self.STABLE_SECONDS
                if now >= self.stable_at:
                    self.mascot = self.candidate
                    changed = True
        # An unfinished escape or UTF-8 scalar must not cause a busy timer or commit a snapshot.
        if not parsed:
            self.stable_at = None
        if self.mascot is not None or self.seen >= self.limit or now >= self.expires:
            self.result = self.capture_result()
            self.done = True
            self.cells.clear()
        return changed

    def capture_result(self):
        if self.mascot is not None:
            return "captured"
        if self.unsupported or self.partial_margins:
            return "unsupported"
        if self.sync or self.state != "ground" or self.decoder.getstate()[0]:
            return "incomplete"
        if not self.counts["mascot_capture_boundaries"]:
            return "no_boundary"
        if not self.counts["mascot_capture_candidates"]:
            return "no_layout"
        return "unstable"

    def _invalidate(self):
        self.candidate = self.candidate_row = self.stable_at = None

    def _set_cell(self, pos, cell):
        if (self.candidate_row is not None and self.candidate_row <= pos[0] < self.candidate_row + 3
                and self.cells.get(pos, BLANK) != cell):
            self._invalidate()
        if cell == BLANK:
            self.cells.pop(pos, None)
        else:
            self.cells[pos] = cell

    def _put(self, ch):
        width = cell_width(ch)
        if width == 0:
            pos = self.row, self.col if self.wrap_pending else self.col - 1
            if pos in self.cells:
                glyph, style = self.cells[pos]
                if len(glyph) < 8:
                    self._set_cell(pos, (glyph + ch, style))
            return
        if self.child_cols is not None and (self.wrap_pending or self.col + width > self.child_cols):
            if self.alt and self.row < self.ROWS:
                self.unsupported = True  # measured welcome uses explicit row moves, not autowrap
                self._invalidate()
            self.col = 0
            self._index()
        if self.row < self.ROWS and self.col < self.COLS:
            self._set_cell((self.row, self.col), (ch, self.style))
            if width == 2 and self.col + 1 < self.COLS:
                self._set_cell((self.row, self.col + 1), ("", self.style))
        self.col = min(self.col + width, 1 << 20)
        if self.child_cols is not None and self.col >= self.child_cols:
            self.col = self.child_cols - 1
            self.wrap_pending = True

    def _move(self, row, col):
        last_col = self.child_cols - 1 if self.child_cols is not None else 1 << 20
        last_row = self.child_rows - 1 if self.child_rows is not None else 1 << 20
        self.row, self.col = max(0, min(row, last_row)), max(0, min(col, last_col))
        self.wrap_pending = False
        if self.candidate_row is not None and self.candidate_row <= self.row < self.candidate_row + 3:
            self._invalidate()  # another render may have entered the welcome rows before writing

    def _index(self):
        if self.alt and self.child_rows is not None and self.row == self.child_rows - 1:
            self.unsupported = True  # scrolling would move the tracked welcome cells
            self._invalidate()
        self._move(self.row + 1, self.col)
        self.bottom = False

    def resized(self, cols):
        self.child_rows = None
        self.child_cols = cols  # no mascot capture across two startup geometries
        self.cells.clear()
        self._invalidate()

    def _erase(self, keep):
        blank = (" ", self.style)
        positions = (tuple(self.cells) if blank == BLANK else
                     ((y, x) for y in range(self.ROWS) for x in range(self.COLS)))
        for pos in positions:
            if not keep(*pos):
                self._set_cell(pos, blank)

    def _sgr(self, params):
        p = params.split(";")
        while p:
            value = p.pop(0)
            n = int(value or "0") if re.fullmatch(r"[0-9]*", value) else -1
            if n == 0:
                self.attrs.clear()
            elif n in SGR_SET:
                self.attrs[SGR_SET[n]] = str(n)
            elif n in SGR_OFF:
                for key in SGR_OFF[n]:
                    self.attrs.pop(key, None)
            elif 30 <= n <= 37 or 90 <= n <= 97:
                self.attrs["fg"] = str(n)
            elif 40 <= n <= 47 or 100 <= n <= 107:
                self.attrs["bg"] = str(n)
            elif n in (38, 48):
                count = {"5": 2, "2": 4}.get(p[0] if p else "", 0)
                args = p[:count]
                if not count or len(args) != count or not all(
                        re.fullmatch(r"[0-9]{1,3}", a) and int(a) <= 255 for a in args):
                    self.attrs["unknown"] = ""
                    break
                self.attrs["fg" if n == 38 else "bg"] = ";".join([str(n), *args])
                del p[:count]
            else:
                self.attrs["unknown"] = ""
        self.style = None if "unknown" in self.attrs else tuple(v for _, v in sorted(self.attrs.items()))

    def _frame_end(self):
        """The renderer parks at bottom-left, then restores the prompt cursor."""
        self.counts["mascot_capture_boundaries"] += 1
        found = self._rows()
        if self.unsupported or self.partial_margins or not found or self.row <= found[1] + 2:
            return
        _, first = found
        art = tuple(tuple(self.cells.get((first + i, x), BLANK) for x in range(TEXT_COL))
                    for i in range(3))
        # Measured geometry: the three art rows align with the title and its two details,
        # with a two-column gutter. Require art in all rows, without assuming a palette or pose.
        for row in art:
            if any(style is None or (glyph != " " and not is_block(glyph)) for glyph, style in row):
                return
            if not any(is_block(glyph) for glyph, _ in row) or any(g != " " for g, _ in row[-2:]):
                return
        if art != self.candidate:
            self.counts["mascot_capture_candidates"] += 1
            self.candidate, self.candidate_row, self.stable_at = art, first, None

    def _char(self, ch):
        st = self.state
        if st == "ground":
            if ch == "\x1b":
                self.state = "esc"
            elif ch == "\x9b":
                self.seq = []
                self.state = "csi_skip"
                self.unsupported = True
                self._invalidate()
            elif ch == "\r":
                self._move(self.row, 0)
                self.bottom = False
            elif ch == "\n":
                self._index()
            elif ch == "\b":
                self._move(self.row, self.col - 1)
                self.bottom = False
            elif ch.isprintable():
                self.bottom = False
                self._put(ch)
            elif ch in "\x90\x98\x9d\x9e\x9f":
                self.string_bel = ch == "\x9d"
                self.state = "str"
            elif self.alt and ch in "\v\f\t\x0e\x0f\x84\x85\x88\x8d\x8e\x8f":
                self.unsupported = True
                self._invalidate()
        elif st == "esc":
            self.state = {"[": "csi", "]": "str", "P": "str", "X": "str", "^": "str", "_": "str"}.get(ch, "ground")
            self.string_bel = ch == "]"
            if " " <= ch <= "/":
                self.state = "esc_int"
                self.esc_int = ch
            elif ch == "D":
                self._index()
            elif ch == "E":
                self.col = 0
                self._index()
            elif ch == "M":
                if self.alt and self.row == 0:
                    self.unsupported = True
                    self._invalidate()
                self._move(self.row - 1, self.col)
                self.bottom = False
            elif ch == "7":
                self.saved = self.row, self.col, self.attrs.copy(), self.style, self.wrap_pending
            elif ch == "8" and self.saved is not None:
                row, col, attrs, self.style, wrap_pending = self.saved
                self._move(row, col)
                self.attrs, self.wrap_pending = attrs.copy(), wrap_pending
            elif ch == "c":
                self.cells.clear()
                self._invalidate()
                self.attrs, self.style = {}, ()
                self.alt = self.unsupported = self.sync = self.bottom = self.partial_margins = False
                self._move(0, 0)
            elif self.alt and ch not in "[]PX^_78=>":
                self.unsupported = True
                self._invalidate()
            self.seq = []
        elif st == "esc_int":
            # ESC ( B selects ASCII. Other designations and DEC screen-alignment
            # can change displayed cells and are outside this startup protocol.
            if self.alt and (self.esc_int, ch) != ("(", "B"):
                self.unsupported = True
                self._invalidate()
            if not " " <= ch <= "/":
                self.state = "ground"
            else:
                self.esc_int = ""
        elif st in ("csi", "csi_skip"):
            if "@" <= ch <= "~":
                if st == "csi":
                    self._csi("".join(self.seq), ch)
                self.state = "ground"
            elif st == "csi":
                self.seq.append(ch)
                if len(self.seq) > self.MAX_SEQ:
                    self.state, self.seq = "csi_skip", []
                    if self.alt:
                        self.unsupported = True
                        self._invalidate()
        elif st == "str":
            if ch == "\x9c" or (ch == "\x07" and self.string_bel):
                self.state = "ground"
            elif ch == "\x1b":
                self.state = "str_esc"
        elif st == "str_esc":
            self.state = "ground" if ch == "\\" else "str"
        if st != "ground" and ch in "\x18\x1a":  # CAN/SUB cancel incomplete controls
            self.state = "ground"
            self._invalidate()

    def _csi(self, params, final):
        if params.startswith("?"):
            modes = params[1:].split(";")
            if final in "hl" and any(m in ("1049", "1047", "47") for m in modes):
                self.cells.clear()
                self._invalidate()
                self.alt, self.bottom, self.unsupported = final == "h", False, False
                self._move(0, 0)
            if final in "hl" and "2026" in modes:
                sync = final == "h"
                if sync != self.sync:
                    if self.sync:
                        self.counts["mascot_capture_completed_sync_batches"] += 1
                    self.bottom = False
                    self.sync = sync
            if self.alt and final in "hl" and any(m in ("5", "6", "7", "69") for m in modes):
                self.unsupported = True
                self._invalidate()
            return
        if params[:1] in ("<", "=", ">"):
            return
        if final == "m":
            self._sgr(params)
            return
        if not re.fullmatch(r"[0-9;]*", params):
            if self.alt and not (final == "q" and re.fullmatch(r"[0-9]* ", params)):
                self.unsupported = True
                self._invalidate()
            return
        p = [int(x) if x else 0 for x in params.split(";")] if params else []
        n = (p[0] or 1) if p else 1
        mode = p[0] if p else 0
        r, c = self.row, self.col
        if final in "Hf":
            self._move(n - 1, (p[1] or 1) - 1 if len(p) > 1 else 0)
            if self.alt and self.bottom and (r, c) != (self.row, self.col):
                self._frame_end()
            self.bottom = self.row == (self.child_rows or 0) - 1 and self.col == 0
            return
        self.bottom = False
        if final == "r":
            bottom = (p[1] or self.child_rows) if len(p) > 1 else self.child_rows
            if len(p) <= 2 and n == 1 and self.child_rows is not None and bottom == self.child_rows:
                self.counts["mascot_capture_full_margins"] += 1
                if self.partial_margins:
                    self.cells.clear()  # scrolling with partial margins may have moved the welcome cells
                    self.partial_margins = False
                self._move(0, 0)  # full-screen DECSTBM homes the cursor without changing any cells
            else:
                self.counts["mascot_capture_unsupported_margins"] += 1
                self.partial_margins = True
                self._invalidate()
            return
        # Limit capture to understood cell operations and harmless reports. For example,
        # REP (CSI b) can change cells without any printable bytes in this frame.
        if self.alt and (final not in "dG`ABCDEFJKXcnqhl" or (final in "hl" and 4 in p)):
            self.unsupported = True
            self._invalidate()
            return
        if final == "d":
            self._move(n - 1, c)
        elif final in "G`":
            self._move(r, n - 1)
        elif final == "A":
            self._move(r - n, c)
        elif final == "B":
            self._move(r + n, c)
        elif final == "C":
            self._move(r, c + n)
        elif final == "D":
            self._move(r, c - n)
        elif final == "E":
            self._move(r + n, 0)
        elif final == "F":
            self._move(r - n, 0)
        elif final == "J":
            if mode == 0:
                self._erase(lambda y, x: y < r or (y == r and x < c))
            elif mode == 1:
                self._erase(lambda y, x: y > r or (y == r and x > c))
            elif mode == 2:
                self._erase(lambda y, x: False)
        elif final == "K":
            if mode == 0:
                self._erase(lambda y, x: y != r or x < c)
            elif mode == 1:
                self._erase(lambda y, x: y != r or x > c)
            else:
                self._erase(lambda y, x: y != r)
        elif final == "X":
            self._erase(lambda y, x: y != r or not c <= x < c + n)

    def _line(self, r, start, end=None):
        cols = [c for (rr, c) in self.cells if rr == r and start <= c < (end or self.COLS)]
        if not cols:
            return ""
        return "".join(self.cells.get((r, c), BLANK)[0] for c in range(start, max(cols) + 1)).rstrip(" │")

    def _rows(self):
        """((row0, row1, row2), anchor row) once Claude Code's startup layout is complete, else None."""
        for r in range(self.ROWS - 2):
            rows = [self._line(r + i, TEXT_COL) for i in range(3)]
            if not (self.ANCHOR.match(rows[0]) and rows[1] and rows[2]):
                continue
            mascot = "".join(self._line(r + i, 0, TEXT_COL) for i in range(3))
            if any(is_block(ch) for ch in mascot):
                return rows, r
        return None


def _visible_truncate(line, cols):
    """Cut a line with SGR codes to `cols` cells, using narrow width for ambiguous glyphs."""
    out, width, i = [], 0, 0
    while i < len(line):
        if line[i] == "\x1b":
            j = line.find("m", i)
            if j < 0:
                break
            out.append(line[i:j + 1])
            i = j + 1
            continue
        size = cell_width(line[i])
        if width + size > cols:
            break
        out.append(line[i])
        width += size
        i += 1
    return "".join(out)


class Translator:
    """Child output → outer terminal, outer input → child. Pure: no I/O, state kept across calls."""

    def __init__(self, header_rows, rows, cols, strategy="translate", lines=None, welcome=False, mirror_text=True,
                 mascot_color=None, job_control=None):
        self.n, self.rows, self.cols, self.strategy = header_rows, rows, cols, strategy
        self.lines = lines or []
        self.mascot_color = mascot_color
        self.welcome = (WelcomeCapture(child_rows=self.child_rows, child_cols=cols, mirror_text=mirror_text)
                        if welcome and header_rows > 0 else None)
        self.utf8_tail = 0
        self.state, self.buf = "ground", bytearray()
        self.child_origin = False  # the child's own DECOM
        self.child_saved = False  # the child holds a DECSC/SCOSC slot: our redraw would clobber it
        self.in_sync = False  # inside the child's synchronized-output batch
        self.alt = None
        self.child_margins = None
        self.private_modes = {}
        self.kitty_modes = {False: [None], True: [None]}
        self.modify_other_keys = 0
        self.keypad_application = False
        self.job_control = job_control
        self.suspend_requested = False
        self.mouse_on = False
        self.mouse_sgr = False
        self.pending_cpr = 0
        self.inbuf = b""
        self.in_paste = False
        self.dirty = header_rows > 0
        self.counts = Counter()

    # -- geometry -------------------------------------------------------------------------------------------
    @property
    def child_rows(self):
        return self.rows - self.n

    def outer_origin(self):
        return (self.n > 0 and self.strategy == "decom") or self.child_origin

    def offsets_output(self):
        return self.n > 0 and self.strategy == "translate" and not self.child_origin

    def margins(self):
        """Scroll region below the header, then the child's home position."""
        if self.n == 0:
            return b""
        seq = f"\x1b[{self.n + 1};{self.rows}r"
        seq += "" if self.outer_origin() else f"\x1b[{self.n + 1};1H"
        return seq.encode()

    def setup(self):
        if self.n == 0:
            return b""
        out = b"\x1b[2J" + (b"\x1b[?6h" if self.strategy == "decom" else b"") + self.margins()
        self.dirty = True
        return out + self.flush_header()

    def resize(self, rows, cols):
        self.rows, self.cols = rows, cols
        if self.n:
            self.child_margins = None
        if self.n > 0:
            text = self.welcome.text if self.welcome else None
            mascot = self.welcome.mascot if self.welcome else None
            if self.welcome and not self.welcome.done:
                self.welcome.resized(cols)
            if self.lines:
                self.lines = header_lines(cols, os.getcwd(), text=text, mascot=mascot, mascot_color=self.mascot_color)
        self.dirty = self.n > 0
        return self.margins() + self.flush_header()

    def draw_header(self):
        if self.n == 0:
            return b""
        parts = ["\x1b7"]  # DECSC saves cursor, SGR and origin mode
        if self.outer_origin():
            parts.append("\x1b[?6l")
        for i in range(self.n):
            line = self.lines[i] if i < len(self.lines) else ""
            parts.append(f"\x1b[{i + 1};1H\x1b[0m\x1b[2K{_visible_truncate(line, self.cols)}\x1b[0m")
        parts.append("\x1b8")  # DECRC restores them, origin mode included
        self.counts["header_redraws"] += 1
        return "".join(parts).encode()

    def flush_header(self):
        """Redraw if needed and safe: not mid-sync and not while the child holds the single saved-cursor slot."""
        if (self.dirty and not self.in_sync and not self.child_saved and self.state == "ground"
                and not self.utf8_tail):
            self.dirty = False
            return self.draw_header()
        if self.dirty:
            self.counts["header_redraw_deferred"] += 1
        return b""

    # -- output ---------------------------------------------------------------------------------------------
    def feed_output(self, data):
        if self.welcome and self.welcome.feed(data):
            self._welcome_changed()
        out = bytearray()
        for b in data:
            st = self.state
            if st == "ground":
                if 0x80 <= b <= 0xBF:
                    self.utf8_tail = max(0, self.utf8_tail - 1)
                else:
                    self.utf8_tail = (1 if 0xC2 <= b <= 0xDF else 2 if 0xE0 <= b <= 0xEF else
                                      3 if 0xF0 <= b <= 0xF4 else 0)
                if b == ESC:
                    self.state, self.buf = "esc", bytearray([b])
                else:
                    out.append(b)
            elif st == "esc":
                self.buf.append(b)
                if b == 0x5B:  # [
                    self.state = "csi"
                elif b == 0x5D:  # ]
                    self.state = "str"
                elif b in b"PX^_":
                    self.state = "str"
                elif 0x20 <= b <= 0x2F:
                    self.state = "esc_int"
                else:
                    out += self._esc(bytes(self.buf))
                    self.state = "ground"
            elif st == "esc_int":
                self.buf.append(b)
                if 0x30 <= b <= 0x7E:
                    self.counts["esc_charset_etc"] += 1
                    out += self.buf
                    self.state = "ground"
            elif st == "csi":
                self.buf.append(b)
                if 0x40 <= b <= 0x7E:
                    self.state = "ground"
                    out += self._csi(bytes(self.buf))
                elif len(self.buf) > 256:
                    self.counts["csi_overlong"] += 1
                    out += self.buf
                    self.state = "ground"
            elif st in ("str", "str_esc"):
                self.buf.append(b)
                if st == "str" and b == 0x07:
                    self._string_done(out)
                elif st == "str" and b == ESC:
                    self.state = "str_esc"
                elif st == "str_esc":
                    if b == 0x5C:  # ST
                        self._string_done(out)
                    else:
                        self.state = "str"
        out += self.flush_header()
        return bytes(out)

    def _welcome_changed(self):
        self.lines = header_lines(self.cols, os.getcwd(), text=self.welcome.text, mascot=self.welcome.mascot,
                                  mascot_color=self.mascot_color)
        self.dirty = True
        self.counts["welcome_mirrored"] = int(self.welcome.text is not None)
        self.counts["mascot_mirrored"] = int(self.welcome.mascot is not None)

    def advance_welcome(self, now):
        if self.welcome and self.welcome.advance(now):
            self._welcome_changed()
            return self.flush_header()
        return b""

    def _string_done(self, out):
        kind = {0x5D: "osc", 0x50: "dcs", 0x58: "sos", 0x5E: "pm", 0x5F: "apc"}.get(self.buf[1], "str")
        self.counts[kind] += 1
        out += self.buf
        self.state = "ground"

    def _esc(self, seq):
        final = chr(seq[-1])
        self.counts[f"ESC {final}"] += 1
        if final == "7":
            self.child_saved = True
        elif final == "8":
            self.child_saved = False
        elif final in "=>":
            self.keypad_application = final == "="
        elif final == "c":  # RIS: full reset, margins and header gone
            self.child_origin = self.child_saved = self.in_sync = False
            self.alt = None
            self.child_margins = None
            self.private_modes.clear()
            self.kitty_modes = {False: [None], True: [None]}
            self.modify_other_keys = 0
            self.keypad_application = False
            out = seq + self._reapply()
            return out
        return seq

    def _reapply(self):
        if self.n == 0:
            return b""
        self.dirty = True
        return (b"\x1b[?6h" if self.strategy == "decom" else b"") + self.margins()

    def _csi(self, seq):
        body, final = seq[2:-1], chr(seq[-1])
        prefix = body[:1].decode() if body[:1] in (b"<", b"=", b">", b"?") else ""
        rest = body[len(prefix):]
        k = len(rest)
        while k > 0 and 0x20 <= rest[k - 1] <= 0x2F:
            k -= 1
        params, interm = rest[:k].decode("latin-1"), rest[k:].decode("latin-1")
        p = params.split(";") if params else []
        if prefix == "?" and final in "hl":
            return self._private_mode(seq, p, final == "h")
        if not interm:
            self._keyboard_mode(prefix, final, p)
        key = f"CSI {prefix}{interm}{final}"
        self.counts[key] += 1
        if not prefix and interm == "!" and final == "p":  # DECSTR
            self.child_origin = False
            self.child_margins = None
            self.private_modes.pop("1", None)  # normal cursor keys
            self.keypad_application = False
            return seq + self._reapply()
        if prefix or interm:
            if prefix == "?" and final == "n" and p[:1] == ["6"]:
                self.pending_cpr += 1
            return seq
        if final == "r" and len(p) <= 2 and all(not field or field.isdigit() for field in p):
            top = int(p[0] or 1) if p else 1
            requested_bottom = int(p[1] or 0) if len(p) > 1 else 0
            bottom = min(requested_bottom or self.child_rows, self.child_rows)
            if 1 <= top < bottom:
                self.child_margins = (top, requested_bottom)
            if not self.n:
                return seq
            self.counts["child_margins"] += 1
            out = f"\x1b[{top + self.n};{bottom + self.n}r"
            if not self.outer_origin():
                out += f"\x1b[{self.n + 1};1H"  # DECSTBM homes to absolute (1,1): the header
            return out.encode()
        if self.n == 0:
            return seq
        if final in "Hf":
            if self.offsets_output():
                row = int(p[0] or 1) if p else 1
                col = p[1] if len(p) > 1 else ""
                return f"\x1b[{row + self.n};{col}{final}".encode()
            return seq
        if final == "d":
            if self.offsets_output():
                return f"\x1b[{(int(p[0] or 1) if p else 1) + self.n}d".encode()
            return seq
        if final == "J":
            mode = int(p[0] or 0) if p else 0
            if mode in (1, 2):
                self.dirty = True
            return seq
        if final == "n" and p[:1] == ["6"]:
            self.pending_cpr += 1
            return seq
        if final == "s" and not params:
            self.child_saved = True
        elif final == "u" and not params:
            self.child_saved = False
        return seq

    def _private_mode(self, seq, p, on):
        p = [(mode.lstrip("0") or "0") if mode.isdecimal() else mode for mode in p]
        pre, post = bytearray(), b""
        post_alt = False
        for mode in p:
            self.counts[f"CSI ?{'h' if on else 'l'}:{mode}"] += 1
            if mode in self._OUTER_MODES:
                if on or mode in self._DEFAULT_ON:
                    self.private_modes[mode] = on
                else:
                    self.private_modes.pop(mode, None)
            if mode in ("1049", "1047", "47"):
                self.alt = mode if on else None
                self.child_margins = None
                if self.n:
                    self.dirty = True
                    post_alt = True
            if mode == "6":
                self.child_origin = on
                if self.strategy == "decom":
                    self.counts["decom_child_origin_ignored"] += 1
            elif mode == "66":
                self.keypad_application = on
            elif mode == "2026":
                self.in_sync = on
                if not on:
                    pre += self.flush_header()  # draw inside the batch, before the terminal paints it
            elif mode in ("1000", "1002", "1003") and self.n:
                self.mouse_on = on
            elif mode == "1006" and self.n:
                self.mouse_sgr = on
        if self.n == 0:
            return seq
        if "6" in p and self.strategy == "decom":
            others = [m for m in p if m != "6"]  # keep the outer DECOM on
            seq = f"\x1b[?{';'.join(others)}{'h' if on else 'l'}".encode() if others else b""
        elif "6" in p and not on:
            post = f"\x1b[{self.n + 1};1H".encode()  # DECOM reset homes to absolute (1,1): the header
        if post_alt:
            post += self._alt_margins(on)
        return bytes(pre) + seq + post

    # Non-default DEC modes used by TUIs, including input protocols. Screen selection,
    # origin and synchronized output have their own state and ordering.
    _OUTER_MODES = frozenset({
        "1", "5", "7", "9", "12", "25", "45", "67", "69", "80",
        "1000", "1001", "1002", "1003", "1004", "1005", "1006", "1007", "1015", "1016",
        "1034", "1035", "1036", "1039", "2004", "2027", "9001",
    })
    _DEFAULT_ON = frozenset({"7", "25"})

    def _keyboard_mode(self, prefix, final, params):
        if prefix == ">" and final == "m" and params[:1] == ["4"]:
            self.modify_other_keys = int(params[1]) if len(params) == 2 and params[1].isdigit() else 0
        if final != "u" or prefix not in (">", "<", "=") or any(not p.isdigit() for p in params):
            return
        stack = self.kitty_modes[bool(self.alt)]
        value = int(params[0]) if params else 0
        if prefix == ">":
            stack.append(value)
        elif prefix == "<":
            count = value if params else 1
            del stack[max(1, len(stack) - count):]
        else:
            how = int(params[1]) if len(params) > 1 else 1
            if how == 1:
                stack[-1] = value
            elif how == 2:
                stack[-1] = (stack[-1] or 0) | value
            elif how == 3:
                stack[-1] = (stack[-1] or 0) & ~value

    def _kitty_sequences(self, alt, restore):
        base, *pushed = self.kitty_modes[alt]
        if restore:
            data = b"" if base is None else b"\x1b[=%du" % base
            return data + b"".join(b"\x1b[>%du" % flags for flags in pushed)
        data = (b"\x1b[<u" if len(pushed) == 1 else b"\x1b[<%du" % len(pushed)) if pushed else b""
        return data + (b"" if base is None else b"\x1b[=0u")

    def shell_modes(self):
        """Leave the active screen and reset the modes set while attached to the job."""
        data = b"\x1b[?2026l\x1b[r\x1b[?6l"
        if self.alt:
            data += self._kitty_sequences(True, restore=False)
            data += b"\x1b[?%sl\x1b[r\x1b[?6l" % self.alt.encode()
        data += self._kitty_sequences(False, restore=False)
        if self.modify_other_keys:
            data += b"\x1b[>4m"
        if self.keypad_application:
            data += b"\x1b>"
        data += b"".join(b"\x1b[?%sl" % mode.encode()
                         for mode in self.private_modes if mode not in self._DEFAULT_ON)
        if self.private_modes.get("7") is False:
            data += b"\x1b[?7h"
        return data + b"\x1b[0m\x1b[?25h"

    def resume_modes(self, rows, cols):
        """Re-enter the screens in order: Kitty keyboard stacks are per screen."""
        data = self._kitty_sequences(False, restore=True)
        if self.alt:
            data += b"\x1b[?%sh" % self.alt.encode()
            data += self._kitty_sequences(True, restore=True)
        if self.modify_other_keys:
            data += b"\x1b[>4;%dm" % self.modify_other_keys
        if self.keypad_application:
            data += b"\x1b="
        data += b"".join(b"\x1b[?%s%s" % (mode.encode(), b"h" if on else b"l")
                         for mode, on in self.private_modes.items())
        if self.outer_origin():
            data += b"\x1b[?6h"
        self.child_saved = False  # the terminal's old cursor save slot belongs to the previous screen
        was_sync, self.in_sync = self.in_sync, False
        child_margins = self.child_margins
        data += self.resize(rows, cols)
        if child_margins is not None:
            top, requested_bottom = child_margins
            bottom = min(requested_bottom or self.child_rows, self.child_rows)
            if top < bottom:
                self.child_margins = child_margins
                data += b"\x1b[%d;%dr" % (top + self.n, bottom + self.n)
                if self.n and not self.outer_origin():
                    data += b"\x1b[%d;1H" % (self.n + 1)
        self.in_sync = was_sync
        return data + (b"\x1b[?2026h" if was_sync else b"")

    def _alt_margins(self, entering):
        """A terminal may keep the scroll region per screen buffer (or reset it on a switch): set it again.
        Entering: the child positions everything absolutely next, so homing is harmless, and DECSC must stay free
        (?1049h just saved the main screen's cursor in that slot). Leaving: ?1049l restored the cursor, so keep it
        with DECSC/DECRC around the margins, unless the child holds that slot."""
        self.counts["alt_margins_reapplied"] += 1
        if entering:
            return self.margins()
        if self.child_saved:
            self.counts["alt_margins_skipped_child_saved"] += 1
            return b""
        return b"\x1b7" + self.margins() + b"\x1b8"

    # -- input ----------------------------------------------------------------------------------------------
    # Reports the wrapper rewrites. Each has a complete form and a "could still become one" prefix form; a prefix at
    # the end of a read is held (at most INPUT_HOLD bytes) until the next read or the caller's short flush timeout,
    # so a lone Escape key is delayed by that timeout at most.
    _SGR = re.compile(rb"\x1b\[<(\d+);(\d+);(\d+)([Mm])")
    _SGR_PART = re.compile(rb"\x1b(?:\[(?:<(?:\d{1,6}(?:;(?:\d{1,6}(?:;\d{0,6})?)?)?)?)?)?\Z")
    _X10 = re.compile(rb"\x1b\[M([\x20-\xff])([\x20-\xff])([\x20-\xff])", re.S)
    _X10_PART = re.compile(rb"\x1b(?:\[(?:M[\x20-\xff]{0,2})?)?\Z", re.S)
    _CPR = re.compile(rb"\x1b\[(\??)(\d+);(\d+)((?:;\d+)?)R")
    _CPR_PART = re.compile(rb"\x1b(?:\[(?:\??(?:\d{1,6}(?:;(?:\d{1,6}(?:;\d{0,6})?)?)?)?)?)?\Z")
    _INPUT_SPECIAL = re.compile(rb"[\x1a\x1b]")
    _KEY = re.compile(rb"\x1b\[([0-9:;]+)([u~_])")
    _KEY_PART = re.compile(rb"\x1b\[[0-9:;]*\Z")

    @staticmethod
    def _suspend_key(match):
        fields, form = match[1].split(b";"), match[2]
        if form == b"u" and 2 <= len(fields) <= 3:
            codes = fields[0].split(b":")
            modifiers = fields[1].split(b":")
            if (codes[0] in (b"122", b"90") or len(codes) == 3 and codes[2] == b"122"):
                if modifiers[0].isdigit() and (int(modifiers[0]) - 1) & 63 == 4:
                    return len(modifiers) == 1 or modifiers[1] in (b"1", b"2", b"3")
        if form == b"~":
            return fields in ([b"27", b"5", b"122"], [b"27", b"5", b"90"])
        if form == b"_" and len(fields) in (5, 6) and all(f.isdigit() for f in fields):
            return fields[0] == b"90" and (int(fields[4]) & 31) in (4, 8, 12)
        return False

    @staticmethod
    def _key_released(match):
        if match[2] == b"u":
            return match[1].split(b";")[1].endswith(b":3")
        return match[2] == b"_" and match[1].split(b";")[3] == b"0"

    PASTE_START, PASTE_END = b"\x1b[200~", b"\x1b[201~"
    INPUT_HOLD = 32

    def input_pending(self):
        return bool(self.inbuf)

    def flush_input(self):
        """The held prefix never completed in time: pass it on unchanged."""
        held, self.inbuf = self.inbuf, b""
        if held:
            self.counts["input_prefix_flushed"] += 1
        return held

    def feed_input(self, data):
        if self.n == 0 and self.job_control is None:
            return data
        buf, self.inbuf = self.inbuf + data, b""
        out, i, size = bytearray(), 0, len(buf)
        while i < size:
            if self.in_paste:  # pasted text is never a report
                j = buf.find(self.PASTE_END, i)
                if j < 0:
                    keep = _prefix_tail(buf, i, self.PASTE_END)
                    out += buf[i:size - keep]
                    self.inbuf = buf[size - keep:]
                    break
                out += buf[i:j + len(self.PASTE_END)]
                i, self.in_paste = j + len(self.PASTE_END), False
                continue
            if self.job_control is not None:
                special = self._INPUT_SPECIAL.search(buf, i)
                end = special.start() if special else size
                if end > i:
                    out += buf[i:end]
                    i = end
                    continue
                match = self._KEY.match(buf, i, min(size, i + self.INPUT_HOLD))
                if buf[i] == 0x1a or (match and self._suspend_key(match)):
                    if self.job_control and (not match or not self._key_released(match)):
                        self.suspend_requested = True
                        break  # discard bytes read after the keystroke in the same read
                    i = match.end() if match else i + 1
                    continue
            if buf[i] != ESC:
                j = buf.find(b"\x1b", i)
                j = size if j < 0 else j
                out += buf[i:j]
                i = j
                continue
            done = self._report(buf, i, out)
            if done is None:  # a prefix that may still complete
                self.inbuf = buf[i:]
                break
            i = done
        return bytes(out)

    def _report(self, buf, i, out):
        """At an ESC: rewrite a complete report and return the index after it; None to hold a prefix; else pass
        the ESC alone (index + 1)."""
        x10 = self.n and self.mouse_on and not self.mouse_sgr
        if buf.startswith(self.PASTE_START, i):
            self.in_paste = True
            out += self.PASTE_START
            return i + len(self.PASTE_START)
        m = self._SGR.match(buf, i) if self.n else None
        if m:
            y = int(m.group(3)) - self.n
            if y < 1:
                self.counts["mouse_header_dropped"] += 1
            else:
                self.counts["mouse_sgr_mapped"] += 1
                out += b"\x1b[<%s;%s;%d%s" % (m.group(1), m.group(2), y, m.group(4))
            return m.end()
        m = self._X10.match(buf, i) if x10 else None
        if m:
            y = m.group(3)[0] - 32 - self.n
            if y < 1:
                self.counts["mouse_header_dropped"] += 1
            else:
                self.counts["mouse_x10_mapped"] += 1
                out += b"\x1b[M" + m.group(1) + m.group(2) + bytes([y + 32])
            return m.end()
        m = self._CPR.match(buf, i) if self.n and self.pending_cpr else None
        if m:
            self.pending_cpr -= 1
            if self.outer_origin():  # the terminal already reports relative to the region
                self.counts["cpr_passed"] += 1
                out += m.group(0)
            else:
                self.counts["cpr_mapped"] += 1
                row = max(1, int(m.group(2)) - self.n)
                out += b"\x1b[%s%d;%s%sR" % (m.group(1), row, m.group(3), m.group(4))
            return m.end()
        tail = buf[i:]
        if len(tail) <= self.INPUT_HOLD and (
                (self.n and (self._SGR_PART.match(tail) or (x10 and self._X10_PART.match(tail))
                             or (self.pending_cpr and self._CPR_PART.match(tail))))
                or self.PASTE_START.startswith(tail)
                or (self.job_control is not None and self._KEY_PART.match(tail))):
            return None
        out.append(ESC)
        return i + 1


def _prefix_tail(buf, start, marker):
    """Length of the longest suffix of buf[start:] that is a proper prefix of marker."""
    for k in range(min(len(marker) - 1, len(buf) - start), 0, -1):
        if marker.startswith(buf[len(buf) - k:]):
            return k
    return 0


# -- the wrapper ------------------------------------------------------------------------------------------------

def _winsize(fd):
    rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8))
    return rows, cols


def _layout_fits(size, header_rows):
    rows, cols = size
    return rows - header_rows >= 5 and cols > 0


def _set_winsize(fd, rows, cols):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _write_all(fd, data, stop=None, deadline=None):
    """Write everything unless `stop()` turns true or the monotonic `deadline` passes; True when all was written.
    On a non-blocking fd a stalled reader never blocks us: we wait for writability in short slices and check."""
    view = memoryview(data)
    while view:
        if (stop and stop()) or (deadline is not None and time.monotonic() >= deadline):
            return False
        try:
            view = view[os.write(fd, view):]
        except BlockingIOError:
            wait = 0.05 if deadline is None else max(0.0, min(0.05, deadline - time.monotonic()))
            try:
                select.select([], [fd], [], wait)
            except InterruptedError:
                pass
        except InterruptedError:
            continue
    return True


def _open_out():
    """Our own non-blocking open file description of stdout (a fresh open of /proc/self/fd/1), so O_NONBLOCK never
    leaks to the shell that shares fd 1. A regular file (which never blocks) or a failed open: fd 1 as is."""
    try:
        if not stat.S_ISREG(os.fstat(1).st_mode):
            return os.open("/proc/self/fd/1", os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY)
    except OSError:
        pass
    return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--strategy", choices=("translate", "decom"), default="translate")
    ap.add_argument("--passthrough", action="store_true", help="no header, only count sequence classes")
    ap.add_argument("--no-job-control", action="store_true", help="swallow Ctrl+Z without suspending the job")
    ap.add_argument("--counts", help="write sequence-class counts (JSON) here at exit")
    ap.add_argument("--static-title", action="store_true",
                    help="keep the placeholder title instead of mirroring Claude Code's welcome rows")
    ap.add_argument("--mascot-color", type=parse_mascot_color, metavar="'#RRGGBB'",
                    help="override the pinned mascot body color (quote the HEX value)")
    ap.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not cmd:
        ap.error("no command")
    if not os.isatty(0):
        ap.error("stdin is not a terminal")
    rows, cols = _winsize(0)
    lines = [] if args.passthrough else header_lines(cols, os.getcwd(), mascot_color=args.mascot_color)
    n = 0 if args.passthrough else len(lines)
    if not _layout_fits((rows, cols), n):
        ap.error(f"terminal too small: {rows} rows, {cols} columns")
    tr = Translator(n, rows, cols, args.strategy, lines, welcome=not args.passthrough,
                    mirror_text=not args.static_title, mascot_color=args.mascot_color,
                    job_control=not args.no_job_control)

    ready_read, ready_write = os.pipe()
    pid, master = pty.fork()  # child: setsid + controlling terminal on the slave
    if pid == 0:
        os.close(ready_read)
        _set_winsize(0, rows - n, cols)
        os.close(ready_write)
        os.execvp(cmd[0], cmd)
    os.close(ready_write)
    os.read(ready_read, 1)  # wait for forkpty to create the child's process group
    os.close(ready_read)

    rfd, wfd = os.pipe()
    for fd in (rfd, wfd):
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_NONBLOCK)
    signal.set_wakeup_fd(wfd)
    winch = []
    signal.signal(signal.SIGWINCH, lambda *_: winch.append(1))
    stop = []
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda s, _: stop.append(s))
    suspend = []
    continued = []

    def request_suspend(*_):
        suspend.append(True)

    signal.signal(signal.SIGTSTP, request_suspend)
    signal.signal(signal.SIGCONT, lambda *_: continued.append(True))

    saved = termios.tcgetattr(0)
    status = None
    out = _open_out()
    fcntl.fcntl(master, fcntl.F_SETFL, fcntl.fcntl(master, fcntl.F_GETFL) | os.O_NONBLOCK)  # ours alone
    stopped = lambda: bool(stop)  # noqa: E731
    shell_has_terminal = child_paused = False
    input_deadline = None  # monotonic: when a held input prefix is passed on, whatever else is ready
    try:
        tty.setraw(0)
        _write_all(out, tr.setup(), stopped)
        while not stop:
            if suspend or tr.suspend_requested:
                suspend.clear()
                tr.suspend_requested = False
                tr.inbuf = b""
                close_paste, tr.in_paste = tr.in_paste, False
                input_deadline = None
                child_paused = True
                pause_child(pid, stopped)
                restore_terminal(saved, tr, out)
                shell_has_terminal = True
                if stop:
                    break
                continued.clear()
                signal.signal(signal.SIGTSTP, signal.SIG_DFL)
                try:
                    os.kill(os.getpid(), signal.SIGTSTP)
                finally:
                    signal.signal(signal.SIGTSTP, request_suspend)
                # An orphaned outer job can ignore SIGTSTP. If it is still in
                # the foreground, resume it immediately just the same.
                signal.signal(signal.SIGTTIN, signal.SIG_DFL)
                while not stop:
                    try:
                        if os.tcgetpgrp(0) == os.getpgrp():
                            break
                        # Linux checks the foreground pgrp even for a zero-byte
                        # tty read. It can stop us with SIGTTIN without eating
                        # input or racing with a shell's foreground promotion.
                        os.read(0, 0)
                    except OSError as exc:
                        if exc.errno == errno.EIO or (exc.errno == errno.ENOTTY and continued):
                            stop.append(signal.SIGHUP)
                        elif exc.errno != errno.ENOTTY:
                            raise
                        break
                if stop:
                    break
                tty.setraw(0, termios.TCSANOW)
                shell_has_terminal = False
                termios.tcflush(0, termios.TCIFLUSH)
                winch.clear()
                measured = _winsize(0)
                resume_rows, resume_cols = measured if _layout_fits(measured, n) else (tr.rows, tr.cols)
                # Commit the child size while it is paused, before the translator
                # updates its geometry and we attempt the interruptible redraw.
                _set_winsize(master, resume_rows - n, resume_cols)
                _write_all(out, tr.resume_modes(resume_rows, resume_cols), stopped)
                if stop:
                    break
                _killpg(pid, signal.SIGCONT)
                child_paused = False
                _killpg(pid, signal.SIGWINCH)
                if close_paste:
                    _write_all(master, tr.PASTE_END, stopped)
                continue
            deadlines = [d for d in (input_deadline, tr.welcome.deadline if tr.welcome else None) if d is not None]
            timeout = max(0.0, min(deadlines) - time.monotonic()) if deadlines else None
            try:
                ready, _, _ = select.select([0, master, rfd], [], [], timeout)
            except InterruptedError:
                ready = []
            if rfd in ready:
                try:
                    os.read(rfd, 64)
                except BlockingIOError:
                    pass
            if stop or suspend:
                continue
            if winch:
                winch.clear()
                measured = _winsize(0)
                if _layout_fits(measured, n):
                    new_rows, new_cols = measured
                    _set_winsize(master, new_rows - n, new_cols)  # the kernel signals the child's foreground group
                    _write_all(out, tr.resize(*measured), stopped)
            if master in ready:
                try:
                    data = os.read(master, 65536)
                except BlockingIOError:
                    data = None
                except OSError as e:
                    if e.errno != errno.EIO:
                        raise
                    data = b""
                if data == b"":
                    break
                if data:
                    _write_all(out, tr.feed_output(data), stopped)
            update = tr.advance_welcome(time.monotonic())
            if update:
                _write_all(out, update, stopped)
            if 0 in ready:
                data = os.read(0, 65536)
                if data:
                    _write_all(master, tr.feed_input(data), stopped)
            if not tr.input_pending():
                input_deadline = None
            elif input_deadline is None:
                input_deadline = time.monotonic() + INPUT_FLUSH_S
            elif time.monotonic() >= input_deadline:  # a lone Escape: pass it on, however busy the child is
                _write_all(master, tr.flush_input(), stopped)
                input_deadline = None
    finally:
        if not shell_has_terminal:
            restore_terminal(saved, tr, out)
        if child_paused:
            status = reap(pid, hup=True, paused=True)
        try:
            os.close(master)  # the child's terminal hangs up
        except OSError:
            pass
        if not child_paused:
            status = reap(pid, hup=bool(stop))
        if args.counts:
            try:
                if tr.welcome:
                    tr.counts.update(tr.welcome.counts)
                    result = tr.welcome.result or tr.welcome.capture_result()
                    tr.counts[f"mascot_capture_{result}"] += 1
                    tr.counts.setdefault("mascot_mirrored", 0)
                    tr.counts.setdefault("welcome_mirrored", 0)
                with open(args.counts, "w") as f:
                    json.dump({"strategy": "passthrough" if n == 0 else args.strategy, "rows": tr.rows, "cols": tr.cols,
                               "header_rows": n, "child_exit": status, "counts": dict(sorted(tr.counts.items()))},
                              f, indent=1)
            except OSError:
                pass
    if status is None:
        return 1
    return status if status >= 0 else 128 - status


INPUT_FLUSH_S = 0.02  # how long a possible report prefix (or a lone Escape) waits for the rest
RESTORE_WRITE_S = 0.5  # the most the closing escape write may take on a stalled terminal or a full pipe
REAP_STEPS = ((None, 2.0), (signal.SIGTERM, 1.0), (signal.SIGKILL, 1.0))


def pause_child(pid, stopping):
    _killpg(pid, signal.SIGSTOP)
    deadline = time.monotonic() + 0.25
    # Leave unread output queued on the inner PTY. Wait for the stop without
    # consuming the final exit status used by reap.
    while not stopping() and time.monotonic() < deadline:
        if os.waitid(os.P_PID, pid, os.WSTOPPED | os.WEXITED | os.WNOHANG | os.WNOWAIT):
            break
        time.sleep(0.005)


def restore_terminal(saved, tr, out_fd):
    """Undo the raw mode first (TCSANOW: TCSAFLUSH would wait for a stalled terminal to drain), then our modes
    with a bounded, best-effort write: a dead, stalled or full output must not keep termios or the reaping from
    running."""
    try:
        termios.tcsetattr(0, termios.TCSANOW, saved)
        termios.tcflush(0, termios.TCIFLUSH)
    except (OSError, termios.error):
        pass
    data = tr.shell_modes()
    data += f"\x1b[{tr.rows};1H\r\n".encode() if tr.n else b""
    try:
        _write_all(out_fd, data, deadline=time.monotonic() + RESTORE_WRITE_S)
    except OSError:
        pass


def reap(pid, hup, paused=False):
    """Wait for the child, bounded. The child leads its own session and process group (pty.fork), so signals go to
    that group only: our own child and whatever it started there, nothing else. Escalates HUP → TERM → KILL."""
    if hup:
        _killpg(pid, signal.SIGHUP)
    if paused:
        _killpg(pid, signal.SIGCONT)
    for sig, wait in REAP_STEPS:
        if sig is not None:
            _killpg(pid, sig)
        end = time.monotonic() + wait
        while time.monotonic() < end:
            try:
                done, st = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                return None
            if done:
                return os.waitstatus_to_exitcode(st)
            time.sleep(0.02)
    return None


def _killpg(pid, sig):
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


if __name__ == "__main__":
    sys.exit(main())
