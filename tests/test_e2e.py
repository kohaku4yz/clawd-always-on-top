"""End to end: clawd_top.py wrapping fake_child.py on a real PTY, the outer screen emulated by pyte.

pyte stands in for the terminal: these prove the wrapper's PTY, stream and coordinate handling, not Windows
Terminal's own rendering, wheel or selection (those stay pending until checked by eye)."""
import fcntl
import os
import pty
import struct
import signal
import subprocess
import sys
import termios

import pytest

from harness import CHILD, WRAPPER, Session

N = 4  # header rows
CC_LIKE = ["--alt", "--sync", "--margins", "--clear", "--cpr"]


def header_ok(s, cols=80):
    return ("Claude Code" in s.row(0) and s.row(1).startswith("▝▜██████▀")
            and s.row(3) == "─" * cols)


def test_child_has_a_controlling_terminal_and_the_reduced_size(tmp_path):
    s = Session(tmp_path, ["--lines", "3"])
    assert s.ready()
    f = s.facts()
    assert f["isatty"] and f["ttyname"]
    assert f["session_leader"], "child must lead its own session"
    assert f["foreground"], "child must be the terminal's foreground process group"
    assert f["winsize"] == [24 - N, 80]
    assert s.finish() == 0


@pytest.mark.parametrize("strategy", ["translate", "decom"])
def test_header_survives_1000_lines(tmp_path, strategy):
    s = Session(tmp_path, ["--lines", "1000"], strategy=strategy)
    assert s.ready()
    assert header_ok(s)
    # the child's 20 rows hold lines 0981..1000; its status row then overwrites its last row (no margins here)
    assert s.row(N) == "line 0981"
    assert s.row(22) == "line 0999"
    assert s.row(23) == "BOTTOM status"
    assert s.finish() == 0


def test_fullscreen_like_child_translate(tmp_path):
    """Alternate screen, synchronized output, own margins, erase display, cursor-position report."""
    s = Session(tmp_path, ["--lines", "1000", *CC_LIKE])
    assert s.ready()
    assert header_ok(s)
    assert s.row(N) == "after clear"
    assert s.row(23) == "BOTTOM status"
    assert s.facts()["cpr"] == [3, 5], "the child must get its own coordinates back"
    assert s.finish() == 0
    c = s.counts()["counts"]
    assert c["child_margins"] >= 1 and c["header_redraws"] >= 2


def test_decom_breaks_when_the_child_sets_margins(tmp_path):
    """Evidence for the notes: the cheap DECOM variant double-offsets a child that sets its own scroll region."""
    s = Session(tmp_path, ["--lines", "50", "--margins"], strategy="decom")
    assert s.ready()
    assert header_ok(s)
    assert s.row(23) != "BOTTOM status"  # the status row lands inside the region, over the last line
    assert s.finish() == 0


def test_child_origin_mode_translate(tmp_path):
    s = Session(tmp_path, ["--lines", "100", "--margins", "--origin"])
    assert s.ready()
    assert header_ok(s)
    assert s.row(22) == "line 0100" and s.row(23) == "BOTTOM status"
    assert s.finish() == 0


def test_mouse_rows_mapped_and_header_clicks_dropped(tmp_path):
    s = Session(tmp_path, ["--lines", "5", "--mouse"])
    assert s.ready()
    s.send(b"\x1b[<0;10;2M")  # a click on the header: never reaches the child
    s.pump(timeout=0.5)
    assert "mouse" not in s.facts()
    s.send(b"\x1b[<0;10;7M")  # screen row 7 = the child's row 3
    assert s.pump(lambda x: "mouse" in x.facts(), timeout=5)
    assert s.facts()["mouse"] == [10, 7 - N]
    assert s.finish() == 0


def test_resize_passes_reduced_size_and_redraws_header(tmp_path):
    s = Session(tmp_path, ["--lines", "30"])
    assert s.ready()
    s.resize(30, 100)
    assert s.pump(lambda x: x.facts().get("winch"), timeout=5)
    assert s.facts()["winch"][-1] == [30 - N, 100]
    s.pump(timeout=0.5)
    assert header_ok(s, cols=100)
    assert s.finish() == 0


def test_exit_restores_terminal_state(tmp_path):
    s = Session(tmp_path, ["--lines", "10", *CC_LIKE, "--mouse"])
    assert s.ready()
    assert s.finish() == 0
    assert s.screen.margins is None or (s.screen.margins.top, s.screen.margins.bottom) == (0, 23)
    assert not s.screen.cursor.hidden
    import pyte.modes as mo
    assert mo.DECOM not in s.screen.mode


