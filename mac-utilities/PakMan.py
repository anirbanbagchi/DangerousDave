#!/usr/bin/env python3
"""
PakMan — a graphical, fast, careful Python package updater.
----------------------------------------------------------
Author :  Anirban Bagchi

Python 3.10+, standard library only.
"""

from __future__ import annotations

import argparse
import codecs
import datetime
import fcntl
import fnmatch
import glob
import importlib.util
import json
import logging
import logging.handlers
import os
import re
import shlex
import shutil
import signal
import site
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

VERSION = "3.3.0"

HOME = Path.home()
LOG_PATH = HOME / ".pakman.log"
HISTORY_PATH = HOME / ".pakman_history.jsonl"
LOCK_PATH = HOME / ".pakman.lock"
CONFIG_PATH = HOME / ".pakmanrc.json"
ROLLBACK_GLOB = ".pakman_rollback_*.txt"

MAX_ROLLBACKS = 5
MAX_HISTORY = 500           # history records retained in the JSONL file
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUPS = 3

# Where other interpreters are looked for. Never PATH: anything can put a
# directory there, and whatever is found gets run.
INTERPRETER_GLOBS = [
    "/Library/Frameworks/Python.framework/Versions/3.*/bin/python3",
    "/opt/homebrew/bin/python3.[0-9]*",
    "/usr/local/bin/python3.[0-9]*",
    "~/.pyenv/versions/*/bin/python3",
    "~/.local/share/uv/python/*/bin/python3",
]
PROBE_TIMEOUT = 15          # seconds an interpreter gets to describe itself

# PEP 508 project name rules — reject anything else before it reaches pip.
VALID_PKG = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$")

# Exit codes for scripting/cron use
EXIT_OK = 0          # success, nothing to do or all upgrades succeeded
EXIT_FATAL = 1       # unrecoverable error
EXIT_FAILURES = 2    # run completed but one or more packages failed
EXIT_OUTDATED = 3    # --check-only found outdated packages
EXIT_INTERRUPT = 130 # Ctrl-C / SIGTERM

# Synthetic exit codes used only in audit lines and error paths.
RC_NOT_FOUND = 127
RC_TIMEOUT = 124
# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------

class _SecureRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating handler that keeps every file it opens at mode 0600."""

    def _open(self):
        stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        return stream


_logger = logging.getLogger("pakman")
_logger.setLevel(logging.DEBUG)
_logger.propagate = False
_log_enabled = False


def setup_logging() -> bool:
    """Attach the rotating 0600 file handler. Returns False if the log is unusable."""
    global _log_enabled
    try:
        LOG_PATH.touch(mode=0o600, exist_ok=True)
        os.chmod(LOG_PATH, 0o600)
        handler = _SecureRotatingFileHandler(
            LOG_PATH, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS
        )
    except OSError:
        _logger.addHandler(logging.NullHandler())
        return False
    handler.setFormatter(
        logging.Formatter("[%(asctime)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    _logger.addHandler(handler)
    _log_enabled = True
    return True


def log(message: str) -> None:
    _logger.info(message)


def audit(cmd: list[str], rc: int, note: str = "") -> None:
    """One AUDIT line per subprocess call: exact command, exit code, duration."""
    suffix = f" {note}" if note else ""
    log(f"AUDIT: {shlex.join(cmd)} -> exit {rc}{suffix}")

# --------------------------------------------------------------------------
# Terminal presentation
# --------------------------------------------------------------------------

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[91m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
BLUE = "\033[94m"
MAGENTA = "\033[95m"
CYAN = "\033[96m"
GREY = "\033[90m"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

GLYPHS_UNICODE = {
    "tl": "╭", "tr": "╮", "bl": "╰", "br": "╯",
    "h": "─", "v": "│", "lt": "├", "rt": "┤",
    "tt": "┬", "bt": "┴", "x": "┼",
    "bullet": "•", "arrow": "→",
    "ok": "✔", "fail": "✖", "warn": "⚠", "skip": "↷",
    "pin": "\U0001f4cc", "full": "█", "half": "▒", "empty": "░",
    "logo": "\U0001f4e6", "down": "⬇", "up": "⬆", "broom": "\U0001f9f9",
    "clock": "⏱", "note": "\U0001f4dd", "disk": "\U0001f4be", "search": "\U0001f50d",
    "sync": "\U0001f504", "stop": "⏹",
}

GLYPHS_ASCII = {
    "tl": "+", "tr": "+", "bl": "+", "br": "+",
    "h": "-", "v": "|", "lt": "+", "rt": "+",
    "tt": "+", "bt": "+", "x": "+",
    "bullet": "*", "arrow": "->",
    "ok": "OK", "fail": "XX", "warn": "!!", "skip": ">>",
    "pin": "[pin]", "full": "#", "half": "=", "empty": ".",
    "logo": "", "down": "", "up": "", "broom": "",
    "clock": "", "note": "", "disk": "", "search": "", "sync": "", "stop": "",
}

SPINNER_UNICODE = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPINNER_ASCII = "|/-\\"

# A pipe or log file has no edge to fit: clipping there would simply lose text.
NON_TTY_WIDTH = 10_000


def char_width(ch: str) -> int:
    """Terminal columns one character occupies.

    Emoji and CJK are double-width, and combining marks, variation selectors
    and joiners take no space of their own. Counting them all as one column
    is what pushes a box border out of true.
    """
    if unicodedata.combining(ch):
        return 0
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def vislen(text: str) -> int:
    """Terminal columns a string occupies, ignoring ANSI escape sequences."""
    return sum(char_width(ch) for ch in ANSI_RE.sub("", text))


_ELLIPSIS = "…"


def clip(text: str, width: int) -> str:
    """Truncate to at most `width` terminal columns, ANSI-aware.

    Never splits a double-width character: if only one column is left, the
    character is dropped rather than half-drawn. Callers that need the result
    to fill the width exactly pad it afterwards.
    """
    if width <= 0:
        return ""
    if vislen(text) <= width:
        return text
    tail = _ELLIPSIS if width > vislen(_ELLIPSIS) else ""
    budget = width - vislen(tail)
    out, seen, i, styled = [], 0, 0, False
    while i < len(text):
        m = ANSI_RE.match(text, i)
        if m:
            out.append(m.group())
            styled = True
            i = m.end()
            continue
        step = char_width(text[i])
        if seen + step > budget:
            break
        out.append(text[i])
        seen += step
        i += 1
    out.append(tail)
    # Only re-emit a reset if we actually cut through styled text.
    if styled:
        out.append(RESET)
    return "".join(out)


def pad(text: str, width: int, align: str = "<") -> str:
    """Pad to `width` visible columns (ANSI-aware)."""
    gap = max(0, width - vislen(text))
    if align == ">":
        return " " * gap + text
    if align == "^":
        left = gap // 2
        return " " * left + text + " " * (gap - left)
    return text + " " * gap


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def human_time(secs: float) -> str:
    if secs < 10:
        return f"{secs:.1f}s"
    secs = int(secs)
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60:02d}s"
    return f"{secs // 3600}h {(secs % 3600) // 60:02d}m"


def silence_stream(stream) -> None:
    """Point a stream whose reader has gone at /dev/null."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, stream.fileno())
        os.close(devnull)
    except (OSError, ValueError):
        pass


def _want_color(mode: str, stream) -> bool:
    if mode == "never":
        return False
    if mode == "always":
        return True
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("TERM", "") in ("", "dumb"):
        return False
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


def _want_unicode(force_ascii: bool, stream) -> bool:
    if force_ascii:
        return False
    enc = (getattr(stream, "encoding", "") or "").lower()
    return "utf" in enc


class UI:
    """Terminal presentation: colors, boxes, tables, and a live bottom line.

    Everything degrades on its own: no TTY, NO_COLOR, TERM=dumb or a
    non-UTF-8 stream all fall back to plain ASCII without losing content.
    """

    def __init__(self, stream=None, color: str = "auto", force_ascii: bool = False,
                 quiet: bool = False):
        self.stream = stream or sys.stdout
        self.quiet = quiet
        try:
            self.tty = self.stream.isatty()
        except (AttributeError, ValueError):
            self.tty = False
        self.color = _want_color(color, self.stream)
        self.uni = _want_unicode(force_ascii, self.stream)
        global _ELLIPSIS
        _ELLIPSIS = "…" if self.uni else "..."
        self.g = GLYPHS_UNICODE if self.uni else GLYPHS_ASCII
        self.spinner = SPINNER_UNICODE if self.uni else SPINNER_ASCII
        self.lock = threading.RLock()
        self.live: LiveLine | None = None

    # -- primitives --------------------------------------------------------

    @property
    def width(self) -> int:
        if not self.tty:
            return NON_TTY_WIDTH
        return max(46, min(120, shutil.get_terminal_size((100, 24)).columns))

    def c(self, text: str, *codes: str) -> str:
        active = [code for code in codes if code]
        if not self.color or not active:
            return text
        return "".join(active) + text + RESET

    def _raw(self, text: str) -> None:
        """Write through, stepping around the live line if one is active."""
        with self.lock:
            live = self.live
            try:
                if live is not None:
                    live.clear()
                self.stream.write(text)
                if live is not None:
                    live.draw()
                self.stream.flush()
            except BrokenPipeError:
                # The reader went away (`| head`). That must not abort a run
                # part-way through or change its exit code.
                silence_stream(self.stream)

    def out(self, text: str = "") -> None:
        if self.quiet:
            return
        self._raw(clip(text, self.width) + "\n")

    def always(self, text: str) -> None:
        """Warnings and errors are worth seeing even under --quiet."""
        self._raw(clip(text, self.width) + "\n")

    def passthrough(self, text: str) -> None:
        """Raw subprocess output, streamed under --verbose."""
        if not self.quiet:
            self._raw(text)

    def blank(self) -> None:
        self.out("")

    # -- semantic lines ----------------------------------------------------

    def step(self, glyph: str, text: str, color: str = BLUE) -> None:
        mark = self.g.get(glyph, "")
        prefix = f"{mark} " if mark else ""
        self.out(self.c(f"{prefix}{text}", color, BOLD))

    def note(self, text: str) -> None:
        self.out(f"  {self.c(text, GREY)}")

    def command(self, text: str) -> None:
        """A note carrying a command to copy. Never clipped: half is no use."""
        if not self.quiet:
            self._raw(f"  {self.c(text, GREY)}\n")

    def ok(self, text: str) -> None:
        self.out(f"  {self.c(self.g['ok'], GREEN)} {text}")

    def warn(self, text: str) -> None:
        self.always(f"  {self.c(self.g['warn'], YELLOW)} {self.c(text, YELLOW)}")

    def error(self, text: str) -> None:
        self.always(f"  {self.c(self.g['fail'], RED)} {self.c(text, RED)}")

    # -- boxes -------------------------------------------------------------

    def _box(self, lines: list[str], width: int, color: str = "") -> None:
        g = self.g
        top = self.c(g["tl"] + g["h"] * (width + 2) + g["tr"], color)
        bot = self.c(g["bl"] + g["h"] * (width + 2) + g["br"], color)
        bar = self.c(g["v"], color)
        self.out(top)
        for line in lines:
            self.out(f"{bar} {pad(line, width)} {bar}")
        self.out(bot)

    def banner(self, title: str, subtitle: str = "") -> None:
        if self.quiet:
            return
        logo = self.g["logo"]
        head = f"{logo}  {title}" if logo else title
        lines = [self.c(head, CYAN, BOLD)]
        if subtitle:
            lines.append(self.c(subtitle, GREY))
        width = min(self.width - 4, max(vislen(x) for x in lines))
        width = max(width, 34)
        self._box([clip(x, width) for x in lines], width, CYAN)

    def panel(self, title: str, lines: list[str], color: str = BLUE) -> None:
        if self.quiet:
            return
        body = [self.c(title, color, BOLD)] + lines
        width = min(self.width - 4, max(vislen(x) for x in body))
        width = max(width, 34)
        self._box([clip(x, width) for x in body], width, color)

    # -- tables ------------------------------------------------------------

    def table(self, headers: list[str], rows: list[list[str]],
              aligns: str | None = None) -> None:
        """Render an ANSI-aware, width-aware box table."""
        if self.quiet or not rows:
            return
        ncols = len(headers)
        aligns = aligns or "<" * ncols
        widths = [vislen(h) for h in headers]
        for row in rows:
            for i, cell in enumerate(row[:ncols]):
                widths[i] = max(widths[i], vislen(cell))

        # Shrink the widest column until the table fits the terminal.
        overhead = 3 * ncols + 1
        budget = self.width - overhead
        while sum(widths) > budget:
            widest = max(range(ncols), key=lambda i: widths[i])
            if widths[widest] <= 6:
                break
            widths[widest] -= 1

        g = self.g
        def line(left, mid, right):
            return self.c(left + mid.join(g["h"] * (w + 2) for w in widths) + right, GREY)

        bar = self.c(g["v"], GREY)
        self.out(line(g["tl"], g["tt"], g["tr"]))
        head = bar + bar.join(
            f" {pad(self.c(h, BOLD), w, a)} " for h, w, a in zip(headers, widths, aligns)
        ) + bar
        self.out(head)
        self.out(line(g["lt"], g["x"], g["rt"]))
        for row in rows:
            cells = list(row[:ncols]) + [""] * (ncols - len(row))
            self.out(bar + bar.join(
                f" {pad(clip(cell, w), w, a)} " for cell, w, a in zip(cells, widths, aligns)
            ) + bar)
        self.out(line(g["bl"], g["bt"], g["br"]))

    # -- live line factories ----------------------------------------------

    def status(self, text: str, live: bool = True) -> "Status":
        return Status(self, text, live=live)

    def progress(self, total: int, title: str, live: bool = True) -> "Bar":
        return Bar(self, total, title, live=live)


