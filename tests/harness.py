"""Run clawd_top.py (wrapping fake_child.py) on a PTY whose other end is a pyte screen: the stand-in for the real
terminal. pyte answers cursor-position requests back into the wrapper's input, as a terminal would."""
import fcntl
import json
import os
import pty
import select
import signal
import struct
import sys
import termios
import time
from pathlib import Path

import pyte

HERE = Path(__file__).resolve().parent.parent
WRAPPER, CHILD = HERE / "clawd_top.py", HERE / "fake_child.py"


class AltResetScreen(pyte.Screen):
    """A terminal that resets the scroll region when switching to or from the alternate screen (pyte itself
    ignores those modes): the worst case for the wrapper."""

    def _alt(self, modes, kwargs):
        return kwargs.get("private") and any(m in (47, 1047, 1049) for m in modes)

    def set_mode(self, *modes, **kwargs):
        if self._alt(modes, kwargs):
            self.margins = None
        super().set_mode(*modes, **kwargs)

    def reset_mode(self, *modes, **kwargs):
        if self._alt(modes, kwargs):
            self.margins = None
        super().reset_mode(*modes, **kwargs)


class Session:
    def __init__(self, tmp, child_args=(), strategy="translate", rows=24, cols=80, wrap=True,
                 alt_resets_margins=False, wrapper_args=(), wrapper=WRAPPER):
        self.report = Path(tmp) / "report.json"
        self.counts_file = Path(tmp) / "counts.json"
        child = [sys.executable, "-I", str(CHILD), "--report", str(self.report), *child_args]
        mode = ["--passthrough"] if strategy == "passthrough" else ["--strategy", strategy]
        cmd = ([sys.executable, "-I", str(wrapper), *mode, *wrapper_args, "--counts", str(self.counts_file), "--"]
               + child) if wrap else child
        self.screen = (AltResetScreen if alt_resets_margins else pyte.Screen)(cols, rows)
        self.stream = pyte.ByteStream(self.screen)
        self.screen.write_process_input = lambda s: os.write(self.master, s.encode())
        self.master = self.spawn(cmd, rows, cols)

    def spawn(self, cmd, rows, cols):
        self.pid, master = pty.fork()
        if self.pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            os.execv(cmd[0], cmd)
        return master

    def pump(self, until=lambda s: False, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            r, _, _ = select.select([self.master], [], [], 0.05)
            if r:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    return until(self)
                if not data:
                    return until(self)
                self.stream.feed(data)
            elif until(self):
                return True
        return until(self)

    def facts(self):
        try:
            return json.loads(self.report.read_text())
        except (OSError, ValueError):
            return {}

    def ready(self):
        return self.pump(lambda s: s.facts().get("ready", False))

    def send(self, data):
        os.write(self.master, data)

    def resize(self, rows, cols):
        self.screen.resize(rows, cols)
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        os.kill(self.pid, signal.SIGWINCH)  # the wrapper is the outer pty's foreground process

    def wait_exit(self, timeout=10):
        """Drain output until the wrapper exits; return (exit code, seconds) or (None, timeout)."""
        start = time.time()
        while time.time() - start < timeout:
            self.pump(timeout=0.1)
            done, st = os.waitpid(self.pid, os.WNOHANG)
            if done:
                os.close(self.master)
                return os.waitstatus_to_exitcode(st), time.time() - start
        return None, timeout

    def finish(self):
        self.send(b"q")
        self.pump(lambda s: s.facts().get("exited", False), timeout=10)
        self.pump(timeout=1)
        _, st = os.waitpid(self.pid, 0)
        os.close(self.master)
        return os.waitstatus_to_exitcode(st)

    def counts(self):
        return json.loads(self.counts_file.read_text())

    def row(self, i):
        return self.screen.display[i].rstrip()


class JobSession(Session):
    """A shell-like PTY session leader that owns and waits for the wrapper's separate job."""

    def spawn(self, cmd, rows, cols):
        req_read, self.req = os.pipe()
        self.reply, reply_write = os.pipe()
        self.shell, master = pty.fork()
        if self.shell == 0:
            os.close(self.req)
            os.close(self.reply)
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            signal.signal(signal.SIGTTOU, signal.SIG_IGN)
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            before = termios.tcgetattr(0)
            before[-1] = [x.hex() for x in before[-1]]
            start_read, start_write = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(start_write)
                os.setpgid(0, 0)
                os.read(start_read, 1)
                for sig in (signal.SIGHUP, signal.SIGTTOU):
                    signal.signal(sig, signal.SIG_DFL)
                os.execv(cmd[0], cmd)
            os.close(start_read)
            os.setpgid(pid, pid)
            os.tcsetpgrp(0, pid)
            os.close(start_write)

            def hangup(*_):
                # Like a shell exiting on terminal hangup, wake its stopped job.
                try:
                    os.killpg(pid, signal.SIGHUP)
                    os.killpg(pid, signal.SIGCONT)
                except ProcessLookupError:
                    pass

            signal.signal(signal.SIGHUP, hangup)
            os.write(reply_write, (json.dumps([pid, before]) + "\n").encode())
            status = None
            with os.fdopen(req_read, "rb") as requests:
                for request in requests:
                    if request in (b"fg\n", b"bg\n", b"take-tty\n"):
                        os.tcsetpgrp(0, pid if request == b"fg\n" else os.getpgrp())
                        if request != b"take-tty\n":
                            os.killpg(pid, signal.SIGCONT)
                        result = None
                    elif request == b"wait\n":
                        if status is not None:
                            result = status
                        else:
                            done, st = os.waitpid(pid, os.WNOHANG | os.WUNTRACED)
                            result = st if done else None
                            if done and not os.WIFSTOPPED(st):
                                status = st
                    else:
                        break
                    os.write(reply_write, (json.dumps(result) + "\n").encode())
            if status is None:
                # Terminate only our still-unreaped wrapper. It owns the
                # inner PTY and its child group.
                try:
                    os.killpg(pid, signal.SIGTERM)
                    os.killpg(pid, signal.SIGCONT)
                except ProcessLookupError:
                    pass
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    done, _ = os.waitpid(pid, os.WNOHANG)
                    if done:
                        break
                    time.sleep(0.02)
                else:
                    os.killpg(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
            os._exit(0)
        os.close(req_read)
        os.close(reply_write)
        self.responses = os.fdopen(self.reply, "rb")
        self.pid, self.shell_termios = json.loads(self.responses.readline())
        self.shell_termios[-1] = [bytes.fromhex(x) for x in self.shell_termios[-1]]
        self.output = bytearray()
        feed = self.stream.feed

        def capture(data):
            self.output.extend(data)
            feed(data)

        self.stream.feed = capture
        return master

    def command(self, name):
        os.write(self.req, name.encode() + b"\n")
        ready, _, _ = select.select([self.reply], [], [], 2)
        assert ready, f"test shell timed out on {name}"
        return json.loads(self.responses.readline())

    def wait_status(self, timeout=2):
        status = None
        end = time.monotonic() + timeout
        while status is None and time.monotonic() < end:
            if self.master is not None:
                self.pump(timeout=0.05)
            else:
                time.sleep(0.02)
            status = self.command("wait")
        return status

    def hangup(self):
        os.close(self.master)
        self.master = None

    def close(self):
        os.close(self.req)
        self.responses.close()
        os.waitpid(self.shell, 0)
        if self.master is not None:
            self.hangup()