def test_passthrough_counts_only(tmp_path):
    s = Session(tmp_path, ["--lines", "10", *CC_LIKE], strategy="passthrough")
    assert s.ready()
    assert s.facts()["winsize"] == [24, 80]
    assert s.row(23) == "BOTTOM status"
    assert s.finish() == 0
    data = s.counts()
    assert data["header_rows"] == 0
    assert data["counts"]["CSI r"] >= 1 and data["counts"]["CSI ?h:1049"] == 1
    assert all(isinstance(v, int) for v in data["counts"].values())


# -- follow-up to the prototype review (alt screen, cleanup) ---------------------------------------------------

def test_margins_survive_a_terminal_that_resets_them_on_alt_switch(tmp_path):
    s = Session(tmp_path, ["--lines", "100", "--alt"], alt_resets_margins=True)
    assert s.ready()
    assert (s.screen.margins.top, s.screen.margins.bottom) == (N, 23)
    assert header_ok(s)
    assert s.finish() == 0


def test_child_failure_exit_code_and_restore(tmp_path):
    s = Session(tmp_path, ["--lines", "5", "--exit-code", "3", "--mouse", "--alt"])
    code, secs = s.wait_exit()
    assert code == 3 and secs < 5
    assert s.screen.margins is None or (s.screen.margins.top, s.screen.margins.bottom) == (0, 23)


def _gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    with open(f"/proc/{pid}/stat") as f:  # a zombie not yet reaped by init counts as gone
        return f.read().split(")")[-1].split()[0] == "Z"


@pytest.mark.parametrize("ignore", [[], ["--ignore-hup"], ["--ignore-hup", "--ignore-term"]])
def test_external_termination_is_bounded(tmp_path, ignore):
    s = Session(tmp_path, ["--lines", "5", *ignore])
    assert s.ready()
    child = s.facts()["pid"]
    os.kill(s.pid, signal.SIGTERM)
    code, secs = s.wait_exit()
    assert code is not None and secs < 5, "wrapper must not hang on a child that ignores signals"
    assert _gone(child)


def test_restores_termios_even_when_the_terminal_write_fails(tmp_path):
    """stdout is a pipe nobody reads (writes fail at once); stdin is a terminal whose settings must come back."""
    master, slave = pty.openpty()
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    before = termios.tcgetattr(slave)
    r, w = os.pipe()
    os.close(r)
    report = tmp_path / "report.json"
    proc = subprocess.Popen([sys.executable, "-I", str(WRAPPER), "--", sys.executable, "-I", str(CHILD),
                             "--report", str(report), "--lines", "3"],
                            stdin=slave, stdout=w, stderr=subprocess.DEVNULL)
    os.close(w)
    try:
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode != 2, "must get past argument checks into raw mode"
    assert termios.tcgetattr(slave) == before
    os.close(master)
    os.close(slave)


def test_lone_escape_reaches_the_child_quickly(tmp_path):
    import time
    s = Session(tmp_path, ["--lines", "3"])
    assert s.ready()
    sent = time.time()
    s.send(b"\x1b")
    assert s.pump(lambda x: "short_escape_input" in x.facts(), timeout=3)
    got, data = s.facts()["short_escape_input"]
    assert data == "1b" and got - sent < 0.2
    assert s.finish() == 0


# -- follow-up to the hardening review (input deadline under load, blocked output) ----------------------------

def test_lone_escape_reaches_the_child_while_it_floods_output(tmp_path):
    import time
    s = Session(tmp_path, ["--lines", "3", "--spam"])
    assert s.ready()
    s.pump(timeout=0.3)  # the flood is running
    sent = time.time()
    s.send(b"\x1b")
    assert s.pump(lambda x: "short_escape_input" in x.facts(), timeout=3), "Escape starved by child output"
    got, data = s.facts()["short_escape_input"]
    assert data == "1b" and got - sent < 0.3
    s.send(b"\x1b[<0;5;9M")  # a report still maps under load
    assert s.pump(lambda x: "mouse" in x.facts(), timeout=3)
    assert s.facts()["mouse"] == [5, 9 - N]
    assert s.finish() == 0


def _children(pid):
    try:
        with open(f"/proc/{pid}/task/{pid}/children") as f:
            return [int(x) for x in f.read().split()]
    except OSError:
        return []