class LiveLine:
    """A single self-refreshing terminal line anchored to the bottom."""

    interval = 0.12

    def __init__(self, ui: UI, live: bool = True):
        self.ui = ui
        # `live` is cleared when raw subprocess output is being streamed —
        # a repainting bottom line and streamed output would fight over stdout.
        self.enabled = live and ui.tty and not ui.quiet
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._frame = 0
        self.started = time.monotonic()

    def render(self) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

    def spin(self) -> str:
        frames = self.ui.spinner
        return frames[self._frame % len(frames)]

    def clear(self) -> None:
        self.ui.stream.write("\r\033[2K")

    def draw(self) -> None:
        self.ui.stream.write("\r\033[2K" + clip(self.render(), self.ui.width - 1))

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            with self.ui.lock:
                if self.ui.live is self:
                    self._frame += 1
                    self.draw()
                    self.ui.stream.flush()

    def __enter__(self):
        if self.enabled:
            with self.ui.lock:
                self.ui.live = self
                self.draw()
                self.ui.stream.flush()
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc) -> bool:
        if self.enabled:
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout=1.0)
            with self.ui.lock:
                self.ui.live = None
                self.clear()
                self.ui.stream.flush()
        return False


class Status(LiveLine):
    """Indeterminate spinner for a single long-running step."""

    def __init__(self, ui: UI, text: str, live: bool = True):
        super().__init__(ui, live=live)
        self.text = text

    def update(self, text: str) -> None:
        self.text = text
        if self.enabled:
            with self.ui.lock:
                self.draw()
                self.ui.stream.flush()

    def render(self) -> str:
        elapsed = time.monotonic() - self.started
        tail = self.ui.c(f" {elapsed:4.1f}s", GREY) if elapsed >= 1 else ""
        return f"  {self.ui.c(self.spin(), CYAN)} {self.text}{tail}"

    def done(self, text: str, glyph: str = "ok", color: str = GREEN) -> None:
        """Retire the spinner and leave a permanent result line in its place."""
        with self.ui.lock:
            if self.ui.live is self:
                self.clear()
                self.ui.live = None
                self.ui.stream.flush()
        mark = self.ui.c(self.ui.g[glyph], color)
        elapsed = time.monotonic() - self.started
        line = f"  {mark} {text} {self.ui.c(f'({elapsed:.1f}s)', GREY)}"
        if glyph == "ok":
            self.ui.out(line)
        else:
            self.ui.always(line)


class Bar(LiveLine):
    """Determinate progress bar with a spinner, counts, and elapsed time."""

    def __init__(self, ui: UI, total: int, title: str, live: bool = True):
        super().__init__(ui, live=live)
        self.total = max(1, total)
        self.title = title
        self.done_count = 0
        self.current = ""

    def set_current(self, name: str) -> None:
        self.current = name
        if self.enabled:
            with self.ui.lock:
                self.draw()
                self.ui.stream.flush()

    def advance(self, line: str = "") -> None:
        """Record one completed item and print its result line above the bar."""
        self.done_count += 1
        if line:
            self.ui.out(line)
        elif self.enabled:
            with self.ui.lock:
                self.draw()
                self.ui.stream.flush()

    def render(self) -> str:
        frac = min(1.0, self.done_count / self.total)
        counts = f"{self.done_count}/{self.total}"
        elapsed = human_time(time.monotonic() - self.started)
        head = f"  {self.ui.c(self.spin(), CYAN)} "
        tail = f" {self.ui.c(counts, BOLD)} {self.ui.c(elapsed, GREY)}"
        room = self.ui.width - 1 - vislen(head) - vislen(tail) - vislen(self.current) - 4
        barw = max(8, min(28, room))
        filled = int(barw * frac)
        bar = (self.ui.c(self.ui.g["full"] * filled, GREEN)
               + self.ui.c(self.ui.g["empty"] * (barw - filled), GREY))
        name = self.ui.c(self.current, CYAN) if self.current else ""
        return f"{head}{bar}{tail}  {name}"



# --------------------------------------------------------------------------
# Subprocess layer
# --------------------------------------------------------------------------

class Res:
    """Result of one subprocess call. Never raises; callers inspect `.ok`."""

    __slots__ = ("rc", "out", "err", "secs")

    def __init__(self, rc: int, out: str = "", err: str = "", secs: float = 0.0):
        self.rc = rc
        self.out = out
        self.err = err
        self.secs = secs

    @property
    def ok(self) -> bool:
        return self.rc == 0

    @property
    def message(self) -> str:
        return (self.err or self.out or "").strip() or f"exit {self.rc}"


def pip_env() -> dict[str, str]:
    """Environment for every pip/uv call made during a run."""
    env = dict(os.environ)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    # pip must never stop to ask a question: there is nothing on stdin to
    # answer with, and a prompt would hang until the timeout fired.
    env["PIP_NO_INPUT"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    return env


class Ctx:
    """Everything the worker functions need: UI, parsed args, interpreter, env."""

    def __init__(self, ui: UI, args: argparse.Namespace, env: dict[str, str],
                 uv: str | None):
        self.ui = ui
        self.args = args
        self.env = env
        self.uv = uv
        self.aim(running_python(), chosen=False)

    def aim(self, target: Interp, chosen: bool = True) -> None:
        """Point every later command at `target`."""
        self.target = target
        self.chosen = chosen        # picked by --python or at the prompt
        self.python = target.path
        # A uv-created venv has no pip at all, so uv has to do everything there.
        self.has_pip = target.has_pip
        self.trust_uv = True        # until uv_sees_everything() says otherwise

    # uv is used for the outdated check whenever it can be; it drives the
    # installs only when --uv asks for it, or when there is no pip.
    @property
    def use_uv_query(self) -> bool:
        # `uv pip list` has no way to ask for pre-releases, so --pre needs pip.
        return bool(self.uv and (not self.has_pip
                                 or self.trust_uv and not self.args.pre))

    @property
    def use_uv_install(self) -> bool:
        return bool(self.uv and (not self.has_pip
                                 or self.trust_uv and getattr(self.args, "uv", False)))

    def pip_cmd(self, *parts: str) -> list[str]:
        return [self.python, "-m", "pip", *parts]

    def uv_cmd(self, *parts: str) -> list[str]:
        assert self.uv is not None
        return [self.uv, "pip", *parts, "--python", self.python]

    def query_cmd(self, *parts: str) -> list[str]:
        """A subcommand pip and uv share: pip where it exists, otherwise uv."""
        return self.pip_cmd(*parts) if self.has_pip else self.uv_cmd(*parts)

    def undo_hint(self, rollback: Path) -> str:
        # `pip` on PATH need not belong to the interpreter that was upgraded.
        tool = [self.python, "-m", "pip", "install"] if self.has_pip else [
            "uv", "pip", "install", "--python", self.python]
        return f"undo with: {shlex.join([*tool, '-r', str(rollback)])}"


# Every running child, so a signal can stop them all. Each one leads its own
# process group: a timed-out or interrupted upgrade must not leave a curl or
# ruby behind, still holding a package manager's locks.
_children: set[subprocess.Popen] = set()
_children_lock = threading.RLock()  # re-entrant: the signal handler takes it too
_stopping = False
KILL_GRACE = 5.0            # seconds between SIGTERM and SIGKILL
READER_GRACE = 5.0          # seconds to drain output once a child has exited


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except OSError:
        pass


def stop_group(proc: subprocess.Popen) -> None:
    """Terminate a child's whole process group, escalating to SIGKILL."""
    _signal_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=KILL_GRACE)
    except subprocess.TimeoutExpired:
        pass
    finally:
        _signal_group(proc, signal.SIGKILL)


def _kill_children() -> None:
    with _children_lock:
        procs = list(_children)
    for proc in procs:
        _signal_group(proc, signal.SIGKILL)


def stop_children() -> None:
    """Stop every running child and refuse to start more."""
    global _stopping
    with _children_lock:
        _stopping = True
        procs = list(_children)
    for proc in procs:
        _signal_group(proc, signal.SIGTERM)
    if procs:
        # Worker threads are blocked on these; the interpreter cannot exit
        # until they return, so a child ignoring SIGTERM must not be allowed
        # to hold the whole run open.
        timer = threading.Timer(KILL_GRACE, _kill_children)
        timer.daemon = True
        timer.start()


