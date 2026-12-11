#!/usr/bin/env python3
"""Deterministic fake child for clawd_top.py tests: does what a fullscreen TUI does, and reports what it saw.

  fake_child.py --report FILE [--lines N] [--alt] [--margins] [--origin] [--clear] [--sync] [--cpr] [--mouse]

Writes FILE (JSON) once drawn ("ready": true), and again at exit: controlling-terminal facts (session leader,
foreground process group, winsize), the cursor-position report it got, the first mouse report, SIGWINCH sizes.
Exits on "q" (or after 20 s).
"""
import argparse
import fcntl
import json
import os
import re
import select
import signal
import struct
import sys
import termios
import time
import tty


def winsize():
    r, c, _, _ = struct.unpack("HHHH", fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))
    return [r, c]


def out(s):
    os.write(1, s.encode())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", required=True)
    ap.add_argument("--lines", type=int, default=1000)
    for flag in ("alt", "margins", "origin", "clear", "sync", "cpr", "mouse", "ignore_hup", "ignore_term", "spam", "welcome"):
        ap.add_argument(f"--{flag.replace('_', '-')}", dest=flag, action="store_true")
    ap.add_argument("--exit-code", type=int, help="exit with this code right after drawing")
    ap.add_argument("--job-control", choices=("plain", "kitty", "xterm", "win32"))
    a = ap.parse_args()

    if a.ignore_hup:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if a.ignore_term:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    facts = {
        "pid": os.getpid(),
        "isatty": os.isatty(0),
        "ttyname": os.ttyname(0).startswith("/dev/pts/"),
        "session_leader": os.getsid(0) == os.getpid(),
        "foreground": os.tcgetpgrp(0) == os.getpgrp(),
        "winsize": winsize(),
        "winch": [],
    }

    def save(**extra):
        facts.update(extra)
        tmp = a.report + ".tmp"
        with open(tmp, "w") as f:
            json.dump(facts, f)
        os.replace(tmp, a.report)

    signal.signal(signal.SIGWINCH, lambda *_: facts["winch"].append(winsize()))
    saved = termios.tcgetattr(0)
    tty.setraw(0)
    keys = {
        "plain": b"\x1a", "kitty": b"\x1b[122;5u", "xterm": b"\x1b[27;5;122~",
        "win32": b"\x1b[90;44;26;1;8;1_",
    }
    key = keys.get(a.job_control)
    if key:
        facts.update(input="", suspends=0, resumes=0)
        cooked_for_suspend = False

        def resume(*_):
            nonlocal cooked_for_suspend
            if cooked_for_suspend:
                tty.setraw(0)
                cooked_for_suspend = False
            facts["resumes"] += 1

        signal.signal(signal.SIGCONT, resume)
    rows, _ = facts["winsize"]
    try:
        if a.alt:
            out("\x1b[?1049h")
        if a.mouse:
            out("\x1b[?1000h\x1b[?1006h")
        if key:
            out("\x1b[?1004;2004h\x1b[?25l\x1b=")
            out({"kitty": "\x1b[>5u", "xterm": "\x1b[>4;2m", "win32": "\x1b[?9001h"}.get(a.job_control, ""))
        if a.sync:
            out("\x1b[?2026h")
        body = rows
        if a.margins:
            body = rows - 1
            out(f"\x1b[1;{body}r")  # keep the last row for a status line
        if a.origin:
            out("\x1b[?6h")
        out("\x1b[1;1H")
        if a.welcome:  # a Claude Code-like welcome: logo + words placed with CHA, then CR LF
            out("\r\n \x1b[38;5;174m▐\x1b[48;5;16m▛███▛█\x1b[12G\x1b[39m\x1b[49m\x1b[1mClaude\x1b[19GCode"
                "\x1b[22m\x1b[24G\x1b[38;5;246mv0.0.0-fake\x1b[39m\r\n\x1b[38;5;174m▝▜\x1b[48;5;16m█████\x1b[49m█▀"
                "\x1b[12G\x1b[38;5;246mFake\x1b[17Gmodel\x1b[39m\r\n\x1b[38;5;174m ▝▝\x1b[7G▝▝\x1b[12G"
                "\x1b[38;5;246m/fake/dir\x1b[39m\r\n\r\n")
        for i in range(1, a.lines + 1):
            out(f"line {i:04d}" + ("\r\n" if i < a.lines else ""))
        if a.clear:
            out("\x1b[2J\x1b[1;1Hafter clear")
        if a.origin:
            out("\x1b[?6l")
        out(f"\x1b[{rows};1HBOTTOM status")
        if a.sync:
            out("\x1b[?2026l")
        if a.cpr:
            out("\x1b[3;5H\x1b[6n")
            reply = read_until(rb"\x1b\[(\d+);(\d+)R", 3)
            facts["cpr"] = [int(reply.group(1)), int(reply.group(2))] if reply else None
        save(ready=True)
        if a.exit_code is not None:
            return a.exit_code

        deadline, buf, seen = time.time() + 20, b"", 0
        consumed = seen_resumes = 0
        while time.time() < deadline:
            if key and facts["resumes"] != seen_resumes:
                seen_resumes = facts["resumes"]
                out("\x1b[1;1Hrepaint after continue")
                save()
            if len(facts["winch"]) != seen:
                seen = len(facts["winch"])
                save()
            if a.spam:  # keep the wrapper's child side busy the whole time: no pause between writes
                out("spam " * 800 + "\r\n")
            try:
                r, _, _ = select.select([0], [], [], 0 if a.spam else 0.2)
            except InterruptedError:
                continue
            if not r:
                continue
            try:
                chunk = os.read(0, 4096)
            except OSError:  # the terminal hung up (an ignored HUP): idle until killed
                time.sleep(0.2)
                continue
            if not chunk:
                time.sleep(0.2)
                continue
            buf += chunk
            if key:
                facts["input"] = buf.hex()
                offset = buf.find(key, consumed)
                if offset >= 0:
                    # Ink leaves raw mode, then stops its orphaned process group.
                    consumed = offset + len(key)
                    if buf.rfind(b"\x1b[200~", 0, offset) <= buf.rfind(b"\x1b[201~", 0, offset):
                        termios.tcsetattr(0, termios.TCSANOW, saved)
                        cooked_for_suspend = True
                        facts["suspends"] += 1
                        save()
                        os.kill(0, signal.SIGTSTP)
                save()
            if b"\x1b" in chunk and len(chunk) <= 8:
                facts["short_escape_input"] = [time.time(), chunk.hex()]
                save()
            m = re.search(rb"\x1b\[<(\d+);(\d+);(\d+)[Mm]", buf)
            if m and "mouse" not in facts:
                facts["mouse"] = [int(m.group(2)), int(m.group(3))]
                save()
            if b"q" in re.sub(rb"\x1b\[[^A-Za-z~]*[A-Za-z~]", b"", buf):
                break
    finally:
        out("\x1b[r\x1b[?6l\x1b[?1000l\x1b[?1006l" + ("\x1b[?1049l" if a.alt else ""))
        termios.tcsetattr(0, termios.TCSAFLUSH, saved)
        save(exited=True)


def read_until(pattern, timeout):
    buf, end = b"", time.time() + timeout
    while time.time() < end:
        r, _, _ = select.select([0], [], [], 0.1)
        if r:
            buf += os.read(0, 1024)
            m = re.search(pattern, buf)
            if m:
                return m
    return None


if __name__ == "__main__":
    sys.exit(main())