@pytest.mark.parametrize("prefill", [False, True])
def test_full_output_pipe_does_not_block_exit(tmp_path, prefill):
    """stdout is a pipe whose reader stays open but never reads: the wrapper stalls writing (mid-relay, or with
    prefill already at its first byte, so even a few bytes can't fit). SIGTERM must still restore termios, reap
    the owned child and exit, in bounded time."""
    import time
    master, slave = pty.openpty()
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    before = termios.tcgetattr(slave)
    r, w = os.pipe()  # r stays open and unread
    if prefill:  # fill it to the last byte through our own non-blocking open (w itself stays blocking)
        fill = os.open(f"/proc/self/fd/{w}", os.O_WRONLY | os.O_NONBLOCK)
        try:
            while True:
                os.write(fill, b"x")
        except BlockingIOError:
            pass
        os.close(fill)
    proc = subprocess.Popen([sys.executable, "-I", str(WRAPPER), "--", sys.executable, "-I", str(CHILD),
                             "--report", str(tmp_path / "report.json"), "--lines", "20000"],
                            stdin=slave, stdout=w, stderr=subprocess.DEVNULL)
    os.close(w)
    try:
        deadline = time.time() + 10
        while time.time() < deadline and termios.tcgetattr(slave) == before:
            time.sleep(0.05)  # wait until the wrapper is in raw mode
        time.sleep(1.5)  # 20,000 lines fill the 64 KiB pipe long before this (or it was full from the start)
        assert fcntl.ioctl(r, termios.FIONREAD, b"\0" * 4) != b"\0" * 4  # the pipe holds data nobody reads
        kids = _children(proc.pid)
        assert kids, "the wrapper's child must be running"
        start = time.time()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
        assert time.time() - start < 5
        assert termios.tcgetattr(slave) == before
        assert all(_gone(k) for k in kids)
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(r)
        os.close(master)
        os.close(slave)


def test_header_eyes_are_black_holes_on_screen(tmp_path):
    s = Session(tmp_path, ["--lines", "3"])
    assert s.ready()
    row = s.screen.buffer[0]
    assert [row[x].data for x in range(8)] == list(" ▐▛███▛█")
    assert all(row[x].bg in ("000000", "black") for x in range(2, 8))  # the body behind the eyes
    assert row[1].bg == "default" and row[11].data == "C"  # title column as in Claude Code
    assert s.finish() == 0


def test_header_mirrors_the_childs_welcome_rows(tmp_path):
    s = Session(tmp_path, ["--lines", "40", "--welcome", "--alt"])
    assert s.ready()
    assert [s.row(i)[11:] for i in range(3)] == ["Claude Code v0.0.0-fake", "Fake model", "/fake/dir"]
    assert header_ok(s)
    assert s.finish() == 0
    assert s.counts()["counts"]["welcome_mirrored"] == 1


JOB_KEYS = {
    "plain": b"\x1a",
    "kitty": b"\x1b[122;5u",
    "xterm": b"\x1b[27;5;122~",
    "win32": b"\x1b[90;44;26;1;8;1_",
}
KEYBOARD_MODES = {
    "plain": (b"", b""),
    "kitty": (b"\x1b[>5u", b"\x1b[<u"),
    "xterm": (b"\x1b[>4;2m", b"\x1b[>4m"),
    "win32": (b"\x1b[?9001h", b"\x1b[?9001l"),
}


@pytest.fixture
def job_session(tmp_path):
    from harness import JobSession

    sessions = []

    def start(encoding="plain", **kwargs):
        s = JobSession(tmp_path, ["--lines", "3", "--alt", "--mouse", "--job-control", encoding], **kwargs)
        sessions.append(s)
        assert s.ready()
        return s

    yield start
    for session in sessions:
        session.close()


def _process_state(pid):
    with open(f"/proc/{pid}/stat") as f:
        return f.read().rsplit(")", 1)[1].split()[0]


def _assert_suspended(s, child, before):
    status = s.wait_status()
    assert status is not None and os.WIFSTOPPED(status), s.facts()
    assert os.WSTOPSIG(status) == signal.SIGTSTP
    assert _process_state(child) == "T"
    assert termios.tcgetattr(s.master) == before
    assert s.screen.margins is None or (s.screen.margins.top, s.screen.margins.bottom) == (0, 23)
    assert not s.screen.cursor.hidden
    assert b"\x1b[?1049l" in s.output
    assert b"\x1b>" in s.output
    for mode in (1000, 1004, 1006, 2004):
        assert mode << 5 not in s.screen.mode