def _pump(pipe, sink: list[str], echo) -> None:
    """Drain one child pipe. Tools can print anything, so bad UTF-8 is replaced."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    try:
        for chunk in iter(lambda: pipe.read(65536), b""):
            text = decoder.decode(chunk)
            sink.append(text)
            if echo is not None and text:
                echo(text)
    except (OSError, ValueError):
        pass


def _join_readers(readers: list[threading.Thread]) -> None:
    """Wait for output to drain. A daemon the child left running can hold a pipe
    open indefinitely, and that must not stall the run."""
    deadline = time.monotonic() + READER_GRACE
    for reader in readers:
        reader.join(timeout=max(0.0, deadline - time.monotonic()))


def run(ctx: Ctx, cmd: list[str], *, timeout: float | None = None,
        stream: bool = False, dry: bool = False) -> Res:
    """Run a command, audit it, and return its result. Never exits the process.

    stdin is /dev/null and there is no controlling terminal: a build backend or
    index that decides to ask a question fails fast instead of hanging until
    the timeout.
    """
    cmd_str = shlex.join(cmd)

    if dry and ctx.args.dry_run:
        ctx.ui.note(f"[dry-run] {cmd_str}")
        log(f"AUDIT: {cmd_str} -> exit 0 (dry-run, not executed)")
        return Res(0)

    started = time.monotonic()
    try:
        with _children_lock:
            if _stopping:
                audit(cmd, EXIT_INTERRUPT, "(not started: interrupted)")
                return Res(EXIT_INTERRUPT, "", "interrupted")
            # Its own session, so the whole process tree can be signalled.
            proc = subprocess.Popen(cmd, env=ctx.env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    bufsize=0, start_new_session=True)
            _children.add(proc)
    except FileNotFoundError:
        audit(cmd, RC_NOT_FOUND, "(executable not found)")
        return Res(RC_NOT_FOUND, "", f"executable not found: {cmd[0]}")
    except PermissionError as exc:
        audit(cmd, RC_NOT_FOUND, "(permission denied)")
        return Res(RC_NOT_FOUND, "", f"permission denied: {exc}")
    except OSError as exc:
        audit(cmd, RC_NOT_FOUND, f"(could not start: {exc})")
        return Res(RC_NOT_FOUND, "", f"could not start {cmd[0]}: {exc}")

    # Captured even when streaming, so a failure under --verbose still has a reason.
    echo = ctx.ui.passthrough if stream else None
    out: list[str] = []
    err: list[str] = []
    readers = [threading.Thread(target=_pump, args=(pipe, sink, echo), daemon=True)
               for pipe, sink in ((proc.stdout, out), (proc.stderr, err))]
    for reader in readers:
        reader.start()

    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        stop_group(proc)
        secs = time.monotonic() - started
        audit(cmd, RC_TIMEOUT, f"(timed out after {timeout}s)")
        _join_readers(readers)
        return Res(RC_TIMEOUT, "".join(out), f"timed out after {timeout}s", secs)
    except BaseException:
        try:
            stop_group(proc)
        finally:
            audit(cmd, EXIT_INTERRUPT, "(interrupted)")
        raise
    finally:
        with _children_lock:
            _children.discard(proc)

    _join_readers(readers)
    secs = time.monotonic() - started
    audit(cmd, rc, f"({secs:.1f}s)")
    return Res(rc, "".join(out), "".join(err), secs)


# --------------------------------------------------------------------------
# Interpreters
# --------------------------------------------------------------------------

class Interp:
    """One Python interpreter and what there is to know before touching it."""

    __slots__ = ("path", "version", "venv", "managed", "has_pip", "has_pip_audit",
                 "packages", "ref")

    def __init__(self, path: str, version: str, *, venv: bool, managed: str,
                 has_pip: bool, has_pip_audit: bool, packages: int):
        self.path = path
        self.version = version              # "3.14.2"
        self.venv = venv
        self.managed = managed              # PEP 668 marker path, or ""
        self.has_pip = has_pip
        self.has_pip_audit = has_pip_audit
        self.packages = packages
        self.ref = path                     # what --python needs to select it

    @property
    def label(self) -> str:
        return f"Python {'.'.join(self.version.split('.')[:2])}"

    @property
    def size(self) -> str:
        return f"{self.packages} package{'' if self.packages == 1 else 's'}"


def running_python() -> Interp:
    """The interpreter PakMan itself is running on."""
    venv = in_virtualenv()
    return Interp(
        sys.executable, "%d.%d.%d" % sys.version_info[:3], venv=venv,
        managed="" if venv else str(externally_managed() or ""),
        has_pip=importlib.util.find_spec("pip") is not None,
        has_pip_audit=importlib.util.find_spec("pip_audit") is not None,
        packages=count_distributions(venv),
    )


def count_distributions(venv: bool) -> int:
    """Distinct distributions the running interpreter can import.

    Counted by metadata directory, as PROBE_SCRIPT does, so that the two can be
    compared: one damaged install must not make an interpreter unreadable.
    """
    dirs = [d for d in sys.path if d]
    user = site.getusersitepackages() or ""
    if not venv and os.path.isdir(user):
        dirs.append(user)
    return len({
        normalize_name(os.path.splitext(os.path.basename(info))[0].split("-")[0])
        for d in dirs for kind in ("dist", "egg")
        for info in glob.glob(os.path.join(glob.escape(d), f"[A-Za-z0-9]*.{kind}-info"))
    })


# Run as `python -I -c`, so it has to work on 3.9, and stay on one line to fit
# in one AUDIT line. -I hides the user site, so that is added back by hand.
PROBE_SCRIPT = "; ".join((
    "import glob, importlib.util, json, os, re, site, sys, sysconfig",
    "venv = sys.prefix != sys.base_prefix",
    "user = site.getusersitepackages() or ''",
    "sys.path += [user] if os.path.isdir(user) and not venv else []",
    "marker = os.path.join(sysconfig.get_path('stdlib') or '', 'EXTERNALLY-MANAGED')",
    "names = {re.sub('[-_.]+', '-', os.path.splitext(os.path.basename(i))[0].split('-')[0]).lower()"
    " for d in sys.path if d for k in ('dist', 'egg')"
    " for i in glob.glob(os.path.join(glob.escape(d), '[A-Za-z0-9]*.' + k + '-info'))}",
    "print(json.dumps({'version': '%d.%d.%d' % sys.version_info[:3], 'venv': venv,"
    " 'managed': marker if not venv and os.path.exists(marker) else '',"
    " 'pip': importlib.util.find_spec('pip') is not None,"
    " 'pip_audit': importlib.util.find_spec('pip_audit') is not None,"
    " 'packages': len(names)}))",
))


def probe_python(ctx: Ctx, path: str) -> Interp | None:
    """Ask the interpreter at `path` about itself. None if it is not a working
    Python. -I: without it, a json.py in the current directory would be run."""
    res = run(ctx, [path, "-I", "-c", PROBE_SCRIPT], timeout=PROBE_TIMEOUT)
    lines = res.out.split("\n") if res.ok else []
    try:
        # A sitecustomize can print things of its own first.
        data = json.loads(next(line for line in reversed(lines) if line.strip()))
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", data["version"]):
            return None
        return Interp(path, data["version"], venv=bool(data["venv"]),
                      managed=str(data["managed"]), has_pip=bool(data["pip"]),
                      has_pip_audit=bool(data["pip_audit"]), packages=int(data["packages"]))
    except (StopIteration, ValueError, KeyError, TypeError):
        return None


def interpreter_paths() -> list[str]:
    """Every interpreter matching INTERPRETER_GLOBS, each real file once."""
    paths: dict[str, str] = {}
    for pattern in INTERPRETER_GLOBS:
        for path in sorted(glob.glob(os.path.expanduser(pattern))):
            name = os.path.basename(path)
            if "config" in name or name.endswith("-intel64"):
                continue
            if os.path.isfile(path) and os.access(path, os.X_OK):
                paths.setdefault(os.path.realpath(path), path)
    return list(paths.values())


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def discover_pythons(ctx: Ctx) -> list[Interp]:
    """The working interpreters on this machine, newest version first."""
    paths = interpreter_paths()
    if not paths:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(paths)),
                            thread_name_prefix="pm-probe") as pool:
        found = [i for i in pool.map(lambda path: probe_python(ctx, path), paths) if i]
    found.sort(key=lambda i: version_key(i.version), reverse=True)
    for interp in found:
        short = interp.label.split()[-1]
        if pick_python(found, short) is interp:
            interp.ref = short
    return found


def pick_python(found: list[Interp], version: str) -> Interp | None:
    """The interpreter `--python VERSION` means: one pip may install into, if any."""
    want = version_key(version)
    matches = [i for i in found if version_key(i.version)[:len(want)] == want]
    return next((i for i in matches if not i.managed), matches[0] if matches else None)


def resolve_python(ctx: Ctx, target: str) -> Interp | None:
    """Turn --python's value into an interpreter, or say why it cannot be one."""
    if re.fullmatch(r"[0-9]+\.[0-9]+(\.[0-9]+)?", target):
        found = discover_pythons(ctx)
        interp = pick_python(found, target)
        if interp is None:
            have = ", ".join(i.version for i in found) or "none"
            problem = f"no Python {target} found (available: {have})"
    else:
        # Never resolved through symlinks: a venv's python is one, and following
        # it would silently target the interpreter the venv was made from.
        path = os.path.abspath(os.path.expanduser(target))
        if os.path.isdir(path):
            path = os.path.join(path, "bin", "python")
        interp = None
        if not target or not os.path.isfile(path):
            problem = f"no interpreter at {path if target else repr(target)}"
        elif not os.access(path, os.X_OK):
            problem = f"not executable: {path}"
        else:
            interp = probe_python(ctx, path)
            problem = f"not a working Python: {path}"
    if interp is None:
        ctx.ui.error(f"--python: {problem}")
        log(f"FATAL: --python {target}: {problem}")
    return interp


def same_python(ctx: Ctx, interp: Interp) -> bool:
    """Whether `interp` is the current target. A venv's python is a symlink to
    its base, so for a venv only the path itself counts."""
    if interp.path == ctx.python:
        return True
    if ctx.target.venv or interp.venv:
        return False
    return os.path.realpath(interp.path) == os.path.realpath(ctx.python)


def better_pythons(ctx: Ctx) -> list[Interp]:
    """Interpreters PakMan could upgrade that hold more than the current target."""
    return [i for i in discover_pythons(ctx)
            if i.packages > ctx.target.packages and not i.managed
            and (i.has_pip or ctx.uv) and not same_python(ctx, i)]


def show_pythons(ctx: Ctx) -> int:
    ui, found = ctx.ui, discover_pythons(ctx)
    current = next((i for i in found if i.path == ctx.python),
                   next((i for i in found if same_python(ctx, i)), None))
    if current is None:
        current = ctx.target
        found.insert(0, current)
    rows = []
    for interp in found:
        if interp is current:
            status = ui.c("current", GREEN)
        elif interp.managed:
            status = ui.c("externally managed", YELLOW)
        else:
            status = "" if interp.has_pip else ui.c("no pip", YELLOW)
        rows.append([ui.c(interp.version, BOLD), str(interp.packages), status,
                     ui.c(interp.path, GREY)])
    ui.blank()
    ui.step("search", f"{len(rows)} Python interpreter(s)", BLUE)
    ui.table(["Version", "Packages", "Status", "Path"], rows, aligns="<><<")
    ui.note("check one with: --python VERSION (or --python PATH)")
    return EXIT_OK


def in_virtualenv() -> bool:
    return sys.prefix != sys.base_prefix


def externally_managed() -> Path | None:
    """Return the PEP 668 EXTERNALLY-MANAGED marker path, if this interpreter
    has one. Homebrew and system Pythons ship it, and pip refuses to install
    into them without --break-system-packages."""
    try:
        stdlib = sysconfig.get_path("stdlib")
    except (KeyError, OSError):
        return None
    if not stdlib:
        return None
    marker = Path(stdlib) / "EXTERNALLY-MANAGED"
    return marker if marker.exists() else None


def check_environment(ctx: Ctx) -> bool:
    """Report on the interpreter being modified. Returns False to refuse the run."""
    ui = ctx.ui
    if not ctx.has_pip and not ctx.uv:
        ui.error(f"Neither pip nor uv is available for {ctx.python}. "
                 f"Install pip with: {ctx.python} -m ensurepip")
        log("FATAL: neither pip nor uv available.")
        return False
    if not ctx.has_pip:
        ui.note("this environment has no pip; using uv for everything")
    if ctx.target.venv:
        return True
    if ctx.args.require_venv:
        ui.error("Not in a virtual environment and --require-venv is set. "
                 "Refusing to touch global packages.")
        log("Refused: --require-venv outside a virtualenv.")
        return False
    ui.warn("Not running in a virtual environment.")
    ui.note("upgrading global packages can break system tools")
    ui.note(f"interpreter: {ctx.python}")
    marker = ctx.target.managed
    if marker:
        ui.warn("This interpreter is marked externally managed (PEP 668).")
        ui.note(f"marker: {marker}")
        ui.note("pip will refuse to install here without --break-system-packages;"
                " a virtualenv is the right fix")
        log(f"WARNING: externally managed interpreter, marker at {marker}")
    return True


def find_uv(disabled: bool) -> str | None:
    if disabled:
        return None
    found = shutil.which("uv")
    return str(Path(found).resolve()) if found else None


# --------------------------------------------------------------------------
# Single-instance lock
# --------------------------------------------------------------------------

@contextmanager
def single_instance(ui: UI, enabled: bool):
    """Refuse to run two upgrades at once. Two pip processes writing the same
    site-packages is the classic way to end up with a half-installed
    distribution and no way to tell which run did it."""
    if not enabled:
        yield True
        return
    try:
        # Not "w": a run that gets refused must not erase the holder's pid.
        fd = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "r+")
    except OSError as exc:
        # Not being able to create the lock file at all is a different problem
        # from another run holding it — do not refuse the run over it.
        ui.warn(f"Could not open {LOCK_PATH} ({exc}); continuing without the instance lock.")
        log(f"Instance lock unavailable: {exc}")
        yield True
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = handle.read().strip()
        handle.close()
        who = f" (pid {holder})" if holder else ""
        ui.error(f"Another PakMan run{who} holds {LOCK_PATH}. Use --no-lock to override.")
        log("Refused to start: lock already held.")
        yield False
        return
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        yield True
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


# --------------------------------------------------------------------------
# Config file
# --------------------------------------------------------------------------

CONFIG_SCHEMA: dict[str, type] = {
    "exclude": list, "only": list, "pre": bool, "only_binary": bool,
    "require_venv": bool, "audit": bool, "no_uv": bool, "uv": bool,
    "no_rollback": bool, "no_batch": bool, "no_prefetch": bool, "notify": bool, "jobs": int,
    "retries": int, "timeout": int, "log_json": bool, "color": str,
    "ascii": bool, "export": str, "python": str,
}


COLOR_MODES = ("auto", "always", "never")


def load_config(ui: UI) -> dict:
    """Read ~/.pakmanrc.json. Unknown or mistyped keys warn and are ignored."""
    if not CONFIG_PATH.exists():
        return {}
    try:
        raw = json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError) as exc:  # ValueError: bad JSON or bad UTF-8
        ui.warn(f"Ignoring unreadable config {CONFIG_PATH}: {exc}")
        return {}
    if not isinstance(raw, dict):
        ui.warn(f"Ignoring config {CONFIG_PATH}: expected a JSON object.")
        return {}
    clean: dict = {}
    for key, value in raw.items():
        want = CONFIG_SCHEMA.get(key)
        if want is None:
            ui.warn(f"Ignoring unknown config key: {key!r}")
        elif not isinstance(value, want) or isinstance(value, bool) != (want is bool):
            ui.warn(f"Ignoring config key {key!r}: expected {want.__name__}")
        elif want is list and not all(isinstance(v, str) for v in value):
            ui.warn(f"Ignoring config key {key!r}: expected a list of strings")
        elif key == "color" and value not in COLOR_MODES:
            ui.warn(f"Ignoring config key 'color': expected one of {', '.join(COLOR_MODES)}")
        else:
            clean[key] = value
    if clean:
        log(f"Loaded config from {CONFIG_PATH}: {sorted(clean)}")
    return clean


# --------------------------------------------------------------------------
# Package model and queries
# --------------------------------------------------------------------------

class Pkg:
    """One outdated distribution, tolerant of whatever shape pip or uv returns."""

    __slots__ = ("name", "version", "latest", "filetype")

    def __init__(self, raw: dict):
        self.name = str(raw.get("name", "")).strip()
        self.version = str(raw.get("version", "") or "?").strip()
        self.latest = str(raw.get("latest_version", "") or "?").strip()
        self.filetype = str(raw.get("latest_filetype", "") or "").strip()

    @property
    def is_sdist(self) -> bool:
        return self.filetype == "sdist"

    @property
    def spec(self) -> str:
        return f"{self.name}=={self.latest}" if self.latest != "?" else self.name


def parse_outdated(payload: str) -> tuple[list[Pkg], str]:
    """Parse a pip/uv `list --outdated --format=json` payload."""
    if not payload.strip():
        return [], ""
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        return [], f"could not parse outdated JSON: {exc}"
    if not isinstance(data, list):
        return [], "unexpected outdated payload (expected a JSON list)"
    pkgs = [Pkg(item) for item in data if isinstance(item, dict)]
    return [p for p in pkgs if p.name], ""


def parse_listing(res: Res) -> dict[str, str] | None:
    """Normalized name -> version from a `list --format=json`, or None if unreadable."""
    if not res.ok:
        return None
    try:
        data = json.loads(res.out)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, list):
        return None
    return {normalize_name(str(item.get("name", ""))): str(item.get("version", ""))
            for item in data if isinstance(item, dict)}


def uv_sees_everything(ctx: Ctx) -> bool:
    """Whether uv lists every package pip does. Says so when it does not.

    uv reads only an interpreter's own site-packages. Packages in the user site,
    or in the extra directories Apple's Python has, are invisible to it, and an
    outdated list without them reads as "up to date".
    """
    query = ("list", "--format=json", "--exclude-editable")
    by_pip = parse_listing(run(ctx, ctx.pip_cmd(*query), timeout=300))
    by_uv = parse_listing(run(ctx, ctx.uv_cmd(*query), timeout=300))
    if by_pip is None or by_uv is None:
        why = "could not compare what uv and pip list here, so pip is being used"
    else:
        unseen = sorted(by_pip.keys() - by_uv.keys())
        if not unseen:
            return True
        why = (f"uv cannot see {len(unseen)} package(s) here (user site or system), "
               f"so pip is being used")
        log(f"Not visible to uv: {', '.join(unseen)}")
    log(f"Using pip instead of uv: {why}")
    (ctx.ui.warn if ctx.args.uv else ctx.ui.note)(why)
    return False


def get_outdated(ctx: Ctx) -> tuple[list[Pkg], str, str]:
    """Outdated packages. Returns (packages, source, error)."""
    if (ctx.has_pip and not ctx.target.venv
            and (ctx.use_uv_query or ctx.use_uv_install)):
        ctx.trust_uv = uv_sees_everything(ctx)
    # An editable install is someone's working copy. `install --upgrade` would
    # replace it with whatever PyPI has under that name, so it never gets listed.
    query = ("list", "--outdated", "--format=json", "--exclude-editable")
    if ctx.use_uv_query:
        res = run(ctx, ctx.uv_cmd(*query), timeout=300)
        if res.ok:
            pkgs, err = parse_outdated(res.out)
            if not err:
                return pkgs, "uv", ""
        if not ctx.has_pip:
            return [], "uv", res.message
        log(f"uv outdated check failed ({res.message}); falling back to pip")

    if ctx.args.pre:
        query += ("--pre",)
    res = run(ctx, ctx.pip_cmd(*query), timeout=600)
    if not res.ok:
        return [], "pip", res.message
    pkgs, err = parse_outdated(res.out)
    return pkgs, "pip", err


def pip_check(ctx: Ctx) -> list[str] | None:
    """Dependency conflicts, one per line. None means the check itself failed,
    which must never be mistaken for a healthy environment."""
    res = run(ctx, ctx.query_cmd("check"), timeout=300)
    if res.ok:
        return []
    if ctx.has_pip:
        lines = res.out.splitlines()
    else:
        # uv reports on stderr, mixed in with its progress lines.
        lines = [line for line in res.err.splitlines() if line.startswith("The package ")]
    return sorted(line.strip() for line in lines if line.strip()) or None


def normalize_name(name: str) -> str:
    """PEP 503: Bar_Baz, bar.baz and bar-baz are one project."""
    return re.sub(r"[-_.]+", "-", name).lower()


def installed_versions(ctx: Ctx) -> dict[str, str] | None:
    """Normalized name -> installed version, or None if that cannot be read."""
    return parse_listing(run(ctx, ctx.query_cmd("list", "--format=json"), timeout=300))


# --------------------------------------------------------------------------
# Rollback snapshots
# --------------------------------------------------------------------------

def prune_rollbacks(ctx: Ctx, keep: int = MAX_ROLLBACKS) -> None:
    """Delete all but the newest `keep` rollback files created by this tool."""
    for old in sorted(HOME.glob(ROLLBACK_GLOB))[:-keep]:
        try:
            old.unlink()
        except OSError as exc:
            ctx.ui.warn(f"Could not prune {old.name}: {exc}")
            continue
        ctx.ui.note(f"pruned old rollback: {old.name}")
        log(f"Pruned old rollback: {old}")


def write_rollback(ctx: Ctx, pkgs: list[Pkg]) -> Path | None:
    """Snapshot current versions so the run can be undone with pip install -r."""
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = HOME / f".pakman_rollback_{stamp}.txt"
    if ctx.args.dry_run:
        ctx.ui.note(f"[dry-run] would write rollback file {path}")
        return None
    pinned = [f"{p.name}=={p.version}" for p in pkgs if p.version != "?"]
    if not pinned:
        ctx.ui.warn("No pinnable versions to record; skipping rollback file.")
        return None
    try:
        write_private(path, "\n".join(pinned) + "\n")
    except OSError as exc:
        ctx.ui.warn(f"Could not write rollback file: {exc}")
        log(f"Rollback write failed: {exc}")
        return None
    ctx.ui.ok(f"Rollback snapshot: {path.name} ({len(pinned)} pins)")
    ctx.ui.command(ctx.undo_hint(path))
    log(f"Rollback file written: {path}")
    prune_rollbacks(ctx)
    return path