# Read the shell baseline before the wrapper enters raw mode.
@pytest.mark.parametrize("encoding", JOB_KEYS)
def test_ctrl_z_stops_and_fg_restores_job(job_session, encoding):
    s = job_session(encoding)
    child = s.facts()["pid"]
    before = s.shell_termios
    raw = termios.tcgetattr(s.master)
    s.output.clear()
    key = JOB_KEYS[encoding]
    s.send(key[:3])
    if len(key) > 3:
        s.send(key[3:])
    _assert_suspended(s, child, before)
    _, off = KEYBOARD_MODES[encoding]
    assert off in s.output
    s.send(b"stopped-input")
    winches = len(s.facts()["winch"])
    s.output.clear()
    s.command("fg")
    assert s.pump(lambda s: s.facts()["resumes"] == 1 and len(s.facts()["winch"]) > winches
                  and s.row(N) == "repaint after continue", timeout=2)
    assert s.facts()["winch"][-1] == [20, 80]
    assert _process_state(child) != "T"
    assert termios.tcgetattr(s.master) == raw
    assert header_ok(s)
    assert s.row(N) == "repaint after continue"
    assert s.screen.margins.top == N
    assert s.screen.cursor.hidden
    assert b"\x1b=" in s.output
    for mode in (1000, 1004, 1006, 2004):
        assert mode << 5 in s.screen.mode
    on, _ = KEYBOARD_MODES[encoding]
    assert on in s.output
    s.send(b"after")
    assert s.pump(lambda s: s.facts()["input"] == b"after".hex(), timeout=2)
    assert s.facts()["suspends"] == 0


def test_external_suspend_and_background_resume(job_session):
    s = job_session()
    child = s.facts()["pid"]
    os.kill(s.pid, signal.SIGTSTP)
    _assert_suspended(s, child, s.shell_termios)
    s.output.clear()
    s.command("bg")
    status = s.wait_status()
    assert status is not None and os.WIFSTOPPED(status)
    assert os.WSTOPSIG(status) == signal.SIGTTIN
    assert _process_state(child) == "T"
    assert termios.tcgetattr(s.master) == s.shell_termios
    assert not s.output and s.facts()["resumes"] == 0
    s.command("fg")
    assert s.pump(lambda s: s.facts()["resumes"] == 1 and s.facts()["winch"], timeout=2)
    assert header_ok(s)


@pytest.mark.parametrize("end", ["hangup", "term"])
def test_termination_while_stopped_is_bounded(job_session, end):
    s = job_session()
    child = s.facts()["pid"]
    s.send(b"\x1a")
    _assert_suspended(s, child, s.shell_termios)
    s.command("take-tty")
    if end == "hangup":
        s.hangup()
    else:
        os.kill(s.pid, signal.SIGTERM)
        # A caught signal stays pending until the kernel continues the shell job.
        os.kill(s.pid, signal.SIGCONT)
    status = s.wait_status(timeout=2)
    assert status is not None and os.WIFEXITED(status)
    assert _gone(child)
    if end == "term":
        assert termios.tcgetattr(s.master) == s.shell_termios


def test_no_job_control_eats_keys_and_keeps_paste(job_session):
    s = job_session("kitty", wrapper_args=["--no-job-control"], strategy="passthrough")
    s.send(b"".join(JOB_KEYS.values()) + b"after")
    assert s.pump(lambda s: s.facts()["input"] == b"after".hex(), timeout=2)
    paste = b"\x1b[200~" + b"".join(JOB_KEYS.values()) + b"\x1b[201~"
    s.send(paste)
    assert s.pump(lambda s: s.facts()["input"] == (b"after" + paste).hex(), timeout=2)
    assert s.command("wait") is None
    assert s.facts()["suspends"] == 0


def test_resize_while_suspended(job_session):
    s = job_session()
    s.send(b"\x1a")
    _assert_suspended(s, s.facts()["pid"], s.shell_termios)
    s.resize(30, 100)
    s.command("fg")
    assert s.pump(lambda s: [26, 100] in s.facts()["winch"], timeout=2)
    assert header_ok(s, cols=100)
    assert (s.screen.margins.top, s.screen.margins.bottom) == (N, 29)


def test_external_suspend_closes_an_interrupted_paste(job_session):
    s = job_session()
    partial = b"\x1b[200~partial"
    s.send(partial)
    assert s.pump(lambda s: s.facts()["input"] == partial.hex(), timeout=2)
    s.output.clear()
    os.kill(s.pid, signal.SIGTSTP)
    _assert_suspended(s, s.facts()["pid"], s.shell_termios)
    s.command("fg")
    ended = partial + b"\x1b[201~"
    assert s.pump(lambda s: s.facts()["input"] == ended.hex(), timeout=2)
    s.output.clear()
    s.send(b"\x1a")
    _assert_suspended(s, s.facts()["pid"], s.shell_termios)