def show_rollbacks(ui: UI) -> int:
    files = sorted(HOME.glob(ROLLBACK_GLOB), reverse=True)
    if not files:
        ui.step("note", "No rollback snapshots on disk.", YELLOW)
        return EXIT_OK
    rows = []
    for path in files:
        try:
            stat = path.stat()
            pins = sum(1 for line in path.read_text().splitlines() if line.strip())
        except OSError:
            continue
        when = datetime.datetime.fromtimestamp(stat.st_mtime)
        rows.append([
            when.strftime("%Y-%m-%d %H:%M:%S"),
            ui.c(str(pins), BOLD),
            ui.c(str(path), GREY),
        ])
    ui.blank()
    ui.step("note", f"{len(rows)} rollback snapshot(s)", BLUE)
    ui.table(["When", "Pins", "File"], rows, aligns="<><")
    ui.note("restore one with: <python> -m pip install -r <file>")
    return EXIT_OK


# --------------------------------------------------------------------------
# Post-upgrade checks
# --------------------------------------------------------------------------

def run_audit(ctx: Ctx) -> tuple[bool, list[str]]:
    """Scan the environment for known vulnerabilities via pip-audit, if present.

    Returns (ran, findings)."""
    if ctx.args.dry_run:
        ctx.ui.note("[dry-run] would run pip-audit")
        return False, []
    if not ctx.target.has_pip_audit:
        install = ctx.query_cmd("install", "pip-audit")
        ctx.ui.warn(f"pip-audit not installed — skipping. Install with: {shlex.join(install)}")
        return False, []
    with ctx.ui.status("Auditing for known vulnerabilities (pip-audit)",
                       live=not ctx.args.verbose) as st:
        res = run(ctx, [ctx.python, "-m", "pip_audit"], timeout=900)
        if res.ok:
            st.done("No known vulnerabilities found")
            return True, []
        findings = [line for line in (res.out or res.err).splitlines() if line.strip()]
        st.done(f"pip-audit reported {len(findings)} line(s) of findings",
                glyph="warn", color=YELLOW)
    for line in findings:
        ctx.ui.out(f"    {ctx.ui.c(line, YELLOW)}")
    log("pip-audit findings:\n" + "\n".join(findings))
    return True, findings


def export_freeze(ctx: Ctx, path: str) -> None:
    """Run pip freeze and write the result to a file."""
    if ctx.args.dry_run:
        ctx.ui.note(f"[dry-run] would export pip freeze to {path}")
        return
    with ctx.ui.status(f"Exporting pip freeze to {path}",
                       live=not ctx.args.verbose) as st:
        res = run(ctx, ctx.query_cmd("freeze"), timeout=300)
        if not res.ok:
            st.done(f"Export failed: {res.message}", glyph="fail", color=RED)
            return
        try:
            Path(path).write_text(res.out)
        except OSError as exc:
            st.done(f"Export could not be written: {exc}", glyph="fail", color=RED)
            log(f"Freeze export failed: {exc}")
            return
        lines = sum(1 for line in res.out.splitlines() if line.strip())
        st.done(f"Exported {lines} requirement(s) to {path}")
    log(f"Freeze exported to {path}")


def send_notification(title: str, message: str) -> None:
    """Send a macOS notification via osascript, escaping both fields."""
    if sys.platform != "darwin":
        return

    def esc(text: str) -> str:
        return text.replace("\\", "\\\\").replace('"', '\\"')

    script = f'display notification "{esc(message)}" with title "{esc(title)}"'
    cmd = ["osascript", "-e", script]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=15, stdin=subprocess.DEVNULL)
        audit(cmd, p.returncode)
    except (OSError, subprocess.SubprocessError):
        audit(cmd, RC_NOT_FOUND, "(notification failed)")


# --------------------------------------------------------------------------
# Filtering and selection
# --------------------------------------------------------------------------

def matches_any(name: str, patterns: list[str]) -> bool:
    """Case-insensitive fnmatch against a list of glob patterns."""
    lowered = name.lower()
    return any(fnmatch.fnmatch(lowered, pat.lower()) for pat in patterns)


def parse_selection(text: str, count: int) -> list[int] | None:
    """Parse '1,3,5-7' into zero-based indices. Returns None on invalid input."""
    indices: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, _, hi = part.partition("-")
            lo, hi = lo.strip(), hi.strip()
            if not (lo.isdecimal() and hi.isdecimal()):
                return None
            lo_i, hi_i = int(lo), int(hi)
            if lo_i < 1 or hi_i > count or lo_i > hi_i:
                return None
            indices.update(range(lo_i - 1, hi_i))
        elif part.isdecimal():
            i = int(part)
            if i < 1 or i > count:
                return None
            indices.add(i - 1)
        else:
            return None
    return sorted(indices)


def select_packages(ui: UI, pkgs: list[Pkg]) -> list[Pkg]:
    """Interactive per-package selection against the numbered table above."""
    prompt = ui.c("Selection (e.g. 1,3,5-7 | all | none): ", CYAN, BOLD)
    while True:
        try:
            raw = input(prompt).strip().lower()
        except EOFError:
            return []
        if raw in ("all", "a", ""):
            return pkgs
        if raw in ("none", "n", "q"):
            return []
        idxs = parse_selection(raw, len(pkgs))
        if idxs is not None:
            return [pkgs[i] for i in idxs]
        ui.warn("Invalid selection, try again.")


def confirm(ui: UI, question: str) -> bool:
    try:
        return input(ui.c(question, CYAN, BOLD)).strip().lower() in ("y", "yes")
    except EOFError:
        return False


# --------------------------------------------------------------------------
# Installing
# --------------------------------------------------------------------------

def install_cmd(ctx: Ctx, names: list[str]) -> list[str]:
    """Build the upgrade command for pip, or for uv when --uv is in effect."""
    if ctx.use_uv_install:
        cmd = [ctx.uv, "pip", "install", "--upgrade"]
        if ctx.args.pre:
            cmd.append("--prerelease=allow")
        if ctx.args.only_binary:
            cmd.append("--only-binary=:all:")
        cmd += ["--python", ctx.python]
        return cmd + names
    cmd = ctx.pip_cmd("install", "--upgrade")
    if ctx.args.pre:
        cmd.append("--pre")
    if ctx.args.only_binary:
        cmd.append("--only-binary=:all:")
    return cmd + names


# Errors that will fail identically on every retry — retrying them only burns
# time and clutters the log.
PERMANENT_ERRORS = (
    "no matching distribution found",
    "could not find a version that satisfies",
    "externally-managed-environment",
    "externally managed",
    "no solution found",
    "requires a different python",
    "is not a supported wheel on this platform",
    "no such option",
    "invalid requirement",
    "permission denied",
    "read-only file system",
    "could not install packages due to an oserror",
)


# Errors about the environment rather than any one package: nothing can install
# here, so per-package attempts would only repeat the same failure N times.
ENVIRONMENT_ERRORS = (
    "externally-managed-environment",
    "externally managed",
    "read-only file system",
)


def is_permanent(error: str) -> bool:
    low = error.lower()
    return any(marker in low for marker in PERMANENT_ERRORS)


def is_environment_error(error: str) -> bool:
    low = error.lower()
    return any(marker in low for marker in ENVIRONMENT_ERRORS)


def first_error_line(text: str) -> str:
    """Pull the most useful single line out of a pip traceback-ish blob."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.lower().startswith("error:"):
            return line
    return lines[-1] if lines else "unknown error"


def batch_upgrade(ctx: Ctx, pkgs: list[Pkg]) -> tuple[bool, str]:
    """Try upgrading everything in one resolver run. Returns (success, error).

    One resolver run is dramatically faster than N of them and is the only
    way the resolver can satisfy packages that constrain each other — but a
    single failure takes the whole batch down, hence the per-package fallback.
    """
    names = [p.name for p in pkgs]
    cmd = install_cmd(ctx, names)
    if ctx.args.dry_run:
        ctx.ui.note(f"[dry-run] {shlex.join(cmd)}")
        log(f"AUDIT: {shlex.join(cmd)} -> exit 0 (dry-run, not executed)")
        return True, ""

    tool = "uv" if ctx.use_uv_install else "pip"
    with ctx.ui.status(f"Batch upgrade of {len(names)} package(s) in one {tool} "
                       f"resolver run", live=not ctx.args.verbose) as st:
        res = run(ctx, cmd, timeout=ctx.args.timeout * max(1, len(names)),
                  stream=ctx.args.verbose)
        if res.ok:
            st.done(f"Batch upgrade succeeded ({len(names)} package(s))")
            return True, ""
        reason = "timed out" if res.rc == RC_TIMEOUT else first_error_line(res.message)
        action = ("not retrying per package" if is_environment_error(res.message)
                  else "isolating per package")
        st.done(f"Batch upgrade failed ({reason}) — {action}", glyph="warn", color=YELLOW)
    log(f"Batch upgrade failed: {res.message}")
    return False, res.message


def upgrade_one(ctx: Ctx, pkg: Pkg) -> tuple[bool, str]:
    """Upgrade a single package with bounded retries and backoff."""
    cmd = install_cmd(ctx, [pkg.name])
    if ctx.args.dry_run:
        ctx.ui.note(f"[dry-run] {shlex.join(cmd)}")
        log(f"AUDIT: {shlex.join(cmd)} -> exit 0 (dry-run, not executed)")
        return True, ""

    retries = ctx.args.retries
    error = ""
    for attempt in range(1, retries + 1):
        res = run(ctx, cmd, timeout=ctx.args.timeout, stream=ctx.args.verbose)
        if res.ok:
            return True, ""
        error = res.err.strip() or res.out.strip() or f"exit {res.rc}"
        if res.rc == RC_TIMEOUT:
            error = f"timed out after {ctx.args.timeout}s"
        elif is_permanent(error):
            log(f"Not retrying {pkg.name}: permanent error")
            return False, first_error_line(error)
        if attempt < retries:
            delay = min(8.0, 2.0 ** (attempt - 1))
            log(f"Retrying {pkg.name} in {delay:.0f}s (attempt {attempt + 1}/{retries})")
            time.sleep(delay)

    return False, first_error_line(error) if error else "unknown error"


# --------------------------------------------------------------------------
# Wheel prefetch pipeline
# --------------------------------------------------------------------------

class Prefetcher:
    """Warms pip's HTTP cache on a thread pool while installs run.

    Downloads are submitted in install order and the install loop waits only
    on the future for the package it is about to install, so the download of
    package N+1 overlaps the installation of package N.
    """

    def __init__(self, ctx: Ctx, dest: str):
        self.ctx = ctx
        self.dest = dest
        self.timeout = ctx.args.timeout
        self.pool = ThreadPoolExecutor(max_workers=max(1, ctx.args.jobs),
                                       thread_name_prefix="pm-fetch")
        self.futures: dict[str, Future] = {}

    def submit(self, pkgs: list[Pkg]) -> None:
        for pkg in pkgs:
            self.futures[pkg.name] = self.pool.submit(self._fetch, pkg)

    def _fetch(self, pkg: Pkg) -> Res:
        cmd = self.ctx.pip_cmd("download", "--no-deps", "--dest", self.dest)
        if self.ctx.args.pre:
            cmd.append("--pre")
        if self.ctx.args.only_binary:
            cmd.append("--only-binary=:all:")
        return run(self.ctx, cmd + [pkg.spec], timeout=self.timeout)

    def wait(self, pkg: Pkg) -> None:
        """Block until this package's download finishes; a failure is advisory
        because the install step fetches for itself anyway."""
        future = self.futures.get(pkg.name)
        if future is None:
            return
        try:
            future.result(timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 - a failed prefetch is advisory
            log(f"Prefetch failed for {pkg.name}: {exc}")

    def cancel(self) -> None:
        for future in self.futures.values():
            future.cancel()

    def shutdown(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)


# --------------------------------------------------------------------------
# History
# --------------------------------------------------------------------------

def write_private(path: Path, text: str) -> None:
    """Atomically replace `path`; mkstemp means it is 0600 from the first byte."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_history(record: dict) -> None:
    """Append one JSON record per run, trimming the file to MAX_HISTORY records."""
    try:
        HISTORY_PATH.touch(mode=0o600, exist_ok=True)
        os.chmod(HISTORY_PATH, 0o600)
        with open(HISTORY_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
        lines = HISTORY_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        if len(lines) > MAX_HISTORY:
            write_private(HISTORY_PATH, "\n".join(lines[-MAX_HISTORY:]) + "\n")
    except OSError as exc:
        log(f"Could not write history: {exc}")


def read_history(limit: int) -> list[dict]:
    if not HISTORY_PATH.exists():
        return []
    records: list[dict] = []
    try:
        for line in HISTORY_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                records.append(item)
    except OSError:
        return []
    return records[-limit:]


def _number(value, cast=int):
    """History is a hand-editable file; one bad record must not stop the table."""
    try:
        return cast(value or 0)
    except (TypeError, ValueError):
        return cast(0)


def _count(value) -> int:
    return len(value) if isinstance(value, list) else 0


def show_history(ui: UI, limit: int) -> int:
    records = read_history(limit)
    if not records:
        ui.step("note", "No run history yet — runs are recorded automatically unless "
                        "--no-log-json (or \"log_json\": false) is set.", YELLOW)
        return EXIT_OK
    rows = []
    for rec in records:
        code = _number(rec.get("exit_code"))
        # Exit 3 is a --check-only answer, not an error.
        color = {EXIT_OK: GREEN, EXIT_OUTDATED: CYAN, EXIT_FAILURES: YELLOW}.get(code, RED)
        conflicts = rec.get("new_conflicts", rec.get("conflicts", []) or [])
        rows.append([
            str(rec.get("timestamp", "?"))[:19].replace("T", " "),
            ui.c(str(_count(rec.get("upgraded"))), GREEN),
            ui.c(str(_count(rec.get("failures"))), RED if _count(rec.get("failures")) else GREY),
            ui.c(str(_count(conflicts)), YELLOW if _count(conflicts) else GREY),
            human_time(_number(rec.get("elapsed_secs"), float)),
            ui.c(str(code), color),
        ])
    ui.blank()
    ui.step("note", f"Last {len(rows)} run(s) — {HISTORY_PATH}", BLUE)
    ui.table(["When", "Upgraded", "Failed", "Conflicts", "Elapsed", "Exit"],
             rows, aligns="<>>>><")
    return EXIT_OK


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="PakMan.py",
        description="PakMan: a graphical, fast, careful Python package updater.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"PakMan {VERSION}")

    sel = parser.add_argument_group("selection")
    sel.add_argument("-y", "--yes", action="store_true", help="Auto-approve upgrades")
    sel.add_argument("-i", "--interactive", action="store_true",
                     help="Pick packages to upgrade from a numbered list")
    sel.add_argument("--exclude", nargs="+", default=[], metavar="PKG",
                     help="Packages to exclude; glob patterns supported (e.g. --exclude 'boto*')")
    sel.add_argument("--only", nargs="+", default=[], metavar="PKG",
                     help="Upgrade only these packages; glob patterns supported")
    sel.add_argument("--python", metavar="TARGET",
                     help="Work on another interpreter: its path, a venv directory, "
                          "or a version such as 3.14 (see --pythons)")

    beh = parser.add_argument_group("behaviour")
    beh.add_argument("--check-only", action="store_true",
                     help="List outdated packages and exit (exit 3 if any found)")
    beh.add_argument("--dry-run", action="store_true",
                     help="Simulate commands without executing")
    beh.add_argument("--upgrade-pip", action="store_true",
                     help="Upgrade pip itself before upgrading packages")
    beh.add_argument("--pre", action="store_true",
                     help="Include pre-release versions when upgrading")
    beh.add_argument("--only-binary", action="store_true",
                     help="Refuse source distributions (pass --only-binary=:all:)")
    beh.add_argument("--require-venv", action="store_true",
                     help="Refuse to run outside a virtual environment")
    beh.add_argument("--audit", action="store_true",
                     help="Run pip-audit after upgrading (skipped if not installed)")
    beh.add_argument("--no-rollback", action="store_true",
                     help="Skip writing the rollback snapshot file")
    beh.add_argument("--no-batch", action="store_true",
                     help="Skip the batch upgrade attempt; go straight to per-package")
    beh.add_argument("--no-lock", action="store_true",
                     help="Allow concurrent PakMan runs (skips the instance lock)")
    beh.add_argument("--no-config", action="store_true", help=f"Ignore {CONFIG_PATH}")
    beh.add_argument("--export", metavar="FILE",
                     help="Run pip freeze after upgrading and save to FILE")
    beh.add_argument("--notify", action="store_true",
                     help="Send a macOS notification when done")

    perf = parser.add_argument_group("performance")
    perf.add_argument("--uv", action="store_true",
                      help="Use uv for the installs too, not just the outdated check "
                           "(much faster; requires uv on PATH)")
    perf.add_argument("--no-uv", action="store_true",
                      help="Don't use uv at all, even if installed")
    perf.add_argument("--jobs", type=int, default=6, metavar="N",
                      help="Parallel wheel-prefetch workers (1-16)")
    perf.add_argument("--no-prefetch", action="store_true",
                      help="Do not pre-download wheels in parallel")
    perf.add_argument("--retries", type=int, default=2, metavar="N",
                      help="Attempts per package before it is marked failed (min: 1)")
    perf.add_argument("--timeout", type=int, default=600, metavar="SECS",
                      help="Timeout per package (batch gets timeout x package count)")

    out = parser.add_argument_group("output")
    out.add_argument("--color", choices=COLOR_MODES, default="auto",
                     help="Colorise output")
    out.add_argument("--ascii", action="store_true",
                     help="ASCII-only output (no box drawing or emoji)")
    out.add_argument("-q", "--quiet", action="store_true",
                     help="Print only warnings and errors")
    out.add_argument("-v", "--verbose", action="store_true",
                     help="Stream raw pip output instead of progress indicators")
    out.add_argument("--json", action="store_true",
                     help="Output the outdated package list as JSON and exit")
    out.add_argument("--summary-json", action="store_true",
                     help="Print a machine-readable run summary to stdout when the run ends")
    out.add_argument("--log-json", action="store_true", default=True,
                     help=f"Append a structured JSON record per run to {HISTORY_PATH}")
    out.add_argument("--no-log-json", dest="log_json", action="store_false",
                     help="Do not record this run in the history file")
    out.add_argument("--history", nargs="?", type=int, const=15, metavar="N",
                     help="Show the last N recorded runs and exit")
    out.add_argument("--rollbacks", action="store_true",
                     help="List the rollback snapshots on disk and exit")
    out.add_argument("--pythons", action="store_true",
                     help="List the Python interpreters on this machine and exit")

    return parser


def make_ui(args: argparse.Namespace) -> UI:
    # A terminal with a non-UTF-8 encoding should lose a glyph, not the run.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    # Machine-readable output owns stdout; the human UI moves to stderr.
    machine = (args.json or args.summary_json) and not args.pythons
    return UI(
        stream=sys.stderr if machine else sys.stdout,
        color=args.color,
        force_ascii=args.ascii,
        quiet=args.quiet,
    )


def apply_cli_precedence(cli: argparse.Namespace, config: dict) -> None:
    """Command-line flags override the config file, so a flag must not collide
    with the opposite setting there and be reported as a usage error."""
    if cli.no_uv:
        config.pop("uv", None)
    if cli.uv:
        config.pop("no_uv", None)
    wanted = {pat.lower() for pat in cli.only}
    if wanted and "exclude" in config:
        config["exclude"] = [pat for pat in config["exclude"] if pat.lower() not in wanted]
    excluded = {pat.lower() for pat in cli.exclude}
    if excluded and "only" in config:
        config["only"] = [pat for pat in config["only"] if pat.lower() not in excluded]


def validate(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.interactive and args.yes:
        parser.error("--interactive and --yes are mutually exclusive")
    if args.interactive and args.quiet:
        parser.error("--interactive and --quiet are mutually exclusive")
    if args.uv and args.no_uv:
        parser.error("--uv and --no-uv are mutually exclusive")
    if args.retries < 1:
        parser.error("--retries must be at least 1")
    if args.timeout < 1:
        parser.error("--timeout must be at least 1")
    if not 1 <= args.jobs <= 16:
        parser.error("--jobs must be between 1 and 16")
    if args.history is not None and args.history < 1:
        parser.error("--history must be at least 1")
    if args.only and args.exclude:
        overlap = {p.lower() for p in args.only} & {p.lower() for p in args.exclude}
        if overlap:
            parser.error("package(s) appear in both --only and --exclude: "
                         + ", ".join(sorted(overlap)))


def _raise_interrupt(signum, frame) -> None:
    """Turn a signal into the KeyboardInterrupt path, stopping children first.

    They run in their own sessions, so nothing else will tell them to stop.
    """
    stop_children()
    raise KeyboardInterrupt


def install_signal_handlers() -> None:
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        # An ignored signal was ignored on purpose: nohup, or `&` in a script.
        if signal.getsignal(sig) != signal.SIG_IGN:
            signal.signal(sig, _raise_interrupt)


# --------------------------------------------------------------------------
# Reporting helpers
# --------------------------------------------------------------------------

def outdated_table(ui: UI, pkgs: list[Pkg]) -> None:
    rows = []
    for i, p in enumerate(pkgs, 1):
        if p.is_sdist:
            kind = ui.c("sdist", YELLOW)
        elif p.filetype:
            kind = ui.c(p.filetype, GREY)
        else:
            kind = ui.c("?", GREY)
        rows.append([
            ui.c(str(i), GREY),
            ui.c(p.name, BOLD),
            ui.c(p.version, YELLOW),
            ui.c(p.latest, GREEN),
            kind,
        ])
    ui.table(["#", "Package", "Current", "Latest", "Type"], rows, aligns="><<<<")
    sdists = sum(1 for p in pkgs if p.is_sdist)
    if sdists:
        ui.note(f"{sdists} package(s) ship only a source distribution — "
                f"they build on install (--only-binary refuses them)")


def summary_panel(ui: UI, upgraded: list[str], failures: list[tuple[str, str]],
                  excluded: int, new_conflicts: list[str], elapsed: float,
                  rollback: Path | None, tool: str, interrupted: bool,
                  held_back: list[str] | None = None, dry_run: bool = False) -> None:
    if interrupted:
        title, color = "Interrupted", YELLOW
    elif dry_run:
        title, color = "Dry run: nothing was changed", BLUE
    elif failures:
        title, color = "Completed with failures", YELLOW
    elif new_conflicts:
        title, color = "Done, with new dependency conflicts", YELLOW
    else:
        title, color = "Done", GREEN

    def row(label: str, value: str, value_color: str = "") -> str:
        return f"{ui.c(pad(label, 14), GREY)}{ui.c(value, value_color)}"

    lines = [
        row("Would upgrade" if dry_run else "Upgraded", str(len(upgraded)),
            GREEN if upgraded else ""),
        row("Failed", str(len(failures)), RED if failures else ""),
    ]
    if held_back:
        lines.append(row("Held back", str(len(held_back)), YELLOW))
    if excluded:
        lines.append(row("Excluded", str(excluded), YELLOW))
    if new_conflicts:
        lines.append(row("New conflicts", str(len(new_conflicts)), YELLOW))
    lines.append(row("Installer", tool))
    if rollback is not None:
        lines.append(row("Rollback", str(rollback)))
    lines.append(row("Elapsed", human_time(elapsed)))
    if _log_enabled:
        lines.append(row("Log", str(LOG_PATH)))
    ui.blank()
    ui.panel(title, lines, color=color)


def build_record(ctx: Ctx, upgraded: list[str], failures: list[tuple[str, str]],
                 excluded: int, all_conflicts: list[str], new_conflicts: list[str],
                 elapsed: float, rollback: Path | None, tool: str,
                 interrupted: bool, exit_code: int, outdated: list[Pkg] | None = None,
                 held_back: list[str] | None = None, verified: bool = True) -> dict:
    return {
        "version": VERSION,
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "python": ctx.python,
        "installer": tool,
        "dry_run": ctx.args.dry_run,
        "outdated": [{"name": p.name, "version": p.version, "latest_version": p.latest}
                     for p in outdated or []],
        "upgraded": upgraded,
        "held_back": held_back or [],
        "dependencies_verified": verified,
        "failures": [{"name": n, "error": e} for n, e in failures],
        "excluded": excluded,
        "conflicts": all_conflicts,
        "new_conflicts": new_conflicts,
        "rollback": str(rollback) if rollback else "",
        "elapsed_secs": round(elapsed, 1),
        "interrupted": interrupted,
        "exit_code": exit_code,
    }


def write_json(payload) -> None:
    try:
        json.dump(payload, sys.stdout, indent=2)
        sys.stdout.write("\n")
        sys.stdout.flush()
    except BrokenPipeError:
        silence_stream(sys.stdout)


def finish_reporting(ctx: Ctx, record: dict) -> None:
    if ctx.args.log_json and not ctx.args.dry_run:
        write_history(record)
    if ctx.args.summary_json:
        write_json(record)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    ui = make_ui(args)

    log_ok = setup_logging()

    ignored_python = None
    if not args.no_config:
        config = load_config(ui)
        if config:
            apply_cli_precedence(args, config)
            # Running from inside a venv is already a choice of interpreter.
            if args.python is None and in_virtualenv():
                ignored_python = config.pop("python", None)
            parser.set_defaults(**config)
            args = parser.parse_args(argv)
            ui = make_ui(args)

    validate(parser, args)

    if not log_ok:
        ui.warn(f"Could not open {LOG_PATH}; continuing without a log file.")

    if args.history is not None:
        return show_history(ui, args.history)
    if args.rollbacks:
        return show_rollbacks(ui)

    # Fail fast in cron/launchd instead of hanging on input()
    needs_tty = not args.pythons and (args.interactive or not (
        args.yes or args.dry_run or args.check_only or args.json
    ))
    if needs_tty and not sys.stdin.isatty():
        ui.error("Non-interactive session and no -y/--yes flag; refusing to prompt.")
        return EXIT_FATAL

    # SIGTERM (launchd stopping the job) takes the same clean path as Ctrl-C.
    install_signal_handlers()

    start = time.monotonic()
    log(f"--- PakMan {VERSION} run started: {shlex.join(sys.argv[1:])} ---")

    uv = find_uv(args.no_uv)
    ctx = Ctx(ui, args, pip_env(), uv)
    if ignored_python is not None:
        ui.note(f"ignoring \"python\": \"{ignored_python}\" from {CONFIG_PATH}: "
                f"PakMan is running in a venv")
    if args.python is not None:
        target = resolve_python(ctx, args.python)
        if target is not None:
            ctx.aim(target)
            log(f"Target interpreter: {ctx.python} ({target.version})")
        elif not args.pythons:
            # --pythons still lists: it is how to find a replacement.
            return EXIT_FATAL
    if args.pythons:
        return show_pythons(ctx)

    sep = " · " if ui.uni else " | "
    facts = [
        ctx.python,
        "venv" if ctx.target.venv else "global",
        f"uv+pip" if ctx.use_uv_install else ("uv check" if uv else "pip"),
    ]
    if args.dry_run:
        facts.append("dry-run")
    ui.banner(f"PakMan {VERSION}", sep.join(facts))

    if args.uv and not uv:
        ui.warn("--uv requested but uv is not on PATH; falling back to pip.")
    if not check_environment(ctx):
        return EXIT_FATAL

    # These only read, so they need not wait for (or be refused by) a real run.
    read_only = args.dry_run or args.check_only or args.json
    with single_instance(ui, enabled=not args.no_lock and not read_only) as acquired:
        if not acquired:
            return EXIT_FATAL
        return run_upgrade(ctx, start)


def report_other_pythons(ctx: Ctx, others: list[Interp]) -> None:
    """Nothing was outdated, but this interpreter may not be the one that matters."""
    ctx.ui.blank()
    ctx.ui.warn(f"This run only checked {ctx.target.label} ({ctx.target.size}): {ctx.python}")
    for interp in others:
        ctx.ui.command(f"{interp.label} has {interp.size}; check it with: "
                       f"--python {shlex.quote(interp.ref)}")
    log(f"Only checked {ctx.python} ({ctx.target.size}); more packages in: "
        + ", ".join(f"{i.path} ({i.packages})" for i in others))


def can_ask(ctx: Ctx) -> bool:
    """Whether a question would reach someone who is there to answer it."""
    args = ctx.args
    unattended = (args.yes or args.quiet or args.check_only or args.dry_run
                  or args.summary_json)
    return not unattended and sys.stdin.isatty() and ctx.ui.tty


def run_upgrade(ctx: Ctx, start: float, switched: bool = False) -> int:
    ui, args = ctx.ui, ctx.args
    live = not args.verbose

    if args.upgrade_pip and switched:
        # Agreeing to check another interpreter is not agreeing to change its pip.
        ui.note("--upgrade-pip does not apply here; pip is listed like any other package")
    elif args.upgrade_pip and ctx.has_pip and not (args.check_only or args.json):
        with ui.status("Upgrading pip itself", live=live) as st:
            res = run(ctx, ctx.pip_cmd("install", "--upgrade", "pip"),
                      timeout=args.timeout, stream=args.verbose, dry=True)
            if res.ok:
                st.done("pip is up to date")
            else:
                # Not fatal: the packages we were asked to upgrade can still
                # be upgraded by the pip that is already installed.
                st.done(f"Could not upgrade pip: {first_error_line(res.message)}",
                        glyph="warn", color=YELLOW)
                log(f"pip self-upgrade failed (non-fatal): {res.message}")

    # -- outdated list, with a dependency-health baseline taken alongside it --
    baseline: list[str] | None = []
    others: list[Interp] = []
    with ui.status("Checking for outdated packages", live=live) as st:
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="pm-query") as pool:
            fut_outdated = pool.submit(get_outdated, ctx)
            # A conflict that already existed is not this run's fault; taking
            # the baseline now is free because it overlaps the slow query.
            fut_baseline = pool.submit(pip_check, ctx) if not args.dry_run else None
            # Only a default can be the wrong interpreter: a venv was entered
            # on purpose, and so was anything --python named.
            fut_others = (pool.submit(better_pythons, ctx)
                          if not (ctx.chosen or ctx.target.venv or args.json) else None)
            outdated, source, error = fut_outdated.result()
            if fut_baseline is not None:
                baseline = fut_baseline.result()
            if fut_others is not None:
                others = fut_others.result()
        if error:
            st.done(f"Could not read the outdated list: {error}", glyph="fail", color=RED)
            log(f"FATAL: {error}")
            return EXIT_FATAL
        st.done(f"Found {len(outdated)} outdated package(s) (via {source})")
    # Not before the query: it decides whether uv can be used here at all.
    tool = "uv" if ctx.use_uv_install else "pip"

    if baseline:
        ui.note(f"{len(baseline)} pre-existing dependency conflict(s) — not caused by this run")

    excluded = 0
    if args.only:
        before = len(outdated)
        outdated = [p for p in outdated if matches_any(p.name, args.only)]
        excluded += before - len(outdated)
    if args.exclude:
        before = len(outdated)
        outdated = [p for p in outdated if not matches_any(p.name, args.exclude)]
        dropped = before - len(outdated)
        excluded += dropped
        if dropped:
            ui.note(f"excluded {dropped} package(s) via --exclude")

    # --json keeps its documented meaning: the outdated list, then exit. Adding
    # --check-only asks for its exit code too.
    if args.json:
        write_json([
            {"name": p.name, "version": p.version,
             "latest_version": p.latest, "latest_filetype": p.filetype}
            for p in outdated
        ])
        return EXIT_OUTDATED if args.check_only and outdated else EXIT_OK

    if not outdated and not excluded and others:
        report_other_pythons(ctx, others)
        best = max(others, key=lambda i: i.packages)
        try:
            switch = can_ask(ctx) and confirm(
                ui, f"\n{ui.g['bullet']} Check {best.label} ({best.size}) instead? (y/N): ")
        except KeyboardInterrupt:
            ui.blank()
            ui.warn("Interrupted — nothing was upgraded.")
            log("Run interrupted at the interpreter prompt.")
            finish_reporting(ctx, build_record(ctx, [], [], excluded, baseline or [], [],
                                               time.monotonic() - start, None, tool, True,
                                               EXIT_INTERRUPT))
            return EXIT_INTERRUPT
        if switch:
            ctx.aim(best)
            log(f"Switched to {ctx.python} ({best.version}) at the prompt.")
            ui.blank()
            ui.step("sync", f"Checking {best.label}", BLUE)
            if not check_environment(ctx):
                return EXIT_FATAL
            return run_upgrade(ctx, start, switched=True)

    if not outdated:
        elapsed = time.monotonic() - start
        ui.blank()
        ui.panel("Nothing to upgrade" if excluded
                 else f"All packages are up to date ({ctx.target.label})", [
            f"{ui.c(pad('Excluded', 14), GREY)}{excluded}",
            f"{ui.c(pad('Elapsed', 14), GREY)}{human_time(elapsed)}",
        ], color=GREEN)
        log("Everything up to date. Run complete.")
        if args.notify:
            send_notification("PakMan", "Nothing to upgrade." if excluded
                              else "All packages are up to date!")
        record = build_record(ctx, [], [], excluded, baseline or [], [], elapsed,
                              None, tool, False, EXIT_OK)
        finish_reporting(ctx, record)
        return EXIT_OK

    ui.blank()
    ui.step("search", f"{len(outdated)} outdated package(s)", BLUE)
    outdated_table(ui, outdated)
    if others:
        best = max(others, key=lambda i: i.packages)
        ui.command(f"this only covers {ctx.target.label} ({ctx.target.size}); {best.label} "
                   f"has {best.size}: --python {shlex.quote(best.ref)}")

    if args.check_only:
        elapsed = time.monotonic() - start
        ui.note(f"check-only: nothing was upgraded ({human_time(elapsed)})")
        log(f"Check-only run: {len(outdated)} package(s) outdated.")
        finish_reporting(ctx, build_record(ctx, [], [], excluded, baseline or [], [], elapsed,
                                           None, tool, False, EXIT_OUTDATED, outdated=outdated))
        return EXIT_OUTDATED

    # -- consent -----------------------------------------------------------
    if args.interactive:
        outdated = select_packages(ui, outdated)
        if not outdated:
            ui.note("nothing selected — upgrade canceled")
            finish_reporting(ctx, build_record(ctx, [], [], excluded, baseline or [], [],
                                               time.monotonic() - start, None, tool, False,
                                               EXIT_OK))
            return EXIT_OK
    elif not args.yes:
        if args.dry_run:
            ui.note("[dry-run] skipping confirmation prompt")
        elif not confirm(ui, f"\n{ui.g['bullet']} Upgrade these "
                             f"{len(outdated)} package(s)? (y/N): "):
            ui.note("upgrade canceled")
            finish_reporting(ctx, build_record(ctx, [], [], excluded, baseline or [], [],
                                               time.monotonic() - start, None, tool, False,
                                               EXIT_OK, outdated=outdated))
            return EXIT_OK

    # -- reject suspicious names before anything reaches a subprocess ------
    failures: list[tuple[str, str]] = []
    valid: list[Pkg] = []
    for pkg in outdated:
        if VALID_PKG.fullmatch(pkg.name):  # fullmatch: "$" would allow a trailing newline
            valid.append(pkg)
        else:
            failures.append((pkg.name, "invalid package name — skipped"))
            ui.error(f"Skipping invalid package name: {pkg.name!r}")
            log(f"SKIPPED invalid package name: {pkg.name!r}")
    if not valid:
        finish_reporting(ctx, build_record(ctx, [], failures, excluded, baseline or [], [],
                                           time.monotonic() - start, None, tool, False,
                                           EXIT_FAILURES))
        return EXIT_FAILURES

    rollback = None if args.no_rollback else write_rollback(ctx, valid)

    upgraded, interrupted = perform_upgrades(ctx, valid, failures)
    held_back: list[str] = []
    if interrupted:
        for name in upgraded:
            log(f"Upgraded: {name}")
    else:
        upgraded, held_back = verify_upgrades(ctx, valid, upgraded)
    for name in held_back:
        ui.warn(f"{name} stayed at its current version: a requirement or "
                f"constraint rules out the latest one.")

    # -- post-upgrade health ----------------------------------------------
    all_conflicts: list[str] = []
    new_conflicts: list[str] = []
    audited: list[str] = []
    verified = True
    if not interrupted and not args.dry_run:
        resolved: list[str] = []
        with ui.status("Verifying dependencies (pip check)", live=live) as st:
            after = pip_check(ctx)
            verified = after is not None
            all_conflicts = after or []
            if baseline is not None:
                new_conflicts = [line for line in all_conflicts if line not in baseline]
                resolved = [line for line in baseline if line not in all_conflicts] if verified else []
            if not verified:
                st.done("Could not verify dependencies: the check itself failed",
                        glyph="warn", color=YELLOW)
            elif not all_conflicts:
                st.done("No broken dependencies")
            elif baseline is None:
                st.done(f"{len(all_conflicts)} dependency conflict(s); no baseline "
                        f"to tell which are new", glyph="warn", color=YELLOW)
            elif not new_conflicts:
                st.done(f"{len(all_conflicts)} pre-existing conflict(s), none new",
                        glyph="warn", color=YELLOW)
            else:
                st.done(f"{len(new_conflicts)} new dependency conflict(s) "
                        f"introduced by this run", glyph="fail", color=RED)
        for line in new_conflicts:
            ui.warn(line)
        if resolved:
            ui.ok(f"{len(resolved)} pre-existing conflict(s) resolved by this run")
        if new_conflicts and rollback is not None:
            ui.command(ctx.undo_hint(rollback))
        for line in new_conflicts:
            log(f"NEW CONFLICT: {line}")

        if args.audit:
            _, audited = run_audit(ctx)
        if args.export:
            export_freeze(ctx, args.export)
    elif not interrupted and args.dry_run:
        ui.note("[dry-run] would verify dependencies with pip check")
        if args.audit:
            run_audit(ctx)
        if args.export:
            export_freeze(ctx, args.export)

    elapsed = time.monotonic() - start

    if failures:
        if ui.quiet:
            # --quiet still owes the caller its warnings and errors.
            for name, error in failures:
                ui.error(f"{name}: {error or 'unknown error'}")
        else:
            ui.blank()
            ui.step("warn", "Failures", YELLOW)
            ui.table(["Package", "Error"],
                     [[ui.c(n, BOLD), e or "unknown error"] for n, e in failures])

    if interrupted:
        exit_code = EXIT_INTERRUPT
    elif failures:
        exit_code = EXIT_FAILURES
    else:
        exit_code = EXIT_OK

    summary_panel(ui, upgraded, failures, excluded, new_conflicts, elapsed,
                  rollback, tool, interrupted, held_back=held_back, dry_run=args.dry_run)

    if args.notify and not args.dry_run:
        if interrupted:
            send_notification("PakMan", "Run interrupted.")
        elif failures:
            send_notification("PakMan", f"Done with {len(failures)} failure(s). Check the log.")
        elif new_conflicts:
            send_notification("PakMan", f"{len(upgraded)} upgraded, "
                                        f"{len(new_conflicts)} new conflict(s).")
        else:
            send_notification("PakMan", f"{len(upgraded)} package(s) upgraded successfully!")

    done_word = "would upgrade" if args.dry_run else "upgraded"
    log(f"Run complete: {len(upgraded)} {done_word}, {len(held_back)} held back, "
        f"{len(failures)} failed, {len(new_conflicts)} new conflict(s), "
        f"elapsed {elapsed:.1f}s, exit {exit_code}")

    record = build_record(ctx, [] if args.dry_run else upgraded, failures, excluded,
                          all_conflicts, new_conflicts, elapsed, rollback, tool,
                          interrupted, exit_code, outdated=valid, held_back=held_back,
                          verified=verified)
    if audited:
        record["audit_findings"] = audited
    finish_reporting(ctx, record)
    return exit_code


def verify_upgrades(ctx: Ctx, pkgs: list[Pkg],
                    upgraded: list[str]) -> tuple[list[str], list[str]]:
    """Split `upgraded` into (actually moved, held back).

    pip exits 0 when the resolver decides a package has to stay where it is,
    because of what something else requires. Only the installed version says
    which happened. If it cannot be read, the installer's word stands.
    """
    if not upgraded or ctx.args.dry_run:
        return upgraded, []
    versions = installed_versions(ctx)
    if versions is None:
        log("Could not read installed versions; trusting the installer's exit code.")
        return upgraded, []
    by_name = {p.name: p for p in pkgs}
    moved, held = [], []
    for name in upgraded:
        pkg = by_name[name]
        now = versions.get(normalize_name(name), pkg.latest)
        if now == pkg.version:
            held.append(name)
            log(f"Held back: {name} stayed at {pkg.version} (latest is {pkg.latest})")
        else:
            moved.append(name)
            log(f"Upgraded: {name} {pkg.version} -> {now}")
    return moved, held


def perform_upgrades(ctx: Ctx, pkgs: list[Pkg],
                     failures: list[tuple[str, str]]) -> tuple[list[str], bool]:
    """Batch first, then per-package with a pipelined prefetch on fallback."""
    ui, args = ctx.ui, ctx.args
    upgraded: list[str] = []

    ui.blank()
    ui.step("up", f"Upgrading {len(pkgs)} package(s)", BLUE)

    try:
        if not args.no_batch:
            succeeded, batch_error = batch_upgrade(ctx, pkgs)
            if succeeded:
                return [p.name for p in pkgs], False
            if is_environment_error(batch_error):
                failures.extend((p.name, first_error_line(batch_error)) for p in pkgs)
                return upgraded, False
    except KeyboardInterrupt:
        ui.blank()
        ui.warn("Interrupted during the batch upgrade — nothing recorded as upgraded.")
        log("Run interrupted during batch upgrade.")
        return upgraded, True

    # uv resolves and downloads in parallel already; prefetching for it would
    # only warm a cache it does not read.
    prefetch = not args.no_prefetch and not args.dry_run and not ctx.use_uv_install
    tmpdir = tempfile.TemporaryDirectory(prefix="pakman_prefetch_") if prefetch else None
    fetcher = Prefetcher(ctx, tmpdir.name) if tmpdir else None
    if fetcher is not None:
        fetcher.submit(pkgs)

    bar = ui.progress(len(pkgs), "upgrading", live=not args.verbose)
    interrupted = False
    try:
        with bar:
            for pkg in pkgs:
                bar.set_current(pkg.name)
                if fetcher is not None:
                    fetcher.wait(pkg)
                t0 = time.monotonic()
                success, error = upgrade_one(ctx, pkg)
                took = time.monotonic() - t0
                if success:
                    upgraded.append(pkg.name)
                    bar.advance(
                        f"  {ui.c(ui.g['ok'], GREEN)} {ui.c(pad(pkg.name, 28), BOLD)}"
                        f" {ui.c(pkg.version, GREY)} {ui.g['arrow']} "
                        f"{ui.c(pkg.latest, GREEN)} {ui.c(f'({took:.1f}s)', GREY)}"
                    )
                else:
                    failures.append((pkg.name, error))
                    log(f"FAILED: {pkg.name} — {error}")
                    bar.advance(
                        f"  {ui.c(ui.g['fail'], RED)} {ui.c(pad(pkg.name, 28), BOLD)}"
                        f" {ui.c(clip(error, 60), RED)}"
                    )
                    if is_environment_error(error):
                        rest = [p for p in pkgs if p.name != pkg.name
                                and p.name not in upgraded
                                and p.name not in {name for name, _ in failures}]
                        failures.extend((p.name, error) for p in rest)
                        ui.warn(f"Not attempting the other {len(rest)} package(s): "
                                f"nothing can install into this environment.")
                        break
    except KeyboardInterrupt:
        interrupted = True
        remaining = max(0, len(pkgs) - len(upgraded) - len(failures))
        ui.blank()
        ui.warn(f"Interrupted — {len(upgraded)} upgraded, {len(failures)} failed, "
                f"{remaining} not attempted.")
        log(f"Run interrupted: {len(upgraded)} upgraded, {len(failures)} failed, "
            f"{remaining} not attempted.")
    finally:
        if fetcher is not None:
            fetcher.cancel()
            fetcher.shutdown()
        if tmpdir is not None:
            tmpdir.cleanup()

    return upgraded, interrupted


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.stderr.write("\nInterrupted.\n")
        log("Run interrupted by user.")
        sys.exit(EXIT_INTERRUPT)
    except BrokenPipeError:
        os._exit(EXIT_OK)