def test_resize_during_resume_is_not_lost(job_session, tmp_path):
    wrapper = tmp_path / "resize_on_resume.py"
    wrapper.write_text(f"""
import fcntl
import os
import signal
import struct
import sys
import termios

sys.path.insert(0, {str(WRAPPER.parent)!r})
import clawd_top

real_winsize = clawd_top._winsize
reads = 0

def resize_after_read(fd):
    global reads
    rows, cols = real_winsize(fd)
    reads += 1
    if reads == 2:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        os.kill(os.getpid(), signal.SIGWINCH)
    return rows, cols

clawd_top._winsize = resize_after_read
sys.exit(clawd_top.main())
""")
    s = job_session(wrapper=wrapper)
    s.send(b"\x1a")
    _assert_suspended(s, s.facts()["pid"], s.shell_termios)
    s.screen.resize(30, 100)
    s.command("fg")
    assert s.pump(lambda s: [26, 100] in s.facts()["winch"] and header_ok(s, cols=100), timeout=2)


@pytest.mark.parametrize("shrink", ["active", "stopped"])
def test_short_pane_keeps_last_size_through_fg_and_grow(job_session, shrink):
    s = job_session()
    child = s.facts()["pid"]
    if shrink == "active":
        s.resize(3, 60)
        s.send(b"shrink-seen")
        assert s.pump(lambda s: s.facts()["input"] == b"shrink-seen".hex(), timeout=2)
    s.send(b"\x1a")
    _assert_suspended(s, child, s.shell_termios)
    if shrink == "stopped":
        s.resize(3, 60)
    winches = len(s.facts()["winch"])
    s.command("fg")
    assert s.pump(lambda s: s.facts()["resumes"] == 1 and len(s.facts()["winch"]) > winches, timeout=2)
    assert s.facts()["winch"][-1] == [20, 80]
    assert _process_state(child) not in ("T", "Z")
    s.resize(30, 100)
    assert s.pump(lambda s: s.facts()["winch"][-1] == [26, 100] and header_ok(s, cols=100), timeout=2)
    assert (s.screen.margins.top, s.screen.margins.bottom) == (N, 29)


def test_short_pane_exit_uses_the_last_applied_size(job_session):
    s = job_session()
    child = s.facts()["pid"]
    s.resize(3, 60)
    s.send(b"q")
    status = s.wait_status()
    assert status is not None and os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
    assert _gone(child)
    assert termios.tcgetattr(s.master) == s.shell_termios
    counts = s.counts()
    assert (counts["rows"], counts["cols"]) == (24, 80)
    assert b"\x1b[24;1H" in s.output


def test_interrupted_fg_reports_the_size_applied_to_the_child(job_session, tmp_path):
    wrapper = tmp_path / "interrupt_resume.py"
    applied = tmp_path / "applied-size"
    signals = tmp_path / "signals"
    wrapper.write_text(f"""
import os
from pathlib import Path
import signal
import sys

sys.path.insert(0, {str(WRAPPER.parent)!r})
import clawd_top

write_all = clawd_top._write_all
set_winsize = clawd_top._set_winsize
killpg = clawd_top._killpg

def record_size(fd, rows, cols):
    set_winsize(fd, rows, cols)
    Path({str(applied)!r}).write_text(f"{{rows}} {{cols}}")

def record_signal(pid, sig):
    with Path({str(signals)!r}).open("a") as log:
        print(sig.name, file=log)
    killpg(pid, sig)

def interrupt_resume(fd, data, *args, **kwargs):
    if b"\\x1b[5;30r" in data:
        os.kill(os.getpid(), signal.SIGTERM)
    return write_all(fd, data, *args, **kwargs)

clawd_top._set_winsize = record_size
clawd_top._write_all = interrupt_resume
clawd_top._killpg = record_signal
sys.exit(clawd_top.main())
""")
    s = job_session(wrapper=wrapper)
    child = s.facts()["pid"]
    s.send(b"\x1a")
    _assert_suspended(s, child, s.shell_termios)
    s.resize(30, 100)
    s.command("fg")
    status = s.wait_status()
    assert status is not None and os.WIFEXITED(status)
    assert _gone(child)
    counts = s.counts()
    assert applied.read_text() == f"{counts['rows'] - N} {counts['cols']}" == "26 100"
    assert signals.read_text().splitlines() == ["SIGSTOP", "SIGHUP", "SIGCONT"]
