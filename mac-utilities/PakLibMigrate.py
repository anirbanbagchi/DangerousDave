#!/usr/bin/env python3
"""
PakLibMigrate — copies the Python packages of one interpreter to another, safely.
--------------------------------------------------------------------------------
Author :  Anirban Bagchi

The source is only ever read. The target is changed only after a plan, a
rehearsal in a throwaway venv and a confirmation, using exactly the files that
were rehearsed, and --undo takes it back.

Python 3.10+, standard library only.
"""

from __future__ import annotations

import argparse
import ast
import codecs
import datetime
import fcntl
import fnmatch
import glob
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

VERSION = "1.0.0"

HOME = Path.home()
LOG_PATH = HOME / ".paklibmigrate.log"
HISTORY_PATH = HOME / ".paklibmigrate_history.jsonl"
LOCK_PATH = HOME / ".paklibmigrate.lock"
CONFIG_PATH = HOME / ".paklibmigraterc.json"
ROLLBACK_GLOB = ".paklibmigrate_rollback_*.json"
ROLLBACK_RE = re.compile(r"\.paklibmigrate_rollback_\d{8}_\d{6}\.json")

MAX_ROLLBACKS = 5
MAX_HISTORY = 500           # history records retained in the JSONL file
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUPS = 3

# Where other interpreters are looked for. Never PATH: anything can put a
# directory there, and whatever is found gets run.
INTERPRETER_GLOBS = [
    "/Library/Frameworks/Python.framework/Versions/3.*/bin/python3",
    "/Library/Frameworks/PythonT.framework/Versions/3.*/bin/python3.[0-9]*t",
    "/opt/homebrew/bin/python3.[0-9]*",
    "/usr/local/bin/python3.[0-9]*",
    "~/.pyenv/versions/*/bin/python3",
    "~/.local/share/uv/python/*/bin/python3",
]
PROBE_TIMEOUT = 15          # seconds an interpreter gets to describe itself
QUERY_TIMEOUT = 300         # seconds for an inventory, a pip check, a venv
IMPORT_TIMEOUT = 60         # seconds one package gets to import

# The oldest pip with everything used here (--python, --dry-run --report). The
# one after it is the first that knows --break-system-packages.
MIN_PIP = (23, 0)
MIN_PIP_MANAGED = (23, 0, 1)

DISK_MARGIN = 200 * 1024 * 1024     # bytes to leave free after installing
BYTECODE_FACTOR = 1.5               # compiled .pyc files come on top of a wheel
MAX_IMPORTS = 10                    # modules imported per package

# PEP 508 project name rules — reject anything else before it reaches pip.
VALID_PKG = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$")

# The target has its own, and replacing pip with another's is how it breaks.
TOOLING = frozenset({"pip", "setuptools", "wheel"})

# Backports of modules that are in the standard library now. Installed on a
# current Python they shadow the real thing, and some of them break it.
OBSOLETE = frozenset({
    "argparse", "asyncio", "contextvars", "dataclasses", "enum34", "faulthandler",
    "functools32", "futures", "hashlib", "hmac", "importlib", "ipaddress",
    "multiprocessing", "ordereddict", "pathlib", "selectors34", "singledispatch",
    "ssl", "statistics", "subprocess32", "typing", "unittest2", "uuid", "wsgiref",
})

# Top-level directories a wheel can ship that are not what it is for.
NOT_FOR_IMPORT = frozenset({
    "benchmark", "benchmarks", "conftest", "doc", "docs", "example", "examples",
    "sample", "samples", "setup", "test", "testing", "tests",
})

# Exit codes for scripting/cron use
EXIT_OK = 0          # success, nothing to do, or the user said no
EXIT_FATAL = 1       # unrecoverable error, including a usage error
EXIT_FAILURES = 2    # run completed but one or more packages were not migrated
EXIT_PENDING = 3     # --check-only / --json found something to migrate
EXIT_INTERRUPT = 130 # Ctrl-C / SIGTERM

# Synthetic exit codes used only in audit lines and error paths.
RC_NOT_FOUND = 127
RC_TIMEOUT = 124

COLOR_MODES = ("auto", "always", "never")
SCOPES = ("top", "requested", "all")
VERSION_MODES = ("min", "compatible", "exact", "latest")
BUILD_MODES = ("ask", "allow", "never")


class Fatal(Exception):
    """The run cannot go on. `hints` are lines saying what to do about it."""

    def __init__(self, message: str, *hints: str):
        super().__init__(message)
        self.message = message
        self.hints = hints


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


_logger = logging.getLogger("paklibmigrate")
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
    # One line per entry: text from a child must not be able to forge another.
    message = re.sub(r"[\v\f\x1c-\x1e\x85  ]", " ", message.rstrip())
    _logger.info(UNSAFE_RE.sub("", message).replace("\r", "").replace("\n", "\n    "))


def audit(cmd: list[str], rc: int, note: str = "") -> None:
    """One AUDIT line per subprocess call: exact command, exit code, duration."""
    suffix = f" {note}" if note else ""
    line = shlex.join(cmd).replace("\n", "\\n")
    log(f"AUDIT: {line} -> exit {rc}{suffix}")

# --------------------------------------------------------------------------
# Terminal presentation
# --------------------------------------------------------------------------

RESET = "\033[0m"
BOLD = "\033[1m"
RED = "\033[91m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
BLUE = "\033[94m"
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

    def write(self, text: str) -> None:
        try:
            self.stream.write(text)
        except OSError:
            # The reader went away (`| head`), or the terminal did. That must
            # not abort a run part-way through or change its exit code.
            silence_stream(self.stream)

    def flush(self) -> None:
        try:
            self.stream.flush()
        except OSError:
            silence_stream(self.stream)

    def _raw(self, text: str) -> None:
        """Write through, stepping around the live line if one is active."""
        with self.lock:
            live = self.live
            if live is not None:
                live.clear()
            # Colors are all the control sequences there is a use for.
            self.write(UNSAFE_RE.sub("", text))
            if live is not None:
                live.draw()
            self.flush()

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

    def command_always(self, text: str) -> None:
        """What to do about an error: shown under --quiet too, and never clipped."""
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
        self.ui.write("\r\033[2K")

    def draw(self) -> None:
        self.ui.write("\r\033[2K" + clip(self.render(), self.ui.width - 1))

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            with self.ui.lock:
                if self.ui.live is self:
                    self._frame += 1
                    self.draw()
                    self.ui.flush()

    def __enter__(self):
        if self.enabled:
            with self.ui.lock:
                self.ui.live = self
                self.draw()
                self.ui.flush()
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
                self.ui.flush()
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
                self.ui.flush()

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
                self.ui.flush()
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
                self.ui.flush()

    def advance(self, line: str = "") -> None:
        """Record one completed item and print its result line above the bar."""
        self.done_count += 1
        if line:
            self.ui.out(line)
        elif self.enabled:
            with self.ui.lock:
                self.draw()
                self.ui.flush()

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
# Text helpers
# --------------------------------------------------------------------------

BREAK_RE = re.compile(r"[\t\n\v\f\r\x1c-\x1e\x85  ]")
CONTROL_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x1f\x7f-\x9f]")
UNSAFE_RE = re.compile(r"\x1b(?!\[[0-9;]*m)|[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f-\x9f]")
USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/?#\s'\"]+@")
SECRET_QUERY_RE = re.compile(
    r"([?&;][^=&#\s]*(?:token|secret|password|passwd|signature|credential|auth|key|sig)"
    r"[^=&#\s]*=)[^&#\s]+", re.I)


def clean(text: str) -> str:
    """Text from a child or a file, made safe to print: on one line, with no
    control characters that could repaint the terminal, and no passwords."""
    return redact(CONTROL_RE.sub("", BREAK_RE.sub(" ", text)))


def redact(text: str) -> str:
    """Hide the credentials in any URL in `text`. The git@ of an SSH URL is a
    user name everyone has, not a secret."""
    text = USERINFO_RE.sub(
        lambda m: m.group() if m.group().endswith("://git@") else f"{m.group(1)}****@", text)
    return SECRET_QUERY_RE.sub(r"\1****", text)


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def listing(names, limit: int = 8) -> str:
    """'a, b, c and 4 more'"""
    names = list(names)
    if len(names) <= limit:
        return ", ".join(names)
    return f"{', '.join(names[:limit])} and {len(names) - limit} more"


def normalize_name(name: str) -> str:
    """PEP 503: Bar_Baz, bar.baz and bar-baz are one project."""
    return re.sub(r"[-_.]+", "-", name).lower()


def valid_name(name: str) -> bool:
    # fullmatch: "$" would allow a trailing newline
    return bool(VALID_PKG.fullmatch(name))


def matches_any(name: str, patterns: list[str]) -> bool:
    """Glob match on normalized names, so Foo_* also finds foo-bar."""
    lowered = normalize_name(name)
    return any(fnmatch.fnmatchcase(lowered, normalize_name(pat)) for pat in patterns)


def one_line(script: str) -> str:
    """A multi-line script as one line, so that its AUDIT line is one line too."""
    return f"exec({json.dumps(script)})"


# --------------------------------------------------------------------------
# Versions and requirements (PEP 440 and PEP 508)
# --------------------------------------------------------------------------

_VERSION_RE = re.compile(r"""
    v?
    (?:(?P<epoch>[0-9]+)!)?
    (?P<release>[0-9]+(?:\.[0-9]+)*)
    (?:[-_.]?(?P<pre_l>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>[0-9]+)?)?
    (?P<post>-(?P<post_n1>[0-9]+)|[-_.]?(?:post|rev|r)[-_.]?(?P<post_n2>[0-9]+)?)?
    (?P<dev>[-_.]?dev[-_.]?(?P<dev_n>[0-9]+)?)?
    (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?
""", re.VERBOSE | re.IGNORECASE | re.ASCII)

_PRE_LETTERS = {"alpha": "a", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc"}
_LOWEST, _HIGHEST = (-1,), (1,)     # sort before and after every (0, ...) below


class Version:
    """A PEP 440 version: comparable, and normalized when printed."""

    __slots__ = ("epoch", "release", "pre", "post", "dev", "local", "key")

    def __init__(self, text: str):
        m = _VERSION_RE.fullmatch(text.strip()) if len(text) <= 200 else None
        if m is None:
            raise ValueError(f"not a PEP 440 version: {text!r}")
        self.epoch = int(m["epoch"] or 0)
        self.release = tuple(int(part) for part in m["release"].split("."))
        self.pre = None
        if m["pre_l"]:
            letter = m["pre_l"].lower()
            self.pre = (_PRE_LETTERS.get(letter, letter), int(m["pre_n"] or 0))
        self.post = int(m["post_n1"] or m["post_n2"] or 0) if m["post"] else None
        self.dev = int(m["dev_n"] or 0) if m["dev"] else None
        self.local = ".".join(
            str(int(p)) if p.isdigit() else p.lower()
            for p in re.split(r"[-_.]", m["local"])) if m["local"] else ""
        self.key = self._key(self.local)

    def _key(self, local: str) -> tuple:
        release = self.release
        while len(release) > 1 and release[-1] == 0:
            release = release[:-1]
        if self.pre is None and self.post is None and self.dev is not None:
            pre = _LOWEST               # 1.0.dev1 comes before 1.0a1
        else:
            pre = _HIGHEST if self.pre is None else (0, *self.pre)
        post = _LOWEST if self.post is None else (0, self.post)
        dev = _HIGHEST if self.dev is None else (0, self.dev)
        parts = tuple((1, int(p), "") if p.isdigit() else (0, 0, p)
                      for p in local.split(".")) if local else ()
        return (self.epoch, release, pre, post, dev, parts)

    @property
    def base(self) -> str:
        """The version without its local label."""
        text = f"{self.epoch}!" if self.epoch else ""
        text += ".".join(map(str, self.release))
        if self.pre:
            text += "%s%d" % self.pre
        if self.post is not None:
            text += f".post{self.post}"
        if self.dev is not None:
            text += f".dev{self.dev}"
        return text

    @property
    def public_key(self) -> tuple:
        return self._key("")

    @property
    def is_pre(self) -> bool:
        return self.pre is not None or self.dev is not None

    def __str__(self) -> str:
        return f"{self.base}+{self.local}" if self.local else self.base

    def __eq__(self, other) -> bool:
        return isinstance(other, Version) and self.key == other.key

    def __lt__(self, other: Version) -> bool:
        return self.key < other.key

    def __hash__(self) -> int:
        return hash(self.key)


def parse_version(text: str) -> Version | None:
    try:
        return Version(str(text))
    except ValueError:
        return None


def is_older(one: str, other: str) -> bool:
    """Whether version `one` is older than `other`, local labels aside. False
    when either is not a version, because then nobody can say."""
    a, b = parse_version(one), parse_version(other)
    return bool(a and b and a.public_key < b.public_key)


_CLAUSE_RE = re.compile(r"\s*(===|~=|==|!=|<=|>=|<|>)\s*([^\s,;()]+)\s*")


class Specifier:
    """A PEP 440 specifier set such as '>=1.2,!=1.5,<2'. Empty means anything."""

    def __init__(self, text: str = ""):
        self.clauses: list[tuple[str, str]] = []
        text = text.strip()
        for part in text.split(",") if text else []:
            m = _CLAUSE_RE.fullmatch(part)
            if m is None:
                raise ValueError(f"not a version specifier: {part.strip()!r}")
            op, version = m.groups()
            wild = op in ("==", "!=") and version.endswith(".*")
            if op == "===":
                if not re.fullmatch(r"[A-Za-z0-9.!+_-]+", version):
                    raise ValueError(f"not a version: {version!r}")
            else:
                parsed = Version(version[:-2] if wild else version)
                if op == "~=" and len(parsed.release) < 2:
                    raise ValueError(f"~= needs at least two parts: {version!r}")
                if parsed.local and op not in ("==", "!=") or wild and parsed.local:
                    raise ValueError(f"a local version label is not allowed in {part.strip()!r}")
                version = parsed.base if wild else str(parsed)
                version += ".*" if wild else ""
            self.clauses.append((op, version))

    def __str__(self) -> str:
        return ",".join(op + version for op, version in self.clauses)

    @property
    def wants_pre(self) -> bool:
        return any(op not in ("===", "!=") and not version.endswith(".*")
                   and Version(version).is_pre for op, version in self.clauses)

    def contains(self, text: str) -> bool:
        found = parse_version(text)
        return all(self._holds(op, version, found, text) for op, version in self.clauses)

    @staticmethod
    def _holds(op: str, version: str, found: Version | None, text: str) -> bool:
        if op == "===":
            return text.strip().lower() == version.lower()
        if found is None:
            return False
        if version.endswith(".*"):
            return Specifier._prefix(found, Version(version[:-2])) == (op == "==")
        want = Version(version)
        have = found.key if want.local else found.public_key
        if op == "==":
            return have == want.key
        if op == "!=":
            return have != want.key
        if op == "~=":
            series = Version(version)
            series.release = series.release[:-1]
            series.pre = series.post = series.dev = None
            return found.public_key >= want.key and Specifier._prefix(found, series)
        if op == "<=":
            return found.public_key <= want.key
        if op == ">=":
            return found.public_key >= want.key
        if op == "<":
            # PEP 440: <2 does not mean 2.0rc1.
            if not want.is_pre and found.is_pre and found.epoch == want.epoch and (
                    _trim(found.release) == _trim(want.release)):
                return False
            return found.public_key < want.key
        # > : >1.0 means neither 1.0.post1 nor 1.0+local.
        if want.post is None and found.post is not None and (
                found.epoch == want.epoch and _trim(found.release) == _trim(want.release)
                and found.pre == want.pre):
            return False
        return found.public_key > want.key

    @staticmethod
    def _prefix(found: Version, prefix: Version) -> bool:
        n = len(prefix.release)
        padded = found.release + (0,) * max(0, n - len(found.release))
        return found.epoch == prefix.epoch and padded[:n] == prefix.release


def _trim(release: tuple[int, ...]) -> tuple[int, ...]:
    while len(release) > 1 and release[-1] == 0:
        release = release[:-1]
    return release


def make_spec(name: str, version: str, mode: str) -> tuple[str, str]:
    """(requirement, note) asking for `name` as --versions MODE wants it."""
    if mode == "latest" or not version:
        return name, ""
    parsed = Version(version)
    note = f"local label +{parsed.local} dropped" if parsed.local else ""
    base = parsed.base
    if mode == "exact":
        return f"{name}=={base}", note
    if mode == "compatible":
        if len(parsed.release) > 1:
            return f"{name}~={base}", note
        epoch = f"{parsed.epoch}!" if parsed.epoch else ""
        return f"{name}>={base},<{epoch}{parsed.release[0] + 1}", note
    return f"{name}>={base}", note


_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_REQ_RE = re.compile(
    rf"\s*(?P<name>{_NAME})\s*(?:\[(?P<extras>[^\]]*)\])?\s*"
    r"(?:@\s*(?P<url>[^;\s]+)|\(?(?P<spec>[^;()]*)\)?)\s*(?:;(?P<marker>.*))?", re.S)


class Req:
    """One PEP 508 requirement. Raises ValueError for anything that is not one."""

    __slots__ = ("name", "norm", "extras", "spec", "url", "marker")

    def __init__(self, text: str):
        m = _REQ_RE.fullmatch(text)
        if m is None:
            raise ValueError(f"not a requirement: {text!r}")
        self.name = m["name"]
        self.norm = normalize_name(self.name)
        extras = [e.strip() for e in (m["extras"] or "").split(",") if e.strip()]
        if not all(valid_name(e) for e in extras):
            raise ValueError(f"invalid extra in {text!r}")
        self.extras = frozenset(normalize_name(e) for e in extras)
        self.url = m["url"] or ""
        self.spec = Specifier(m["spec"] or "")
        self.marker = (m["marker"] or "").strip()

    def applies(self, env: dict[str, str], extra: str = "") -> bool:
        if not self.marker:
            return True
        try:
            return marker_holds(self.marker, {**env, "extra": extra})
        except ValueError:
            # Not understood: assume it is needed, unless it is an extra's.
            return "extra" not in self.marker

    def __str__(self) -> str:
        extras = f"[{','.join(sorted(self.extras))}]" if self.extras else ""
        return f"{self.name}{extras}{self.spec}"


def parse_requires(lines) -> list[Req]:
    reqs = []
    for line in lines or []:
        try:
            reqs.append(Req(str(line)))
        except ValueError:
            continue
    return reqs


_MARKER_TOKEN = re.compile(
    r"\s*(?:(\(|\))|(not\s+in\b|in\b|and\b|or\b|===|~=|==|!=|<=|>=|<|>)"
    r"|(\"[^\"]*\"|'[^']*')|([A-Za-z_][A-Za-z0-9_.]*))")


MARKER_VARIABLES = """implementation_name implementation_version os_name platform_machine
    platform_release platform_system platform_version python_full_version
    platform_python_implementation python_version sys_platform""".split()


def marker_holds(text: str, env: dict[str, str]) -> bool:
    """Evaluate a PEP 508 environment marker. ValueError if it is malformed."""
    tokens: list[tuple[str, str]] = []
    pos = 0
    text = text.strip()
    while pos < len(text):
        m = _MARKER_TOKEN.match(text, pos)
        if m is None:
            raise ValueError(f"bad marker: {text!r}")
        pos = m.end()
        paren, op, string, word = m.groups()
        if paren:
            tokens.append(("paren", paren))
        elif op:
            tokens.append(("op", re.sub(r"\s+", " ", op)))
        elif string:
            tokens.append(("value", string[1:-1]))
        elif word in env:
            tokens.append(("extra" if word == "extra" else "value", env[word]))
        else:
            raise ValueError(f"unknown marker variable: {word}")
    tokens.append(("end", ""))
    at = 0

    def take() -> tuple[str, str]:
        nonlocal at
        at += 1
        return tokens[at - 1]

    def either() -> bool:
        result = both()
        while tokens[at] == ("op", "or"):
            take()
            result = both() or result       # both() first: it consumes tokens
        return result

    def both() -> bool:
        result = single()
        while tokens[at] == ("op", "and"):
            take()
            result = single() and result
        return result

    def single() -> bool:
        kind, value = take()
        if (kind, value) == ("paren", "("):
            result = either()
            if take() != ("paren", ")"):
                raise ValueError(f"unbalanced marker: {text!r}")
            return result
        op_kind, op = take()
        other_kind, other = take()
        if (op_kind != "op" or op in ("and", "or")
                or kind not in ("value", "extra") or other_kind not in ("value", "extra")):
            raise ValueError(f"bad marker: {text!r}")
        if "extra" in (kind, other_kind):
            value, other = normalize_name(value), normalize_name(other)
        return _marker_compare(value, op, other)

    result = either()
    if tokens[at][0] != "end":
        raise ValueError(f"bad marker: {text!r}")
    return result


def _marker_compare(value: str, op: str, other: str) -> bool:
    if op in ("in", "not in"):
        return (value in other) == (op == "in")
    try:
        # As PEP 508 has it: a version comparison where both sides allow one.
        spec = Specifier(op + other)
        Version(value)
        return spec.contains(value)
    except ValueError:
        pass
    compare = {"==": value == other, "===": value == other, "!=": value != other,
               "<": value < other, "<=": value <= other,
               ">": value > other, ">=": value >= other}
    if op not in compare:
        raise ValueError(f"cannot compare {value!r} {op} {other!r}")
    return compare[op]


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


# What would make a child run other code, or read another interpreter's modules.
PYTHON_VARS = ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "VIRTUAL_ENV",
               "__PYVENV_LAUNCHER__")

# pip settings that would send an install somewhere else or change what it
# installs. Index settings are not among them: they are how a private index
# works, and they reach pip untouched.
PIP_OVERRIDES = frozenset("""
    target prefix root user python dry-run report no-deps only-binary no-binary
    prefer-binary ignore-installed force-reinstall upgrade upgrade-strategy
    requirement constraint editable pre break-system-packages require-virtualenv
    quiet verbose platform python-version implementation abi log require-hashes
    all-releases only-final only-deps group requirements-from-script dest wheel-dir
    ignore-requires-python
""".split())


def child_env() -> dict[str, str]:
    """Environment for every child of a run."""
    dropped = {f"PIP_{name.upper().replace('-', '_')}" for name in PIP_OVERRIDES}
    env = {name: value for name, value in os.environ.items()
           if name not in dropped and name not in PYTHON_VARS}
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    # pip must never stop to ask a question: there is nothing on stdin to
    # answer with, and a prompt would hang until the timeout fired.
    env["PIP_NO_INPUT"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONSAFEPATH"] = "1"
    # Reading an interpreter must not leave .pyc files behind in it.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def offline_env(env: dict[str, str]) -> dict[str, str]:
    """`env` without any pip setting at all. The installs come from local files
    and say everything on the command line, so nothing else may have a say."""
    env = {name: value for name, value in env.items()
           if not name.startswith("PIP_") or name == "PIP_CACHE_DIR"}
    env.update(PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1",
               PIP_NO_INPUT="1", PIP_NO_INDEX="1")
    return env


class Ctx:
    """Everything the worker functions need: UI, parsed args, env, scratch space."""

    def __init__(self, ui: UI, args: argparse.Namespace, work: Path):
        self.ui = ui
        self.args = args
        self.env = child_env()
        self.work = work
        # What a child that is killed leaves behind goes when the run does.
        self.env["TMPDIR"] = tempfile.mkdtemp(prefix="tmp.", dir=work)
        self.read_only = bool(args.check_only or args.json or args.dry_run
                              or args.export is not None)
        self.finishing = False      # interrupted, but there are things to see to

    @property
    def stopped(self) -> bool:
        return _stopping.is_set() and not self.finishing

    def new_dir(self, name: str) -> Path:
        return Path(tempfile.mkdtemp(prefix=f"{name}.", dir=self.work))

    def new_file(self, name: str, text: str = "") -> Path:
        """A private file: mkstemp means it is 0600 from the first byte."""
        fd, path = tempfile.mkstemp(prefix=f"{name}.", dir=self.work)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        return Path(path)


# Every running child, so a signal can stop them all. Each one leads its own
# process group: a timed-out or interrupted install must not leave a compiler
# behind, still writing to the directory the run is about to remove.
_children: dict[subprocess.Popen, bool] = {}    # child -> whether it may finish
_children_lock = threading.RLock()  # re-entrant: the signal handler takes it too
_stopping = threading.Event()
_terminated = threading.Event()     # stopped by something less patient than Ctrl-C
KILL_GRACE = 5.0            # seconds between SIGTERM and SIGKILL
PATIENCE = 120.0            # seconds a pip that is changing the target gets to finish
PATIENCE_TERM = 10.0        # the same after SIGTERM: launchd kills what outlives it by 20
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


def _kill_children(procs: list[subprocess.Popen]) -> None:
    with _children_lock:
        procs = [proc for proc in procs if proc in _children]
    for proc in procs:
        _signal_group(proc, signal.SIGKILL)


def stop_children(everything: bool = False) -> None:
    """Stop the running children and refuse to start more. One that may finish
    is left alone, unless `everything` is to stop."""
    with _children_lock:
        _stopping.set()
        procs = [proc for proc, patient in _children.items() if everything or not patient]
    for proc in procs:
        _signal_group(proc, signal.SIGTERM)
    if procs:
        # Worker threads are blocked on these; the interpreter cannot exit
        # until they return, so a child ignoring SIGTERM must not be allowed
        # to hold the whole run open.
        timer = threading.Timer(KILL_GRACE, _kill_children, (procs,))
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
                echo(redact(text))
    except (OSError, ValueError):
        pass


def _join_readers(readers: list[threading.Thread]) -> None:
    """Wait for output to drain. A daemon the child left running can hold a pipe
    open indefinitely, and that must not stall the run."""
    deadline = time.monotonic() + READER_GRACE
    for reader in readers:
        reader.join(timeout=max(0.0, deadline - time.monotonic()))


def run(ctx: Ctx, cmd: list[str], *, timeout: float | None = None,
        stream: bool = False, env: dict[str, str] | None = None,
        patient: bool = False) -> Res:
    """Run a command, audit it, and return its result. Never exits the process.

    stdin is /dev/null and there is no controlling terminal: a build backend or
    index that decides to ask a question fails fast instead of hanging until
    the timeout. The working directory is a new, empty, private one: Python
    would otherwise import a json.py that happened to be in it.

    `patient` is for a pip that is changing something. No signal makes it stop
    between two packages: it would leave one half installed, or gone. So it gets
    to finish, unless a second signal says that it must not.
    """
    try:
        cwd = tempfile.mkdtemp(prefix="cwd.", dir=ctx.work)
    except OSError as exc:
        audit(cmd, RC_NOT_FOUND, f"(no working directory: {exc})")
        return Res(RC_NOT_FOUND, "", f"no working directory: {exc}")
    try:
        return _run(ctx, cmd, cwd, timeout, stream, env or ctx.env, patient)
    finally:
        shutil.rmtree(cwd, ignore_errors=True)


def _run(ctx: Ctx, cmd: list[str], cwd: str, timeout: float | None, stream: bool,
         env: dict[str, str], patient: bool) -> Res:
    started = time.monotonic()
    try:
        with _children_lock:
            if ctx.stopped:
                audit(cmd, EXIT_INTERRUPT, "(not started: interrupted)")
                return Res(EXIT_INTERRUPT, "", "interrupted")
            # Its own session, so the whole process tree can be signalled.
            proc = subprocess.Popen(cmd, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    bufsize=0, start_new_session=True)
            _children[proc] = patient
    except FileNotFoundError:
        audit(cmd, RC_NOT_FOUND, "(executable not found)")
        return Res(RC_NOT_FOUND, "", f"executable not found: {cmd[0]}")
    except PermissionError as exc:
        audit(cmd, RC_NOT_FOUND, "(permission denied)")
        return Res(RC_NOT_FOUND, "", f"permission denied: {exc}")
    except (OSError, ValueError) as exc:
        audit(cmd, RC_NOT_FOUND, f"(could not start: {exc})")
        return Res(RC_NOT_FOUND, "", f"could not start {cmd[0]}: {exc}")

    # Captured even when streaming, so a failure under --verbose still has a reason.
    echo = ctx.ui.passthrough if stream else None
    out: list[str] = []
    err: list[str] = []
    readers = [threading.Thread(target=_pump, args=(pipe, sink, echo), daemon=True)
               for pipe, sink in ((proc.stdout, out), (proc.stderr, err))]
    try:
        for reader in readers:
            reader.start()
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            stop_group(proc)
        finally:
            audit(cmd, RC_TIMEOUT, f"(timed out after {timeout}s)")
        _join_readers(readers)
        return Res(RC_TIMEOUT, "".join(out), f"timed out after {timeout}s",
                   time.monotonic() - started)
    except BaseException:
        try:
            if patient:
                let_finish(ctx, proc)
            else:
                stop_group(proc)
        finally:
            finished = patient and proc.poll() is not None and proc.returncode >= 0
            audit(cmd, proc.returncode if finished else EXIT_INTERRUPT,
                  "(interrupted, but it finished)" if finished else "(interrupted)")
        raise
    finally:
        with _children_lock:
            _children.pop(proc, None)

    secs = time.monotonic() - started
    audit(cmd, rc, f"({secs:.1f}s)")
    _join_readers(readers)
    return Res(rc, "".join(out), "".join(err), secs)


def let_finish(ctx: Ctx, proc: subprocess.Popen) -> None:
    """Wait for a child that should not be cut short. A second signal stops it."""
    limit = PATIENCE_TERM if _terminated.is_set() else PATIENCE
    try:
        ctx.ui.warn(f"Interrupted: letting pip finish (for at most {limit:.0f}s), so that the "
                    "target is not left half changed. Interrupt again to stop it now.")
    finally:
        try:
            proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            stop_group(proc)


def pause(seconds: float) -> None:
    """Sleep, unless the run is being stopped."""
    _stopping.wait(seconds)


def parallel(fn, items, jobs: int, on_done=None) -> list:
    """Call fn(item) for every item, `jobs` at a time. Results in order. The
    first exception stops what has not started yet, and is raised."""
    items = list(items)
    if not items:
        return []
    pool = ThreadPoolExecutor(max_workers=max(1, min(jobs, len(items))),
                              thread_name_prefix="plm")
    try:
        futures = [pool.submit(fn, item) for item in items]
        for future in as_completed(futures):
            result = future.result()
            if on_done is not None:
                on_done(result)
        return [future.result() for future in futures]
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


# --------------------------------------------------------------------------
# Interpreters
# --------------------------------------------------------------------------

def python_tag(version: str, free_threaded: bool, implementation: str) -> str:
    text = version + ("t" if free_threaded else "")
    return text if implementation == "cpython" else f"{implementation} {text}"


class Interp:
    """One Python interpreter and what there is to know before touching it."""

    def __init__(self, path: str, data: dict):
        self.path = path
        self.version = str(data["version"])         # "3.14.2"
        self.venv = bool(data["venv"])
        self.system_site = bool(data["system_site"])    # a venv that sees its base
        self.managed = str(data["managed"])         # PEP 668 marker path, or ""
        self.pip = str(data["pip"])                 # pip's version, or ""
        self.pip_dir = str(data["pip_dir"])         # where that pip is
        self.packages = int(data["packages"])
        self.prefix = str(data["prefix"])
        self.base = str(data["base"])               # the python a venv came from
        self.purelib = str(data["purelib"])
        self.platlib = str(data["platlib"])
        self.user_site = str(data["user_site"])     # "" when it is not in use
        self.user_dir = str(data["user_dir"])       # where --user would install
        self.free_threaded = bool(data["free_threaded"])
        self.implementation = str(data["implementation"])
        self.ref = path                             # what --from / --to needs for it

    @property
    def tag(self) -> str:
        """'3.15.0', '3.15.0t' for a free-threaded build, 'pypy 3.10.14'"""
        return python_tag(self.version, self.free_threaded, self.implementation)

    @property
    def minor(self) -> str:
        return self.version.rpartition(".")[0]

    @property
    def short(self) -> str:
        """Major and minor, as in 'for Python 3.15'."""
        return python_tag(self.minor, self.free_threaded, self.implementation)

    @property
    def label(self) -> str:
        return f"Python {self.tag}"

    @property
    def size(self) -> str:
        return plural(self.packages, "package")

    @property
    def kind(self) -> str:
        return "venv" if self.venv else "global"

    @property
    def site_dirs(self) -> list[str]:
        return list(dict.fromkeys(d for d in (self.purelib, self.platlib) if d))


# Run as `python -I -B -c`, so it has to work on 3.8, and stay on one line to
# fit in one AUDIT line. -I hides the user site, so that is added back by hand,
# and first, which is where pip run without -I has it.
PROBE_SCRIPT = "; ".join((
    "import glob, importlib.metadata, json, os, re, site, sys, sysconfig",
    "venv = sys.prefix != sys.base_prefix",
    "cfg = os.path.join(sys.prefix, 'pyvenv.cfg')",
    "text = open(cfg, errors='replace').read() if venv and os.path.isfile(cfg) else ''",
    "shared = bool(re.search(r'(?im)^\\s*include-system-site-packages\\s*=\\s*true', text))",
    "home = site.getusersitepackages() or ''",
    "user = home if (shared or not venv) and not os.environ.get('PYTHONNOUSERSITE') else ''",
    "path = ([user] if user else []) + [p for p in sys.path if p]",
    "marker = os.path.join(sysconfig.get_path('stdlib') or '', 'EXTERNALLY-MANAGED')",
    "pips = [(str(d.version), str(d.locate_file('pip')))"
    " for d in importlib.metadata.distributions(name='pip', path=path)]",
    "names = {re.sub('[-_.]+', '-', os.path.splitext(os.path.basename(i))[0].split('-')[0]).lower()"
    " for d in path for k in ('dist', 'egg')"
    " for i in glob.glob(os.path.join(glob.escape(d), '[A-Za-z0-9]*.' + k + '-info'))}",
    "print(json.dumps({'version': '%d.%d.%d' % sys.version_info[:3], 'venv': venv,"
    " 'system_site': shared, 'managed': marker if not venv and os.path.exists(marker) else '',"
    " 'pip': pips[0][0] if pips else '', 'pip_dir': pips[0][1] if pips else '',"
    " 'packages': len(names), 'prefix': sys.prefix,"
    " 'base': getattr(sys, '_base_executable', '') or '',"
    " 'purelib': sysconfig.get_path('purelib') or '',"
    " 'platlib': sysconfig.get_path('platlib') or '', 'user_site': user, 'user_dir': home,"
    " 'free_threaded': bool(sysconfig.get_config_var('Py_GIL_DISABLED')),"
    " 'implementation': sys.implementation.name}))",
))


def last_json(res: Res):
    """The JSON a script printed last. A sitecustomize can print things first."""
    if not res.ok:
        raise ValueError(res.message)
    lines = [line for line in res.out.split("\n") if line.strip()]
    if not lines:
        raise ValueError("no output")
    return json.loads(lines[-1])


def isolated(python: str, script: str, *args: str) -> list[str]:
    """A command running `script`: -I, or a json.py in a module path set by the
    environment would be run; -B, so that nothing is written."""
    return [python, "-I", "-B", "-c", script, *args]


def probe_python(ctx: Ctx, path: str) -> Interp | None:
    """Ask the interpreter at `path` about itself. None if it is not a working Python."""
    res = run(ctx, isolated(path, PROBE_SCRIPT), timeout=PROBE_TIMEOUT)
    try:
        data = last_json(res)
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", data["version"]):
            return None
        return Interp(path, data)
    except (ValueError, KeyError, TypeError):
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
    found = [i for i in parallel(lambda path: probe_python(ctx, path),
                                 interpreter_paths(), 8) if i]
    found.sort(key=lambda i: version_key(i.version), reverse=True)
    for interp in found:
        if pick_python(found, interp.short) is interp:
            interp.ref = interp.short
    return found


VERSION_REF = re.compile(r"[0-9]+\.[0-9]+(\.[0-9]+)?t?")


def pick_python(found: list[Interp], version: str) -> Interp | None:
    """The interpreter a version such as 3.14 means: one pip may install into
    if any, and a regular build before a free-threaded one ("3.14t" asks for that)."""
    if not VERSION_REF.fullmatch(version):
        return None
    want = version_key(version.rstrip("t"))
    matches = [i for i in found if version_key(i.version)[:len(want)] == want
               and (i.free_threaded or not version.endswith("t"))]
    return min(matches, key=lambda i: (i.free_threaded, bool(i.managed)), default=None)


def resolve_python(ctx: Ctx, ref: str, flag: str) -> Interp:
    """Turn the value of --from or --to into an interpreter, or say why it cannot be one."""
    if VERSION_REF.fullmatch(ref):
        found = discover_pythons(ctx)
        interp = pick_python(found, ref)
        if interp is None:
            have = ", ".join(i.tag for i in found) or "none"
            raise Fatal(f"{flag}: no Python {ref} found (available: {have})")
        return interp
    # Never resolved through symlinks: a venv's python is one, and following
    # it would silently mean the interpreter the venv was made from.
    path = os.path.abspath(os.path.expanduser(ref))
    if os.path.isdir(path):
        folder = os.path.join(path, "bin")
        path = os.path.join(folder, "python")
        if not os.path.exists(path) and os.path.exists(os.path.join(folder, "python3")):
            path = os.path.join(folder, "python3")
    if not ref or not os.path.isfile(path):
        raise Fatal(f"{flag}: no interpreter at {path if ref else repr(ref)}")
    if not os.access(path, os.X_OK):
        raise Fatal(f"{flag}: not executable: {path}")
    interp = probe_python(ctx, path)
    if interp is None:
        raise Fatal(f"{flag}: not a working Python: {path}")
    return interp


def same_python(one: Interp, other: Interp) -> bool:
    """Whether both are the same environment. A venv's python is a symlink to
    its base, so for a venv only where it installs counts."""
    if one.path == other.path:
        return True
    if one.venv or other.venv:
        return one.venv and other.venv and (
            os.path.realpath(one.prefix) == os.path.realpath(other.prefix))
    return (os.path.realpath(one.path) == os.path.realpath(other.path)
            or bool(one.purelib) and one.purelib == other.purelib)


def in_virtualenv() -> bool:
    return sys.prefix != sys.base_prefix


def find_uv() -> str | None:
    found = shutil.which("uv")
    return str(Path(found).resolve()) if found else None


def show_pythons(ctx: Ctx) -> int:
    ui, found = ctx.ui, discover_pythons(ctx)
    here = probe_python(ctx, sys.executable)
    if here is not None and not any(same_python(i, here) for i in found):
        found.insert(0, here)
    rows = []
    for interp in found:
        notes = []
        if here is not None and same_python(interp, here):
            notes.append(ui.c("current", GREEN))
        if interp.venv:
            notes.append("venv")
        if interp.managed:
            notes.append(ui.c("externally managed", YELLOW))
        if not interp.pip:
            notes.append(ui.c("no pip", YELLOW))
        rows.append([ui.c(interp.tag, BOLD), str(interp.packages), ", ".join(notes),
                     ui.c(interp.path, GREY)])
    ui.blank()
    ui.step("search", f"{len(rows)} Python interpreter(s)", BLUE)
    ui.table(["Version", "Packages", "Status", "Path"], rows, aligns="<><<")
    ui.note("copy packages between two with: --from VERSION --to VERSION (or their paths)")
    return EXIT_OK


# --------------------------------------------------------------------------
# What an interpreter has installed
# --------------------------------------------------------------------------

# Like PROBE_SCRIPT this runs on 3.8 and only reads. Requirements are sent back
# as text with the marker variables, and evaluated here: the source need not
# have pip, and `packaging` need not be importable there.
INVENTORY_SCRIPT = one_line('''
import importlib.metadata as md, json, os, platform, site, sys, sysconfig
user = json.loads(sys.argv[1])
path = [p for p in sys.path if p]
if user:
    lib = sysconfig.get_path("purelib")
    path.insert(path.index(lib) if lib in path else len(path), user)
sites = {os.path.realpath(p) for p in path if os.path.basename(p) in ("site-packages", "dist-packages")}
found, damaged = [], []
def read(dist, name):
    try:
        return dist.read_text(name)
    except Exception:
        return None
for dist in md.distributions(path=path):
    where = str(getattr(dist, "_path", ""))
    try:
        meta = dist.metadata
        name, version = meta["Name"], meta["Version"]
        if not name or not version or os.path.basename(where).startswith("~"):
            raise ValueError("no name or version")
        try:
            url = json.loads(read(dist, "direct_url.json") or "null")
        except ValueError:
            url = None
        parent = os.path.dirname(where)
        found.append({
            "name": str(name), "version": str(version),
            "requested": read(dist, "REQUESTED") is not None,
            "installer": (read(dist, "INSTALLER") or "").strip(),
            "url": url if isinstance(url, dict) else None,
            "develop": parent if where.endswith(".egg-info") and os.path.realpath(parent) not in sites else "",
            "requires": [str(r) for r in dist.requires or []],
        })
    except Exception as exc:
        damaged.append([os.path.basename(where) or "?", "%s: %s" % (type(exc).__name__, exc)])
v = sys.implementation.version
print("\\n" + json.dumps({"found": found, "damaged": damaged, "env": {
    "implementation_name": sys.implementation.name,
    "implementation_version": "%d.%d.%d" % v[:3],
    "os_name": os.name,
    "platform_machine": platform.machine(),
    "platform_release": platform.release(),
    "platform_system": platform.system(),
    "platform_version": platform.version(),
    "python_full_version": platform.python_version(),
    "platform_python_implementation": platform.python_implementation(),
    "python_version": "%d.%d" % sys.version_info[:2],
    "sys_platform": sys.platform,
}}))
''')


class Dist:
    """One installed distribution, or one line of a --from-file."""

    __slots__ = ("name", "norm", "version", "requested", "installer", "editable",
                 "url", "requires")

    def __init__(self, name: str, version: str = "", *, requested: bool = True,
                 installer: str = "", editable: str = "", url: dict | None = None,
                 requires: list[Req] | None = None):
        self.name = name
        self.norm = normalize_name(name)
        self.version = version
        self.requested = requested
        self.installer = installer
        self.editable = editable            # path of the project, for an editable
        self.url = url                      # direct_url.json, for a VCS or URL install
        self.requires = requires or []


class Inventory:
    """Everything one interpreter has, by normalized name."""

    def __init__(self):
        self.dists: dict[str, Dist] = {}
        self.damaged: list[tuple[str, str]] = []
        self.invalid: list[tuple[str, str]] = []    # names and versions not to be used
        self.env: dict[str, str] = {}

    def versions(self) -> dict[str, str]:
        return {norm: dist.version for norm, dist in self.dists.items()}


def file_url_path(url: str) -> str:
    """The path of a file:// URL, or ""."""
    parts = urlsplit(url)
    if parts.scheme != "file" or parts.netloc not in ("", "localhost"):
        return ""
    return unquote(parts.path)


def take_inventory(ctx: Ctx, interp: Interp) -> Inventory:
    """Read what `interp` has installed. Raises Fatal if it cannot be read."""
    cmd = isolated(interp.path, INVENTORY_SCRIPT, json.dumps(interp.user_site))
    res = run(ctx, cmd, timeout=QUERY_TIMEOUT)
    inv = Inventory()
    try:
        data = last_json(res)
        inv.env = {str(k): str(v) for k, v in data["env"].items()}
        inv.damaged = [(clean(str(n)), clean(str(e))) for n, e in data["damaged"]]
        entries = [item for item in data["found"] if isinstance(item, dict)]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Fatal(f"could not read the packages of {interp.path}: "
                    f"{first_error_line(str(exc))}")
    for item in entries:
        name, version = str(item.get("name", "")), str(item.get("version", ""))
        if not valid_name(name):
            inv.invalid.append((clean(repr(name)), "invalid package name"))
            continue
        if normalize_name(name) in inv.dists:
            continue                        # the first copy on sys.path is the one in use
        url = item.get("url") if isinstance(item.get("url"), dict) else None
        editable = str(item.get("develop") or "")
        if url and isinstance(url.get("dir_info"), dict) and url["dir_info"].get("editable"):
            editable = file_url_path(str(url.get("url", ""))) or "?"
        if CONTROL_RE.search(editable):
            editable = "?"
        inv.dists[normalize_name(name)] = Dist(
            name, clean(version), requested=bool(item.get("requested")),
            installer=str(item.get("installer", "")), editable=editable,
            url=None if editable else url, requires=parse_requires(item.get("requires")))
    return inv


def read_requirements(path: Path) -> tuple[Inventory, list[tuple[str, str]]]:
    """The packages a requirements or freeze file names. (inventory, skipped lines)"""
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise Fatal(f"--from-file: cannot read {path}: {exc.strerror or exc}")
    inv = Inventory()
    skipped: list[tuple[str, str]] = []
    for raw in text.replace("\\\r\n", " ").replace("\\\n", " ").splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        if not line:
            continue
        shown = clip(clean(line), 80)
        if line.startswith("-"):
            skipped.append((shown, "a pip option, not a package"))
        elif "--hash" in line:
            skipped.append((shown, "has hashes"))
        elif "://" in line or "@" in line or line.startswith((".", "/")):
            skipped.append((shown, "a URL or path"))
        elif ";" in line:
            skipped.append((shown, "has an environment marker"))
        else:
            m = re.fullmatch(rf"({_NAME})\s*(?:==\s*(\S+))?", line)
            if m is None:
                skipped.append((shown, "not a `name` or `name==version` line"))
            elif m[2] and parse_version(m[2]) is None:
                skipped.append((shown, "not a PEP 440 version"))
            else:
                norm = normalize_name(m[1])
                if norm in inv.dists:
                    skipped.append((shown, "listed more than once; the first line counts"))
                else:
                    inv.dists[norm] = Dist(m[1], m[2] or "")
    return inv, skipped


def read_constraints(path: str) -> list[str]:
    """The lines of a constraints file. ValueError for one that is more than a
    package and its versions: a URL or an option could make pip run code, or
    look elsewhere."""
    lines = []
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    for number, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        if not line:
            continue
        try:
            req = Req(line)
            if req.url or req.extras or re.search(r"(^|\s)-|[$\\]", line):
                raise ValueError
            if req.marker:
                marker_holds(req.marker, dict.fromkeys(MARKER_VARIABLES, "0"))
        except ValueError:
            raise ValueError(f"line {number} is not a package with versions, as in "
                             f"'name<2': {clip(clean(line), 80)}") from None
        lines.append(f"{req}; {req.marker}" if req.marker else str(req))
    return lines


# --------------------------------------------------------------------------
# The dependency graph
# --------------------------------------------------------------------------

def needs(requires: list[Req], extras, env: dict[str, str]) -> list[Req]:
    """The requirements in effect on `env` when `extras` are asked for."""
    return [req for req in requires
            if req.applies(env) or any(req.applies(env, extra) for extra in extras)]


class Graph:
    """Who needs whom, following markers and the extras that are asked for."""

    def __init__(self, requires: dict[str, list[Req]], env: dict[str, str]):
        self.requires = requires
        self.env = env

    def closure(self, roots: dict[str, frozenset] | set[str]) -> dict[str, set[str]]:
        """Every package reachable from `roots`, with the extras asked of it."""
        extras_of = roots if isinstance(roots, dict) else {name: frozenset() for name in roots}
        seen: dict[str, set[str]] = {}
        todo = list(extras_of.items())
        while todo:
            name, extras = todo.pop()
            if name not in self.requires:
                continue
            if name in seen and set(extras) <= seen[name]:
                continue
            seen.setdefault(name, set()).update(extras)
            for req in needs(self.requires[name], seen[name], self.env):
                todo.append((req.norm, req.extras))
        return seen

    def needed_by(self) -> dict[str, set[str]]:
        """name -> the packages that require it."""
        asked = self.closure({name: frozenset() for name in self.requires})
        users: dict[str, set[str]] = {name: set() for name in self.requires}
        for name, extras in asked.items():
            for req in needs(self.requires[name], extras, self.env):
                if req.norm in users and req.norm != name:
                    users[req.norm].add(name)
        return users


def find_roots(inv: Inventory) -> set[str]:
    """Packages that no other non-editable package needs, plus any that only a
    dependency cycle leads to: every package is reachable from the result."""
    plain = {norm: dist.requires for norm, dist in inv.dists.items() if not dist.editable}
    graph = Graph(plain, inv.env)
    users = graph.needed_by()
    roots = {norm for norm in inv.dists if not users.get(norm)}
    reached = graph.closure({norm for norm in roots if norm in plain})
    return roots | (set(plain) - set(reached))


# --------------------------------------------------------------------------
# pip
# --------------------------------------------------------------------------

NETWORK_RE = re.compile(
    r"retrying \(retry\(|newconnectionerror|failed to establish a new connection"
    r"|max retries exceeded|connection (?:error|reset|aborted|refused|broken)"
    r"|temporary failure in name resolution|name or service not known"
    r"|nodename nor servname|network is (?:unreachable|down)|no route to host"
    r"|read ?timed? ?out|connect ?timeout|proxyerror|sslerror|certificate verify failed"
    r"|remotedisconnected|protocolerror|incompleteread|incomplete-download"
    r"|too many \d+ error responses|\b(?:429|5\d\d) (?:client|server) error"
    r"|http error (?:429|5\d\d)", re.I)

NOT_FOUND_RE = re.compile(
    r"Could not find a version that satisfies the requirement (?P<req>.+?)"
    r"(?: \(from (?!versions:)(?P<parent>[^()]+)\))? \(from versions: (?P<have>.*)\)")
NO_MATCH_RE = re.compile(r"No matching distribution found for (?P<req>[^\n]+)")
# What find_url() and read_report() say, and where they get it from.
FROM_URL_RE = re.compile(r"ERROR: (?P<req>\S+) comes from a URL(?: \(needed by (?P<parent>\S+)\))?")
COLLECTING_RE = re.compile(
    r"^ *(?:Collecting|Processing|Obtaining) (?P<req>\S+?)(?: ?@ ?(?P<url>\S+))?"
    r"(?: \(from (?P<parent>[^()\s]+)[^()]*\))?\s*$", re.M)
OTHER_PYTHON_RE = re.compile(
    r"Package '(?P<name>[^']+)' requires a different Python: (?P<have>\S+) not in '(?P<want>[^']*)'")
IGNORED_PYTHON_RE = re.compile(
    r"Ignored the following versions that require a different python version: (?P<what>[^\n]+)", re.I)
CONFLICT_RE = re.compile(r"Cannot install (?P<names>.+?) because these package versions "
                         r"have conflicting dependencies")
CAUSE_RE = re.compile(r"^\s{4}(?P<cause>(?:\S+ \S+ depends on|The user requested) .+)$", re.M)
REFUSED_RE = re.compile(r"Could not fetch URL (?P<url>\S+): (?P<why>(?:401|403)[^\n]*)")


def first_error_line(text: str) -> str:
    """Pull the most useful single line out of a pip traceback-ish blob."""
    lines = [clean(line).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    for line in lines:
        if line.startswith("ERROR: ") and not line.startswith((
                "ERROR: Failed to build", "ERROR: Failed building", "ERROR: ResolutionImpossible")):
            return line[len("ERROR: "):]
    for line in reversed(lines):
        if line.lower().startswith("error:"):
            return line[len("error:"):].strip()
    return lines[-1] if lines else "unknown error"


# Lines of a build log that say what went wrong, best first: the compiler's or
# the backend's own words, not pip's account of them.
BUILD_ERROR_RES = [re.compile(p) for p in (
    r"(?i)fatal error:", r"^error\[E\d+\]", r"^\S+:\d+(?::\d+)?: error:",
    r"^[\w.]*(?:Error|Exception|Exit): \S",
    r"(?i)\berror: (?!subprocess-exited|metadata-generation|legacy-install|failed-wheel-build"
    r"|failed to build|failed building|command )\S",
    r"(?i)not found|no such file|cannot find|unable to (?:find|locate)",
)]


def build_error_line(text: str) -> str:
    """The first line of a build log that is a real error."""
    lines = [re.sub(r"^[\s|│╰─>×]+", "", clean(line)).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    for pattern in BUILD_ERROR_RES:
        for line in lines:
            if pattern.search(line) and "does not run successfully" not in line:
                return line
    return first_error_line(text)


def conflict_summary(text: str, notes: dict[str, dict[str, str]]) -> str:
    """pip's explanation of a conflict, on one line. `notes` says where the
    constraints that are not the user's own came from."""
    causes = []
    for m in CAUSE_RE.finditer(text):
        cause = clean(m["cause"]).strip()
        pinned = re.fullmatch(r"The user requested \(constraint\) (.+)", cause)
        if pinned:
            try:
                req = Req(pinned[1])
                known = notes.get(req.norm, {})
                cause = next((why for spec, why in reversed(known.items())
                              if set(spec.split(",")) & set(str(req.spec).split(","))), "")
            except ValueError:
                cause = ""
            cause = cause or f"the constraints ask for {pinned[1]}"
        cause = cause.replace("The user requested", "you asked for")
        if cause not in causes:
            causes.append(cause)
    return listing(causes, 4) if causes else first_error_line(text)


class Item:
    """One file that is to be installed."""

    __slots__ = ("name", "norm", "version", "url", "sha256", "filename", "requires",
                 "extras", "path")

    def __init__(self, name: str, version: str, url: str, sha256: str,
                 requires: list[Req], extras: frozenset):
        self.name = name
        self.norm = normalize_name(name)
        self.version = version
        self.url = url
        self.sha256 = sha256            # what the index says; "" if it says nothing
        self.filename = unquote(url.split("#")[0].split("?")[0].rsplit("/", 1)[-1])
        self.requires = requires
        self.extras = extras
        self.path: Path | None = None   # the verified local file, once there is one

    @property
    def pin(self) -> str:
        return f"{self.name}=={self.version}"


def read_report(path: Path) -> dict[str, Item]:
    """What a `pip install --dry-run --report` would install. ValueError if it
    is unreadable, or names something that must not be passed on to pip;
    LookupError if something in it does not come from the index."""
    data = json.loads(path.read_text(encoding="utf-8"))
    items: dict[str, Item] = {}
    try:
        for entry in data["install"]:
            meta, info = entry["metadata"], entry["download_info"]
            name, version = str(meta["name"]), str(meta["version"])
            if not valid_name(name) or parse_version(version) is None:
                raise ValueError(f"invalid name or version: {name!r} {version!r}")
            if entry.get("is_direct"):
                raise LookupError(f"{name} comes from a URL: {clean(str(info.get('url', '')))}")
            archive = info.get("archive_info") or {}
            sha = (archive.get("hashes") or {}).get("sha256", "")
            if not sha and str(archive.get("hash", "")).startswith("sha256="):
                sha = archive["hash"][len("sha256="):]
            if sha and not re.fullmatch(r"[0-9a-f]{64}", sha):
                raise ValueError(f"invalid hash for {name}")
            item = Item(name, version, str(info.get("url", "")), sha,
                        parse_requires(meta.get("requires_dist")),
                        frozenset(normalize_name(str(e))
                                  for e in entry.get("requested_extras") or ()))
            items[item.norm] = item
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"unexpected report: {exc!r}")
    return items


def wheel_parts(filename: str) -> tuple[str, Version] | None:
    """(normalized name, version) from a wheel's file name."""
    if not filename.endswith(".whl"):
        return None
    parts = filename[:-4].split("-")
    if len(parts) not in (5, 6) or not valid_name(parts[0]):
        return None
    version = parse_version(parts[1].replace("_", "-"))
    if version is None:
        # A local label keeps its underscores for dots: 1.0+cu_118
        version = parse_version(parts[1].replace("_", "."))
    return (normalize_name(parts[0]), version) if version else None


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


# pip builds what a requirement names by URL, whatever --dry-run and
# --only-binary say. To build something, or to run git, it has to start another
# process, so where no build was agreed to, pip runs in a Python that refuses
# to. The refusal is an OSError: what pip only asks out of curiosity (which
# rustc is there?) does without. keyring's command line may answer for pip.
# The pip of another interpreter is brought in the way `pip --python` does it,
# because a child of this one would not be bound by the refusal.
REFUSED_START = "PakLibMigrate refused to start"
GUARD_SCRIPT = one_line('''
import os, runpy, shutil, sys
keyring = shutil.which("keyring") or ""
live = []
def guard(event, args):
    if event == "paklibmigrate":
        live.append(event)
    if event not in ("subprocess.Popen", "os.system", "os.exec", "os.fork", "os.forkpty",
                     "os.posix_spawn", "os.spawn", "pty.spawn"):
        return
    argv = args[1] if event in ("subprocess.Popen", "os.posix_spawn") else args[:1]
    argv = [os.fsdecode(a) for a in argv] if isinstance(argv, (list, tuple)) else [str(argv)]
    if os.path.isabs(keyring) and argv[:2] == [keyring, "get"]:
        return
    what = argv[0] if argv else event
    if os.path.basename(what) not in ("rustc", "uname", "lsb_release"):
        os.write(2, ("\\n%s " + what + "\\n").encode(errors="replace"))
    raise PermissionError(13, "%s " + what)
sys.addaudithook(guard)
sys.audit("paklibmigrate")
if not live:
    sys.exit("ERROR: the guard against running code could not be installed")
runner = sys.argv[1]
sys.argv[:] = ["pip", *sys.argv[2:]]
if runner:
    runpy.run_path(runner, run_name="__main__")
else:
    runpy.run_module("pip", run_name="__main__", alter_sys=True)
''' % (REFUSED_START, REFUSED_START))


class Pip:
    """How pip is run: which pip, and on which interpreter."""

    def __init__(self, ctx: Ctx, target: Interp):
        self.ctx = ctx
        self.owner = target.path            # the interpreter whose pip this is
        self.runner = os.path.join(target.pip_dir, "__pip-runner__.py")
        self.env = ctx.env
        self.offline_env = offline_env(ctx.env)
        self.version = target.pip

    def cmd(self, python: str, *parts: str) -> list[str]:
        """`pip PARTS`, working on `python`."""
        aim = [] if python == self.owner else ["--python", python]
        return [self.owner, "-m", "pip", *aim, *parts]

    def run(self, python: str, *parts: str, timeout: float, stream: bool = False,
            offline: bool = False, patient: bool = False, guard: bool = False) -> Res:
        cmd, env = self.cmd(python, *parts), self.offline_env if offline else self.env
        if guard:
            cmd = [python, "-c", GUARD_SCRIPT, "" if python == self.owner else self.runner, *parts]
            # Or pip would start a Python to find out which macOS this is.
            env = {**env, "SYSTEM_VERSION_COMPAT": "0"}
        return run(self.ctx, cmd, timeout=timeout, stream=stream and self.ctx.args.verbose,
                   patient=patient, env=env)

    def versions(self) -> tuple[int, ...]:
        parsed = parse_version(self.version)
        return parsed.release if parsed else ()


def make_venv(ctx: Ctx, python: str, path: Path, *options: str) -> Res:
    return run(ctx, [python, "-I", "-m", "venv", *options, str(path)], timeout=QUERY_TIMEOUT)


def find_driver(ctx: Ctx, target: Interp) -> Pip:
    """The pip to use: the target's own if it is recent enough, otherwise one in
    a throwaway venv, aimed at the target with --python."""
    pip = Pip(ctx, target)
    minimum = MIN_PIP_MANAGED if target.managed else MIN_PIP
    if pip.versions() >= minimum:
        settle_pip_config(ctx, pip)
        return pip
    want = ".".join(map(str, minimum))
    log(f"Target pip is {target.pip or 'missing'}; making a driver venv for pip >= {want}")
    path = ctx.new_dir("driver") / "venv"
    res = make_venv(ctx, target.path, path)
    driver = probe_python(ctx, str(path / "bin" / "python")) if res.ok else None
    if driver is None or not driver.pip:
        uv = find_uv()
        if uv is not None:
            shutil.rmtree(path, ignore_errors=True)
            run(ctx, [uv, "venv", "--no-config", "--seed", "--python", target.path, str(path)],
                timeout=QUERY_TIMEOUT)
            driver = probe_python(ctx, str(path / "bin" / "python"))
    fix = (f"give the target a newer pip: {shlex.join([target.path, '-m', 'ensurepip', '--upgrade'])}"
           f" && {shlex.join([target.path, '-m', 'pip', 'install', '--upgrade', 'pip'])}")
    if driver is None or not driver.pip:
        raise Fatal(f"{target.label} has {'pip ' + target.pip if target.pip else 'no pip'}, and no "
                    f"venv with a newer one could be made: {first_error_line(res.message)}", fix)
    pip = Pip(ctx, driver)
    settle_pip_config(ctx, pip)
    if pip.versions() < minimum:
        # Only inside the throwaway venv; the target's pip stays what it is.
        env = pip.env
        res = pip.run(driver.path, "install", "--no-user", "--upgrade", "--only-binary", ":all:",
                      f"pip>={want}", timeout=ctx.args.timeout, stream=True, guard=True)
        driver = probe_python(ctx, driver.path) or driver
        pip = Pip(ctx, driver)
        pip.env = env
        if pip.versions() < minimum:
            raise Fatal(f"{target.label} needs pip {want} or newer to be migrated to, and one "
                        f"could not be installed in a throwaway venv: "
                        f"{first_error_line(res.message)}", fix)
    ctx.ui.note(f"the target's pip is {target.pip or 'missing'}; "
                f"using pip {pip.version} from a throwaway venv")
    return pip


def settle_pip_config(ctx: Ctx, pip: Pip) -> None:
    """Keep pip.conf from redirecting the install (target=, prefix=, no-deps=
    and the like), without losing the index settings that are in it."""
    res = run(ctx, [pip.owner, "-m", "pip", "config", "list"], timeout=60)
    settings: dict[str, dict[str, str]] = {}
    for line in res.out.splitlines() if res.ok else []:
        key, sep, value = line.partition("=")
        section, dot, name = key.strip().rpartition(".")
        if not sep or not dot or section in (":env:", ""):
            continue
        try:
            settings.setdefault(section, {})[name] = str(ast.literal_eval(value.strip()))
        except (ValueError, SyntaxError):
            continue
    sections = ("global", "download", "wheel", "install")
    harmful = sorted({f"{section}.{name}" for section in sections
                      for name in settings.get(section, {}) if name in PIP_OVERRIDES})
    if not harmful:
        return
    # An environment variable cannot unset a setting in a file, so the files are
    # left out, and what is harmless in them goes into the environment instead.
    env = dict(pip.env)
    for section in sections:
        for name, value in settings.get(section, {}).items():
            variable = f"PIP_{name.upper().replace('-', '_')}"
            if name not in PIP_OVERRIDES and variable not in ctx.env:
                env[variable] = value
    env["PIP_CONFIG_FILE"] = os.devnull
    pip.env = env
    ctx.ui.note(f"ignoring pip settings that would change the install: {', '.join(harmful)}")
    log(f"Ignored pip settings: {', '.join(harmful)}")


# --------------------------------------------------------------------------
# pip check
# --------------------------------------------------------------------------

CHECK_LINE_RE = re.compile(
    r"^(?P<name>\S+) (?P<version>\S+) (?:requires|has requirement) (?P<req>.+?), "
    r"(?:which is not installed|but you have .+)\.?$")


def pip_check(pip: Pip, python: str) -> list[str] | None:
    """Dependency conflicts, one per line. None means the check itself failed,
    which must never be mistaken for a healthy environment."""
    res = pip.run(python, "check", timeout=QUERY_TIMEOUT)
    if res.ok:
        return []
    lines = sorted({clean(line).strip() for line in res.out.splitlines() if line.strip()})
    return lines or None


def conflict_key(line: str) -> tuple[str, str]:
    """What makes a conflict the same one: who needs what. The versions that
    happen to be installed on either side do not."""
    m = CHECK_LINE_RE.match(line)
    if m is None:
        return ("", line)
    return (normalize_name(m["name"]), re.sub(r"\s+", "", m["req"]).lower())


def new_conflicts(before: list[str] | None, after: list[str] | None) -> list[str]:
    known = {conflict_key(line) for line in before or []}
    return [line for line in after or [] if conflict_key(line) not in known]


# --------------------------------------------------------------------------
# Single-instance lock
# --------------------------------------------------------------------------

@contextmanager
def single_instance(ui: UI, enabled: bool):
    """Refuse to run two migrations at once. Two pip processes writing the same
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
        holder = clean(handle.read(20)).strip()
        handle.close()
        who = f" (pid {holder})" if holder else ""
        ui.error(f"Another PakLibMigrate run{who} holds {LOCK_PATH}. Use --no-lock to override.")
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
    "from": str, "to": str, "scope": str, "only": list, "exclude": list, "include": list,
    "versions": str, "spec": list, "constraint": list, "pre": bool, "allow_downgrade": bool,
    "builds": str, "allow_build": list, "direct_urls": bool, "editables": bool,
    "no_rehearsal": bool, "no_import_check": bool, "strict": bool, "require_venv": bool,
    "break_system_packages": bool, "user": bool, "wheelhouse": str, "notify": bool,
    "jobs": int, "retries": int, "timeout": int, "log_json": bool, "color": str,
    "ascii": bool,
}

CONFIG_CHOICES = {"color": COLOR_MODES, "scope": SCOPES, "versions": VERSION_MODES,
                  "builds": BUILD_MODES}

# Config keys whose argparse destination is spelled differently.
CONFIG_DEST = {"from": "source", "to": "target"}


def load_config(ui: UI) -> dict:
    """Read ~/.paklibmigraterc.json. Unknown or mistyped keys warn and are ignored."""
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
    clean_config: dict = {}
    for key, value in raw.items():
        want = CONFIG_SCHEMA.get(key)
        if want is None:
            ui.warn(f"Ignoring unknown config key: {key!r}")
        elif not isinstance(value, want) or isinstance(value, bool) != (want is bool):
            ui.warn(f"Ignoring config key {key!r}: expected {want.__name__}")
        elif want is list and not all(isinstance(v, str) for v in value):
            ui.warn(f"Ignoring config key {key!r}: expected a list of strings")
        elif key in CONFIG_CHOICES and value not in CONFIG_CHOICES[key]:
            ui.warn(f"Ignoring config key {key!r}: expected one of "
                    f"{', '.join(CONFIG_CHOICES[key])}")
        else:
            clean_config[key] = value
    if clean_config:
        log(f"Loaded config from {CONFIG_PATH}: {sorted(clean_config)}")
    return clean_config


# --------------------------------------------------------------------------
# Private files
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


def copy_private(src: Path, dst: Path) -> None:
    """Copy a file to a 0600 one, atomically. Never through a symlink."""
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f"{dst.name}.")
    try:
        source = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(source, "rb") as reader, os.fdopen(fd, "wb") as writer:
            shutil.copyfileobj(reader, writer, 1 << 20)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def remove_tree(path: Path) -> None:
    """Remove a scratch directory for good, whatever a build left in it."""
    def retry(func, name, _exc):
        try:
            os.chmod(os.path.dirname(name), 0o700)
            os.chmod(name, 0o700)
            func(name)
        except OSError:
            pass
    for _ in range(3):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=retry)
            else:
                shutil.rmtree(path, onerror=retry)
        except FileNotFoundError:
            return
        except OSError:
            pass
        except KeyboardInterrupt:
            # Leaving it behind is worse than being a moment late.
            remove_tree(path)
            raise
        if not path.exists():
            return


# --------------------------------------------------------------------------
# History
# --------------------------------------------------------------------------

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
        color = {EXIT_OK: GREEN, EXIT_PENDING: CYAN, EXIT_FAILURES: YELLOW}.get(code, RED)
        source = rec.get("source") if isinstance(rec.get("source"), dict) else {}
        route = (f"{source.get('version') or '?'} {ui.g['arrow']} "
                 f"{rec.get('target_version') or '?'}")
        if rec.get("undo"):
            route = f"undo {rec.get('target_version') or ''}"
        failed, conflicts = _count(rec.get("failures")), _count(rec.get("new_conflicts"))
        rows.append([
            clean(str(rec.get("timestamp", "?")))[:19].replace("T", " "),
            clean(route),
            ui.c(str(_count(rec.get("migrated"))), GREEN),
            ui.c(str(failed), RED if failed else GREY),
            ui.c(str(conflicts), YELLOW if conflicts else GREY),
            human_time(_number(rec.get("elapsed_secs"), float)),
            ui.c(str(code), color),
        ])
    ui.blank()
    ui.step("note", f"Last {len(rows)} run(s) — {HISTORY_PATH}", BLUE)
    ui.table(["When", "From / to", "Migrated", "Failed", "Conflicts", "Elapsed", "Exit"],
             rows, aligns="<<>>>><")
    return EXIT_OK


# --------------------------------------------------------------------------
# Rollback files
# --------------------------------------------------------------------------

def rollback_files() -> list[Path]:
    """Rollback files, oldest first."""
    return sorted(path for path in HOME.glob(ROLLBACK_GLOB) if ROLLBACK_RE.fullmatch(path.name))


def prune_rollbacks(ui: UI, current: Path) -> None:
    """Delete all but the newest rollback files, and never the one of this run."""
    for old in [path for path in rollback_files() if path != current][:-(MAX_ROLLBACKS - 1)]:
        try:
            old.unlink()
        except OSError as exc:
            ui.warn(f"Could not prune {old.name}: {exc}")
            continue
        ui.note(f"pruned old rollback: {old.name}")
        log(f"Pruned old rollback: {old}")


def undo_command(path: Path) -> str:
    return shlex.join([sys.executable, os.path.abspath(__file__), "--undo", str(path)])


class Rollback:
    """A validated rollback file. Everything in it is checked: it decides what
    gets uninstalled, and it is a file anyone with an editor can change."""

    def __init__(self, path: Path):
        self.path = path
        try:
            info = os.stat(path)
            if not stat.S_ISREG(info.st_mode):
                raise Fatal(f"--undo: not a file: {path}")
            if info.st_uid not in (os.getuid(), 0) or info.st_mode & 0o022:
                raise Fatal(f"--undo: {path} belongs to, or can be changed by, someone else",
                            "use a rollback file that only you can write to")
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise Fatal(f"--undo: cannot read {path}: {exc.strerror or exc}")
        except (ValueError, RecursionError) as exc:
            raise Fatal(f"--undo: {path} is not a rollback file: {exc}")
        try:
            self.python = data["python"]
            self.target_version = data["target_version"]
            self.implementation = clean(str(data.get("implementation", "cpython")))
            self.free_threaded = data.get("free_threaded") is True
            self.timestamp = clean(str(data.get("timestamp", "")))
            self.new_venv = str(data.get("new_venv") or "")
            self.user = data.get("user") is True
            self.managed = data.get("break_system_packages") is True
            self.added = [(e["name"], e["version"]) for e in data["added"]]
            self.changed = [(e["name"], e["from"], e["to"]) for e in data["changed"]]
            self.replaced = {normalize_name(e["name"]) for e in data["changed"]
                             if e.get("editable") is True}     # by an editable
            self.undone = clean(str(data.get("undone", "")))
            self.data = data
            if not (isinstance(self.python, str) and os.path.isabs(self.python)
                    and "\0" not in self.python):
                raise ValueError("python is not an absolute path")
            if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", self.target_version):
                raise ValueError("bad target_version")
            self.minor = self.target_version.rpartition(".")[0]
            self.label = "Python " + python_tag(self.target_version, self.free_threaded,
                                                self.implementation)
            for name, *versions in (*self.added, *self.changed):
                if not isinstance(name, str) or not valid_name(name):
                    raise ValueError(f"invalid package name {clean(repr(name))}")
                for version in versions:
                    if not isinstance(version, str) or parse_version(version) is None:
                        raise ValueError(f"invalid version {clean(repr(version))} for {name}")
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise Fatal(f"--undo: {path} is not a usable rollback file: "
                        f"{'missing ' + str(exc) if isinstance(exc, KeyError) else exc}")


    @property
    def own(self) -> bool:
        return self.path in rollback_files()

    def mark_undone(self) -> None:
        self.data["undone"] = datetime.datetime.now().isoformat(timespec="seconds")
        try:
            write_private(self.path, json.dumps(self.data, indent=2) + "\n")
        except OSError as exc:
            log(f"Could not mark {self.path} as undone: {exc}")


def own_rollbacks() -> list[Rollback]:
    """The usable rollback files in the home directory, newest first."""
    found = []
    for path in reversed(rollback_files()):
        try:
            found.append(Rollback(path))
        except Fatal as exc:
            log(f"Not usable: {exc.message}")
    return found


def show_rollbacks(ui: UI) -> int:
    rows = []
    for path in reversed(rollback_files()):
        try:
            rollback = Rollback(path)
        except Fatal as exc:
            rows.append(["?", "?", "", "", ui.c(f"{path} (unusable: {exc.message})", RED)])
            continue
        rows.append([
            rollback.timestamp[:19].replace("T", " ") or "?",
            f"{rollback.target_version} {ui.c(clean(rollback.python), GREY)}",
            ui.c(str(len(rollback.added)), BOLD),
            ui.c(str(len(rollback.changed)), BOLD),
            ui.c(f"{path}{' (undone)' if rollback.undone else ''}", GREY),
        ])
    if not rows:
        ui.step("note", "No rollback files on disk.", YELLOW)
        return EXIT_OK
    ui.blank()
    ui.step("note", f"{len(rows)} rollback file(s)", BLUE)
    ui.table(["When", "Target", "Added", "Changed", "File"], rows, aligns="<<>><")
    ui.note("reverse a run with: --undo (the newest) or --undo FILE")
    return EXIT_OK


# --------------------------------------------------------------------------
# Notification
# --------------------------------------------------------------------------

def send_notification(ctx: Ctx, title: str, message: str) -> None:
    """Send a macOS notification via osascript, escaping both fields."""
    if sys.platform != "darwin":
        return

    def esc(text: str) -> str:
        return clean(text).replace("\\", "\\\\").replace('"', '\\"')

    script = f'display notification "{esc(message)}" with title "{esc(title)}"'
    run(ctx, ["osascript", "-e", script], timeout=15)


# --------------------------------------------------------------------------
# Questions
# --------------------------------------------------------------------------

def can_ask(ctx: Ctx) -> bool:
    """Whether a question would reach someone who is there to answer it."""
    args = ctx.args
    return not (args.yes or args.json) and sys.stdin is not None and sys.stdin.isatty()


def ask(ui: UI, question: str) -> str:
    """Put a question, on the stream the UI is using: stdout may be JSON."""
    try:
        if ui.stream is sys.stdout:
            return input(ui.c(question, CYAN, BOLD)).strip()
        ui._raw(ui.c(question, CYAN, BOLD))
        line = sys.stdin.readline()
    except OSError as exc:      # the terminal is gone
        raise EOFError from exc
    if not line:
        raise EOFError
    return line.strip()


def confirm(ui: UI, question: str) -> bool:
    try:
        return ask(ui, question).lower() in ("y", "yes")
    except EOFError:
        return False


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


def pick_from(ui: UI, items: list) -> list:
    """Interactive per-package selection against the numbered table above."""
    while True:
        try:
            raw = ask(ui, "Selection (e.g. 1,3,5-7 | all | none): ").lower()
        except EOFError:
            return []
        if raw in ("all", "a", ""):
            return items
        if raw in ("none", "n", "q"):
            return []
        idxs = parse_selection(raw, len(items))
        if idxs is not None:
            return [items[i] for i in idxs]
        ui.warn("Invalid selection, try again.")


# --------------------------------------------------------------------------
# The migration: what is selected, and what is to become of it
# --------------------------------------------------------------------------

class Sel:
    """One selected package. `how` is where it stands:

    wheel    resolved to a wheel, or a wheel built in this run
    build    has to be built first, or needs something that has to be
    already  on the target, and good enough
    problem  cannot be migrated; `why` says why
    """

    __slots__ = ("name", "norm", "source_version", "spec", "how", "why", "notes",
                 "target_version", "waiting", "url", "built")

    def __init__(self, name: str, source_version: str, spec: Req):
        self.name = name
        self.norm = normalize_name(name)
        self.source_version = source_version
        self.spec = spec
        self.how = "wheel"
        self.why = ""
        self.notes: list[str] = []
        self.target_version = ""
        self.waiting: set[str] = set()      # normalized names still to be built
        self.url = ""                       # for a package from a direct URL
        self.built = False

    @property
    def older(self) -> bool:
        return is_older(self.target_version, self.source_version)


class Build:
    """One package to build from source."""

    __slots__ = ("name", "norm", "specs", "url", "for_names", "version")

    def __init__(self, name: str):
        self.name = name
        self.norm = normalize_name(name)
        self.specs: list[str] = []
        self.url = ""
        self.for_names: set[str] = set()    # selected packages waiting for it
        self.version = ""                   # what would be built, when known

    @property
    def requirement(self) -> str:
        if self.url:
            return f"{self.name} @ {self.url}"
        return self.name + ",".join(dict.fromkeys(s for s in self.specs if s))


class Migration:
    """Everything one run knows."""

    def __init__(self, ctx: Ctx, start: float):
        self.ctx = ctx
        self.ui = ctx.ui
        self.args = ctx.args
        self.start = start
        self.live = not ctx.args.verbose

        self.source: Interp | None = None
        self.source_path = ""               # the interpreter, or the --from-file
        self.source_version = ""
        self.have = Inventory()             # what the source has
        self.target: Interp | None = None
        self.new_venv: Path | None = None
        self.maker: Interp | None = None    # makes the new venv
        self.target_path = ""               # as reported: the new venv's, once there is one
        self.before = Inventory()           # what the target has
        self.baseline: list[str] | None = []
        self.pip: Pip | None = None

        self.selected: list[Sel] = []
        self.skipped: list[tuple[str, str]] = []
        self.not_selected: list[str] = []   # --only, --exclude, or not picked
        self.editables: list[Dist] = []
        self.urls: list[tuple[str, str]] = []       # (name, redacted) not migrated
        self.overrides: dict[str, Req] = {}

        # The user's constraints: what was checked is what pip gets to read.
        lines = ctx.args.constraint_lines
        self.constraints = ctx.new_file("constraints", "\n".join(lines) + "\n") if lines else None
        self.pins: Path | None = None       # constraints: the target's versions
        self.guards: dict[str, str] = {}    # constraint -> why
        self.pin_notes: dict[str, dict[str, str]] = {}  # norm -> {specifier: why}
        self.available: dict[tuple[str, str], tuple[str, str, str]] = {}
        self.avail_lock = threading.Lock()
        self.builds: dict[str, Build] = {}
        self.built: dict[str, tuple[str, Path]] = {}    # norm -> version, wheel
        self.reused: set[str] = set()
        self.refused: dict[str, str] = {}   # norm -> why it will not be built
        self.build_dir = ctx.new_dir("built")
        self.stage_dir = ctx.new_dir("stage")
        self.items: dict[str, Item] = {}
        self.lock_text = ""

        self.rehearsed = False
        self.import_failures: list[tuple[str, str]] = []
        self.migrated: list[tuple[str, str, str]] = []
        self.dependencies: list[tuple[str, str, str]] = []
        self.failures: list[tuple[str, str]] = []
        self.conflicts: list[str] = []
        self.new_conflicts: list[str] = []
        self.no_longer_needed: list[str] = []
        self.lost: list[tuple[str, str]] = []
        self.rollback: Path | None = None
        self.developed: list[tuple[str, str]] = []  # editables installed, or about to be
        self.missing: list[tuple[str, str]] = []    # (what the target lacks, for what)
        self.made_venv = False
        self.verified = False
        self.changing = False               # the target is being changed right now
        self.changed_target = False
        self.interrupted = False
        self.undone = False
        self.undo_file = ""

    # -- small views ---------------------------------------------------------

    def active(self) -> list[Sel]:
        return [s for s in self.selected if s.how == "wheel"]

    def with_how(self, how: str) -> list[Sel]:
        return [s for s in self.selected if s.how == how]

    def drop(self, sel: Sel, why: str) -> None:
        sel.how, sel.why = "problem", why
        sel.waiting.clear()
        log(f"Cannot migrate {sel.name}: {why}")

    def strict_stop(self) -> bool:
        return self.args.strict and bool(self.with_how("problem"))

    def all_failures(self) -> list[tuple[str, str]]:
        return [(sel.name, sel.why) for sel in self.with_how("problem")] + self.failures

    def pending_editables(self) -> list[Dist]:
        return self.editables if self.args.editables else []

    # -- building --------------------------------------------------------------

    def build_policy(self, name: str) -> str:
        """yes, ask or no"""
        args = self.args
        if args.builds == "allow" or matches_any(name, args.allow_build):
            return "yes"
        if args.builds == "ask" and not args.yes and (self.ctx.read_only or can_ask(self.ctx)):
            return "ask"
        return "no"

    def want_build(self, sel: Sel, name: str, spec: str, version: str = "", url: str = "") -> None:
        """Park `sel` until `name` has been built."""
        build = self.builds.setdefault(normalize_name(name), Build(name))
        if spec not in build.specs:
            build.specs.append(spec)
        build.url = build.url or url
        build.version = build.version or version
        build.for_names.add(sel.norm)
        sel.how = "build"
        sel.waiting.add(build.norm)
        sel.why = ("needs a source build" if build.norm == sel.norm
                   else f"needs {build.name}, which has to be built from source")
        if build.norm == sel.norm:
            sel.target_version = sel.target_version or version

    # -- pip command lines ---------------------------------------------------

    def site_flag(self) -> str:
        """pip.conf may say user=true, so which it is gets said every time."""
        return "--user" if self.args.user else "--no-user"

    def resolver_options(self, guards: bool = True) -> list[str]:
        options = ["--only-binary", ":all:"]
        if self.args.pre:
            options.append("--pre")
        if self.constraints is not None:
            options += ["-c", str(self.constraints)]
        if guards and self.pins is not None:
            options += ["-c", str(self.pins)]
        return options

    def requirement(self, sel: Sel) -> str:
        if sel.built:
            extras = f"[{','.join(sorted(sel.spec.extras))}]" if sel.spec.extras else ""
            return f"{sel.name}{extras}=={self.built[sel.norm][0]}"
        return str(sel.spec)

    def write_pins(self) -> None:
        """Constraints that keep what the target has from being replaced by
        something older, or broken, or not what was asked for."""
        lines = []
        self.pin_notes = {}
        for norm, dist in sorted(self.before.dists.items()):
            parsed = parse_version(dist.version)
            if parsed is None:
                continue
            if dist.editable:
                # Someone's working copy: pip would replace it with a release.
                spec, why = f"=={parsed.base}", f"the target has an editable install of {dist.name}"
            elif not self.args.allow_downgrade:
                spec = f">={parsed.base}"
                why = (f"the target already has {dist.name} {dist.version} "
                       f"(--allow-downgrade lets it be replaced)")
            else:
                continue
            lines.append(dist.name + spec)
            self.pin_notes[norm] = {spec: why}
        asked = {f"{sel.name}{sel.spec.spec}": f"you asked for {sel.spec}, which is on the target"
                 for sel in self.with_how("already") if sel.spec.spec.clauses and not sel.url
                 and not self.before.dists[sel.norm].editable}
        for line, why in sorted({**asked, **self.guards}.items()):
            req = Req(line)
            lines.append(line)
            self.pin_notes.setdefault(req.norm, {})[str(req.spec)] = why
        self.pins = self.ctx.new_file("pins", "\n".join(lines) + "\n") if lines else None


def set_timeout(args: argparse.Namespace, count: int) -> float:
    """Time allowed for one pip call that handles `count` packages together."""
    return args.timeout + 20 * count


# --------------------------------------------------------------------------
# Choosing the interpreters
# --------------------------------------------------------------------------

def choose_target(mig: Migration) -> None:
    ctx, ui, args = mig.ctx, mig.ui, mig.args
    if args.target is not None:
        target = resolve_python(ctx, args.target, "--to")
    else:
        target = probe_python(ctx, sys.executable) if sys.executable else None
        if target is None:
            raise Fatal("the Python running this script could not be examined; name the "
                        "target with --to")
    if args.new_venv is not None:
        mig.maker = target
        mig.new_venv = check_new_venv(Path(os.path.abspath(os.path.expanduser(args.new_venv))))
        # A stand-in for the venv to be, so that DIR is not made before it is wanted.
        stand_in = ctx.new_dir("new") / "venv"
        res = make_venv(ctx, target.path, stand_in, "--without-pip")
        venv = probe_python(ctx, str(stand_in / "bin" / "python")) if res.ok else None
        if venv is None:
            raise Fatal(f"{target.path} cannot make a venv: {first_error_line(res.message)}")
        mig.target, mig.target_path = venv, str(mig.new_venv / "bin" / "python")
    else:
        mig.target, mig.target_path = target, target.path
    log(f"Target interpreter: {mig.target_path} ({target.tag})")
    if target.implementation != "cpython":
        ui.warn(f"The target is {target.label}, not CPython: many packages have no wheels for it.")
    elif target.free_threaded:
        ui.warn(f"The target is a free-threaded build ({target.tag}): "
                f"fewer packages have wheels for it.")


def check_new_venv(path: Path) -> Path:
    if path.is_symlink() or path.exists():
        try:
            if not path.is_dir() or any(path.iterdir()):
                raise Fatal(f"--new-venv: {path} exists and is not an empty directory")
        except OSError as exc:
            raise Fatal(f"--new-venv: cannot look into {path}: {exc.strerror or exc}")
    parent = path if path.exists() else path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if not os.access(parent, os.W_OK | os.X_OK):
        raise Fatal(f"--new-venv: {parent} is not writable")
    return path


def choose_source(mig: Migration) -> bool:
    """Find the source. False if the user was asked, and said no."""
    ctx, ui, args = mig.ctx, mig.ui, mig.args
    if args.from_file is not None:
        path = Path(os.path.abspath(os.path.expanduser(args.from_file)))
        mig.source_path = str(path)
        mig.have, lines = read_requirements(path)
        mig.skipped += lines
        return True
    if args.source is not None:
        source = resolve_python(ctx, args.source, "--from")
    else:
        others = [i for i in discover_pythons(ctx) if i.packages and not (
            mig.target is not None and same_python(i, mig.maker or mig.target))]
        others.sort(key=lambda i: i.packages, reverse=True)
        hints = [f"{i.label} has {i.size}: --from {shlex.quote(i.ref)}" for i in others]
        if not can_ask(ctx):
            raise Fatal("no --from: the interpreter to copy from is never guessed",
                        *(hints or ["no other interpreter with packages was found"]))
        if not others:
            raise Fatal("no other interpreter with packages was found; name one with --from")
        source = others[0]
        if len(others) > 1:
            ui.blank()
            for hint in hints[1:]:
                ui.note(f"other: {hint}")
        if not confirm(ui, f"\n{ui.g['bullet']} Copy from {source.label} "
                           f"({source.size}, {source.path})? (y/N): "):
            ui.command("choose another with --from VERSION or --from PATH (see --pythons)")
            return False
    if args.new_venv is None and mig.target is not None and same_python(source, mig.target):
        raise Fatal(f"the source and the target are the same: {source.path}",
                    "name another target with --to, or make one with --new-venv DIR")
    mig.source, mig.source_path, mig.source_version = source, source.path, source.version
    log(f"Source interpreter: {source.path} ({source.tag})")
    return True


def check_target(mig: Migration) -> None:
    """Refuse a target that could not, or should not, be installed into."""
    ui, args, target = mig.ui, mig.args, mig.target
    problem, hints = "", []
    if args.user and (target.venv or mig.new_venv):
        raise Fatal("--user: the target is a venv, which has no user site",
                    "leave out --user, or name a target that is not a venv with --to")
    if args.user:
        target.user_site = target.user_dir
    if target.venv:
        if not mig.new_venv:
            problem = unwritable(target.site_dirs)
            hints = ["migrate into a new venv instead: --new-venv DIR"]
    elif args.require_venv:
        raise Fatal("the target is not a virtual environment and --require-venv is set",
                    "make one with --new-venv DIR")
    else:
        ui.warn(f"The target is not a virtual environment: {target.path}")
        if target.managed and not args.break_system_packages:
            problem = f"the target is externally managed (PEP 668): {target.managed}"
            hints = ["migrate into a venv instead: --new-venv DIR",
                     "or accept the risk: --break-system-packages"]
            log(f"WARNING: externally managed target, marker at {target.managed}")
        elif args.user:
            problem = unwritable([target.user_dir])
        else:
            problem = unwritable(target.site_dirs)
            hints = ["install for yourself only: --user", "or migrate into a venv: --new-venv DIR"]
    if problem:
        if not mig.ctx.read_only:
            raise Fatal(problem, *hints)
        # Looking is harmless, but whoever is planning should know.
        ui.warn(f"A real run would stop here: {problem}")
        for hint in hints:
            ui.note(hint)
    if mig.source is not None and (version_key(mig.source.version)[:2]
                                   > version_key(target.version)[:2]):
        ui.warn(f"The target ({target.tag}) is older than the source ({mig.source.tag}).")


def unwritable(dirs: list[str]) -> str:
    for text in dirs:
        path = Path(text)
        while not path.exists() and path != path.parent:
            path = path.parent
        if not os.access(path, os.W_OK | os.X_OK):
            return f"the target's site-packages is not writable: {text}"
    return ""


# --------------------------------------------------------------------------
# Selecting
# --------------------------------------------------------------------------

SECRET_RE = re.compile(r"token|secret|passw|signature|credential|auth|apikey|api_key|[?&;]key=|sig=",
                       re.I)
URL_RE = re.compile(r"(?:(?:git|hg|svn|bzr)\+)?(?:https?|ssh|file)://[A-Za-z0-9._~:/?#@!$&'()*+,;=%-]+")


def direct_url(dist: Dist) -> tuple[str, str]:
    """(what pip needs to install `dist` again, why that cannot be done)."""
    info = dist.url or {}
    url = str(info.get("url", ""))
    vcs = info.get("vcs_info") if isinstance(info.get("vcs_info"), dict) else None
    shown = clip(clean(url), 100)
    userinfo = re.match(r"[A-Za-z][A-Za-z0-9+.-]*://([^/?#]*)@", url)
    if (userinfo and userinfo[1] != "git") or SECRET_RE.search(url.partition("?")[2]) or (
            re.search(r"(?:gh[a-z]_|glpat-|github_pat_)", url)):
        return "", f"its URL holds a password or token: {shown}"
    if vcs is not None:
        kind, commit = str(vcs.get("vcs", "")), str(vcs.get("commit_id", ""))
        if kind not in ("git", "hg", "svn", "bzr") or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]*", commit):
            return "", f"installed from {shown}, which is not understood"
        full = f"{kind}+{url}@{commit}"
    elif isinstance(info.get("dir_info"), dict):
        # pip builds a local directory in place, which would write into it.
        return "", f"installed from a local directory: {shown}"
    else:
        full = url
        path = file_url_path(url)
        if path and not os.path.isfile(path):
            return "", f"installed from a file that is gone: {shown}"
    subdirectory = str(info.get("subdirectory") or "")
    archive = info.get("archive_info") if isinstance(info.get("archive_info"), dict) else {}
    sha = (archive.get("hashes") or {}).get("sha256", "") if isinstance(
        archive.get("hashes") or {}, dict) else ""
    extra = []
    if subdirectory:
        extra.append(f"subdirectory={subdirectory}")
    if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha):
        extra.append(f"sha256={sha}")
    full = full.partition("#")[0] + (f"#{'&'.join(extra)}" if extra else "")
    if not URL_RE.fullmatch(full):
        return "", f"installed from {shown}, which is not understood"
    return full, ""


def auto_skip(mig: Migration, dist: Dist) -> str:
    """Why `dist` is left out unless --include puts it back. "" if it is not."""
    if dist.norm in TOOLING:
        return "the target has its own"
    if dist.norm in OBSOLETE:
        return "obsolete backport of a standard library module"
    return ""


def select(mig: Migration) -> None:
    """Fill in mig.selected, and say why everything else is not in it."""
    ui, args, have = mig.ui, mig.args, mig.have
    for name, why in have.damaged:
        mig.skipped.append((name, f"damaged installation: {why}"))
        ui.warn(f"Damaged installation on the source, skipped: {name} ({why})")
    for name, why in have.invalid:
        mig.skipped.append((name, why))
        ui.error(f"Skipping invalid package name: {name}")
        log(f"SKIPPED invalid package name: {name}")

    roots = find_roots(have)
    if args.from_file is not None or args.scope == "all":
        scope = set(have.dists)
    elif args.scope == "requested":
        scope = {norm for norm, dist in have.dists.items() if dist.requested}
    else:
        scope = roots

    matched: dict[str, set[str]] = {"only": set(), "exclude": set(), "include": set()}

    def listed(norm: str, kind: str) -> bool:
        hits = {pat for pat in getattr(args, kind) if matches_any(norm, [pat])}
        matched[kind] |= hits
        return bool(hits)

    candidates: list[Dist] = []
    for norm in sorted(have.dists):
        dist = have.dists[norm]
        only, excluded, included = (listed(norm, kind) for kind in ("only", "exclude", "include"))
        if norm not in scope and not included and not dist.editable:
            if norm in {normalize_name(pat) for pat in args.only}:
                ui.warn(f"{dist.name} is a dependency, so it is not selected by itself: "
                        f"add --include {dist.name} or --scope all")
            if norm in roots:
                mig.not_selected.append(dist.name)
            continue
        if excluded or (args.only and not only):
            mig.not_selected.append(dist.name)
            continue
        if dist.editable:
            there = mig.before.dists.get(norm)
            if args.editables and there is not None and there.editable:
                mig.skipped.append((dist.name, "already an editable install on the target"))
                continue
            mig.editables.append(dist)
            if not args.editables:
                mig.skipped.append((dist.name, f"editable install of {clean(dist.editable)}"))
            continue
        why = "" if included else auto_skip(mig, dist)
        if not why and parse_version(dist.version or "0") is None:
            why = f"not a PEP 440 version: {clean(repr(dist.version))}"
        if not why and dist.url is not None:
            full, why = direct_url(dist)
            shown = clip(clean(full or str(dist.url.get("url", ""))), 120)
            if not why and not args.direct_urls:
                why = f"installed from a URL (--direct-urls includes it): {shown}"
            if why:
                mig.urls.append((dist.name, shown))
        if why:
            mig.skipped.append((dist.name, why))
            continue
        candidates.append(dist)

    for kind in ("only", "exclude", "include"):
        for pat in dict.fromkeys(getattr(args, kind)):
            if pat not in matched[kind]:
                ui.warn(f"--{kind} {pat}: no installed package matches")

    if args.interactive and candidates:
        candidates = pick_candidates(mig, candidates)

    for dist in candidates:
        mig.selected.append(make_selection(mig, dist))
    chosen = {sel.norm for sel in mig.selected}
    for norm, req in mig.overrides.items():
        if norm not in chosen:
            ui.warn(f"--spec {req}: {req.name} is not among the selected packages")


def pick_candidates(mig: Migration, candidates: list[Dist]) -> list[Dist]:
    ui = mig.ui
    ui.blank()
    ui.step("search", f"{plural(len(candidates), 'package')} to choose from", BLUE)
    rows = []
    for i, dist in enumerate(candidates, 1):
        there = mig.before.dists.get(dist.norm)
        rows.append([ui.c(str(i), GREY), ui.c(dist.name, BOLD), dist.version,
                     there.version if there else ""])
    ui.table(["#", "Package", "Source", "On target"], rows, aligns="><<<")
    picked = pick_from(ui, candidates)
    names = {dist.norm for dist in picked}
    mig.not_selected += [dist.name for dist in candidates if dist.norm not in names]
    return picked


def make_selection(mig: Migration, dist: Dist) -> Sel:
    args = mig.args
    override = mig.overrides.get(dist.norm)
    spec, note = make_spec(dist.name, dist.version, args.versions)
    req = Req(spec)
    if override is not None:
        note = "--spec"
        req = Req(f"{dist.name}{'[' + ','.join(sorted(override.extras)) + ']' if override.extras else ''}"
                  f"{override.spec}")
    sel = Sel(dist.name, dist.version, req)
    if note:
        sel.notes.append(note)
    if dist.url is not None and override is None:
        sel.url = direct_url(dist)[0]
    there = mig.before.dists.get(dist.norm)
    if there is not None:
        if there.editable:
            sel.how, sel.target_version = "already", there.version
            sel.why = "editable install on the target"
        elif not sel.url and not req.extras and req.spec.contains(there.version):
            sel.how, sel.target_version = "already", there.version
        elif sel.url and there.version == dist.version:
            sel.how, sel.target_version = "already", there.version
    return sel


# --------------------------------------------------------------------------
# Resolving
# --------------------------------------------------------------------------

def is_network_error(res: Res) -> bool:
    return bool(NETWORK_RE.search(res.err) or NETWORK_RE.search(res.out))


def network_line(text: str) -> str:
    for line in text.splitlines():
        if NETWORK_RE.search(line):
            return clip(clean(line).strip(), 300)
    return first_error_line(text)


def unreachable(text: str) -> Fatal:
    return Fatal(f"the package index cannot be reached: {network_line(text)}",
                 "check the network, and pip's index settings (pip config list)",
                 "nothing was changed")


def online(mig: Migration, *parts: str, timeout: float, stream: bool = False,
           patient: bool = False, guard: bool = True) -> Res:
    """Run a pip command that needs the index, retrying what may pass. Only a
    build that was agreed to goes without the guard."""
    attempts = mig.args.retries
    for attempt in range(1, attempts + 1):
        res = mig.pip.run(mig.target.path, *parts, timeout=timeout, stream=stream, patient=patient,
                          guard=guard)
        if res.ok or mig.ctx.stopped or not is_network_error(res):
            return res
        if attempt < attempts:
            delay = min(8.0, 2.0 ** (attempt - 1))
            log(f"Network trouble; retrying in {delay:.0f}s (attempt {attempt + 1}/{attempts})")
            pause(delay)
    return res


def resolve(mig: Migration, requirements: list[str], *, deps: bool = True, guards: bool = True,
            stream: bool = False) -> tuple[dict[str, Item] | None, str]:
    """What pip would install for `requirements`: (items, "") or (None, its output).

    --dry-run with --only-binary, and the guard for what those let through, so
    no code is run. Without --upgrade, so what the target has and is good enough
    is left alone.
    """
    report = mig.ctx.new_file("report")
    parts = ["install", "--dry-run", "--report", str(report), mig.site_flag(),
             *mig.resolver_options(guards)]
    if not deps:
        parts += ["--no-deps", "--ignore-installed"]
    if mig.built or mig.reused:
        parts += ["--find-links", str(mig.build_dir)]
    res = online(mig, *parts, *requirements, stream=stream,
                 timeout=set_timeout(mig.args, len(requirements)) if deps else mig.args.timeout)
    try:
        if res.ok:
            return read_report(report), ""
    except LookupError as exc:
        return None, f"ERROR: {exc}"
    except (OSError, ValueError) as exc:
        return None, f"ERROR: pip's report could not be used: {exc}"
    finally:
        report.unlink(missing_ok=True)
    if mig.ctx.stopped:
        raise KeyboardInterrupt
    if REFUSED_START in res.err:
        # pip was about to build something, or to run git for it.
        last = None
        for last in COLLECTING_RE.finditer(res.out):
            pass
        if last is None:
            return None, "ERROR: something comes from a URL and would have to be built"
        parent = f" (needed by {last['parent'].split('->')[0]})" if last["parent"] else ""
        what = last["req"].rstrip("/").rsplit("/", 1)[-1]
        return None, clean(f"ERROR: {what} comes from a URL{parent} and would have to be built: "
                           f"{clip(last['url'] or last['req'], 100)}")
    if is_network_error(res) or (res.rc == RC_TIMEOUT and not deps):
        raise unreachable(res.err + res.out)
    if res.rc == RC_TIMEOUT:
        return None, f"ERROR: {res.message}"
    if CONFLICT_RE.search(res.err):
        return None, f"{res.err}\n{res.out}"        # the causes are on stdout
    return None, res.err if res.err.strip() else res.message


def index_versions(mig: Migration, name: str, *, pre: bool) -> list[str]:
    """The versions the index has for the target, newest first."""
    # -vv is what it takes for pip to say that the index answered with an error.
    parts = ["index", "versions", "-vv"]
    if pre or mig.args.pre:
        parts.append("--pre")
    res = online(mig, *parts, name, timeout=mig.args.timeout)
    if not res.ok and (is_network_error(res) or res.rc == RC_TIMEOUT):
        raise unreachable(res.err + res.out)
    refused = REFUSED_RE.search(res.out + res.err)
    if not res.ok and refused:
        raise LookupError(f"the index refused access ({clean(refused['why'])[:60].strip()})")
    m = re.search(r"^Available versions: (.*)$", res.out, re.M)
    return [v.strip() for v in m[1].split(",") if parse_version(v.strip())] if m else []


def has_wheel(mig: Migration, req: Req) -> bool:
    """Whether the index has a wheel for `req`, whatever else it clashes with.
    `pip index versions` cannot tell: in pip 25.2 and older it ignores --only-binary."""
    parts = ["install", "--dry-run", mig.site_flag(), "--only-binary", ":all:", "--no-deps",
             "--ignore-installed"]
    if mig.args.pre:
        parts.append("--pre")
    res = online(mig, *parts, str(req), timeout=mig.args.timeout)
    if mig.ctx.stopped:
        raise KeyboardInterrupt
    if not res.ok and (is_network_error(res) or res.rc == RC_TIMEOUT):
        raise unreachable(res.err + res.out)
    return res.ok


def availability(mig: Migration, req: Req) -> tuple[str, str, str]:
    """Why there is no wheel for `req`: ("build", reason, version) when there is
    source to build, ("none", reason, "") when there is nothing."""
    key = (req.norm, str(req.spec))
    with mig.avail_lock:
        if key in mig.available:
            return mig.available[key]
    result = _availability(mig, req)
    with mig.avail_lock:
        mig.available[key] = result
    return result


def _availability(mig: Migration, req: Req) -> tuple[str, str, str]:
    python = f"Python {mig.target.short}"
    pre = req.spec.wants_pre
    try:
        every = index_versions(mig, req.name, pre=pre)
        fits = [v for v in every if req.spec.contains(v)]
        if not every:
            return "none", f"not on the index for {python}", ""
        if not fits:
            return "none", (f"no version {req.spec} for {python} "
                            f"(available: {listing(every, 5)})"), ""
        if has_wheel(mig, req):
            return "none", "", ""       # something else is wrong
    except LookupError as exc:
        return "none", str(exc), ""
    return "build", "needs a source build", fits[0]


def check_each(mig: Migration) -> None:
    """Find a wheel for each package by itself. Runs no code of theirs."""
    ui = mig.ui
    for sel in mig.active():
        if sel.url:
            url_build(mig, sel)
    todo = [sel for sel in mig.active()]
    if not todo:
        return
    with ui.progress(len(todo), "checking", live=mig.live) as bar:
        bar.set_current("looking for wheels")
        parallel(lambda sel: check_one(mig, sel), todo, mig.args.jobs,
                 on_done=lambda _: bar.advance())
    found = sum(1 for sel in todo if sel.how == "wheel")
    if found == len(todo):
        ui.ok(f"{plural(found, 'package')} available as wheels for {mig.target.label}")
    else:
        ui.out(f"  {ui.c(ui.g['warn'], YELLOW)} {found} of {plural(len(todo), 'package')} "
               f"available as wheels for {mig.target.label}")


def check_one(mig: Migration, sel: Sel) -> None:
    items, text = resolve(mig, [str(sel.spec)], deps=False, guards=False)
    if items is None:
        blame(mig, sel, text)
        return
    item = items.get(sel.norm)
    if item is None:
        mig.drop(sel, "pip did not plan to install it")
        return
    sel.target_version = item.version
    there = mig.before.dists.get(sel.norm)
    if (there is not None and not mig.args.allow_downgrade
            and is_older(item.version, there.version)):
        mig.drop(sel, f"the target has {there.version}, which is newer than {item.version} "
                      f"(--allow-downgrade replaces it)")


def url_build(mig: Migration, sel: Sel) -> None:
    if mig.build_policy(sel.name) == "no":
        mig.drop(sel, build_refusal(sel.name, f"has to be built from {clip(clean(sel.url), 80)}"))
    else:
        mig.want_build(sel, sel.name, "", sel.source_version, url=sel.url)
        sel.why = f"has to be built from {clip(clean(sel.url), 80)}"


def build_refusal(name: str, what: str = "needs a source build") -> str:
    return f"{what} (allow it with --allow-build {name})"


def blame(mig: Migration, sel: Sel, text: str) -> None:
    """Work out from pip's output what stops `sel`, then park it or drop it."""
    other = OTHER_PYTHON_RE.search(text)
    found = NOT_FOUND_RE.search(text)
    if found is None and other is None:
        if CONFLICT_RE.search(text):
            mig.drop(sel, f"conflict: {conflict_summary(text, mig.pin_notes)}")
        else:
            mig.drop(sel, first_error_line(text))
        return
    if found is None:
        what = "" if normalize_name(other["name"]) == sel.norm else f"needs {other['name']}: "
        mig.drop(sel, f"{what}no version for Python {mig.target.short} "
                      f"(requires Python {clean(other['want'])})")
        return
    try:
        req = Req(found["req"].strip())
    except ValueError:
        mig.drop(sel, first_error_line(text))
        return
    own = req.norm == sel.norm
    what = "" if own else f"needs {req}: "
    if req.norm in mig.refused:
        mig.drop(sel, f"{what}{mig.refused[req.norm]}")
        return
    verdict, why, version = availability(mig, req)
    if verdict == "build":
        if req.norm in mig.built:
            mig.drop(sel, f"{what}the version built here is {mig.built[req.norm][0]}")
        elif req.norm not in mig.reused and reuse_build(mig, req):
            pass                        # try again: there is a wheel for it now
        elif mig.build_policy(req.name) == "no":
            mig.drop(sel, what + build_refusal(req.name))
        else:
            mig.want_build(sel, req.name, str(req.spec), version)
        return
    if not why:
        # There are wheels, but a constraint or another requirement rules them out.
        why = first_error_line(text)
    ignored = IGNORED_PYTHON_RE.search(text)
    wants = [spec for version, spec in re.findall(r"(\S+) Requires-Python ([^;\n]+)",
                                                  ignored["what"] if ignored else "")
             if req.spec.contains(version)]
    if wants:
        why = (f"no version {req.spec} for Python {mig.target.short} ".replace("  ", " ")
               + f"(requires Python {clean(wants[-1]).strip()})")
    mig.drop(sel, what + why)


def solve(mig: Migration) -> None:
    """Resolve all active packages together, dropping or parking what cannot be.

    Every turn of the loop ends it, takes at least one package out of the active
    set, adds a wheel to the build directory or adds a guard that was not there,
    so it ends.
    """
    while True:
        active = mig.active()
        if not active:
            mig.items = {}
            return
        mig.write_pins()
        with mig.ui.status(f"Resolving {plural(len(active), 'package')} together",
                           live=mig.live) as st:
            items, text = resolve(mig, [mig.requirement(s) for s in active],
                                  stream=mig.args.verbose)
            if items is None:
                before = (len(active), len(mig.reused))
                settle(mig, active, text, st)
                if (len(mig.active()), len(mig.reused)) == before:
                    mig.drop(drop_order(mig, active)[0], first_error_line(text))
                continue
        guards = missing_guards(mig, items)
        if guards:
            log(f"Adding constraints to keep the target intact: {sorted(guards)}")
            mig.guards.update(guards)
            continue
        mig.items = items
        break
    for sel in active:
        item, there = items.get(sel.norm), mig.before.dists.get(sel.norm)
        if item is not None:
            sel.target_version = item.version
        elif there is not None:
            sel.how, sel.target_version = "already", there.version
        else:
            mig.drop(sel, "pip did not plan to install it")
    for sel in mig.with_how("already"):
        if sel.norm in items:           # something that is selected needs a newer one
            sel.how, sel.target_version = "wheel", items[sel.norm].version


def settle(mig: Migration, active: list[Sel], text: str, st: Status) -> None:
    """`active` cannot be resolved together: find out why, and change something."""
    if len(active) == 1:
        blame(mig, active[0], text)
        return
    if "timed out after" in text:
        raise Fatal(f"pip did not finish resolving {plural(len(active), 'package')}: "
                    f"{first_error_line(text)}",
                    "migrate fewer packages at once (--only), allow more time (--timeout), "
                    "or use --versions exact", "nothing was changed")
    suspects = find_suspects(mig, active, text)
    log(f"Resolution failed; suspects: {', '.join(s.name for s in suspects) or 'none named'}")
    if suspects:
        # One at a time: a package that fails by itself says why most clearly.
        st.update(f"Finding what cannot be resolved ({plural(len(suspects), 'suspect')})")
        results = parallel(lambda s: resolve(mig, [mig.requirement(s)]), suspects, mig.args.jobs)
        failed = [(sel, output) for sel, (items, output) in zip(suspects, results) if items is None]
        if failed:
            for sel, output in failed:
                blame(mig, sel, output)
            return
        if len(suspects) > 1:
            items, output = resolve(mig, [mig.requirement(s) for s in suspects])
            if items is None:
                drop_conflicting(mig, suspects, output)
                return
    culprit, output = isolate(mig, active, text, st)
    mig.drop(culprit, f"cannot be installed together with the others: "
                      f"{conflict_summary(output, mig.pin_notes)}")


def find_suspects(mig: Migration, active: list[Sel], text: str) -> list[Sel]:
    """The active packages that pip's output points at, by name or because
    they (on the source) need something that it names."""
    names: set[str] = set()
    for pattern in (NOT_FOUND_RE, NO_MATCH_RE, FROM_URL_RE):
        for m in pattern.finditer(text):
            for part in (m["req"], m.groupdict().get("parent") or ""):
                if name := re.match(_NAME, part.strip()):
                    names.add(normalize_name(name.group()))
    if m := OTHER_PYTHON_RE.search(text):
        names.add(normalize_name(m["name"]))
    if m := CONFLICT_RE.search(text):
        for part in re.split(r",\s*|\s+and\s+", m["names"]):
            if name := re.match(_NAME, part.strip()):
                names.add(normalize_name(name.group()))
    for m in re.finditer(r"The user requested (?!\(constraint\))(\S+)", text):
        if name := re.match(_NAME, m[1]):
            names.add(normalize_name(name.group()))
    direct = [sel for sel in active if sel.norm in names]
    if direct:
        return direct
    graph = Graph({n: d.requires for n, d in mig.have.dists.items()}, mig.have.env)
    return [sel for sel in active
            if names & set(graph.closure({sel.norm: sel.spec.extras}))]


def drop_order(mig: Migration, sels: list[Sel]) -> list[Sel]:
    """Which of several packages to give up first: one nobody asked for by name."""
    def rank(sel: Sel):
        dist = mig.have.dists.get(sel.norm)
        return (sel.norm in mig.overrides, bool(dist and dist.requested), sel.norm)
    return sorted(sels, key=rank)


def drop_conflicting(mig: Migration, sels: list[Sel], text: str) -> None:
    """`sels` conflict with each other: give up the one that lets the rest go on."""
    why = f"conflicts with other selected packages: {conflict_summary(text, mig.pin_notes)}"
    order = drop_order(mig, sels)

    def works_without(victim: Sel) -> bool:
        rest = [mig.requirement(s) for s in sels if s is not victim]
        return resolve(mig, rest)[0] is not None

    for victim, works in zip(order, parallel(works_without, order, mig.args.jobs)):
        if works:
            mig.drop(victim, why)
            return
    mig.drop(order[0], why)


def isolate(mig: Migration, active: list[Sel], text: str, st: Status) -> tuple[Sel, str]:
    """Bisect: the package whose addition first makes the set unresolvable."""
    order = list(reversed(drop_order(mig, active)))
    good, bad = 0, len(order)
    while bad - good > 1:
        middle = (good + bad) // 2
        st.update(f"Isolating a conflict ({plural(bad - good, 'package')} left)")
        items, output = resolve(mig, [mig.requirement(s) for s in order[:middle]])
        if items is None:
            bad, text = middle, output
        else:
            good = middle
    return order[bad - 1], text


def missing_guards(mig: Migration, items: dict[str, Item]) -> dict[str, str]:
    """Constraints to add because the plan would break something on the target
    that works now. {constraint: why}"""
    guards: dict[str, str] = {}
    before = mig.before
    graph = Graph({n: d.requires for n, d in before.dists.items()}, before.env)
    asked = graph.closure(set(before.dists))
    for norm, dist in before.dists.items():
        if norm in items:
            continue                    # it gets replaced, with its requirements
        for req in needs(dist.requires, asked.get(norm, ()), before.env):
            item, there = items.get(req.norm), before.dists.get(req.norm)
            if (item is None or there is None or req.url or not req.spec.clauses
                    or req.spec.contains(item.version) or not req.spec.contains(there.version)):
                continue
            line = f"{req.name}{req.spec}"
            if line not in mig.guards:
                guards[line] = f"{dist.name} {dist.version} on the target needs {line}"
    return guards


# --------------------------------------------------------------------------
# Building
# --------------------------------------------------------------------------

BUILD_MANIFEST = ".paklibmigrate-wheels.json"


def read_manifest(folder: Path) -> dict[str, dict]:
    """Wheels this tool built into a wheelhouse: file name -> facts. Anything
    else in there was put there by someone else, and is not used."""
    try:
        data = json.loads((folder / BUILD_MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {name: facts for name, facts in data.items()
            if isinstance(facts, dict) and wheel_parts(name) and "/" not in name
            } if isinstance(data, dict) else {}


def reuse_build(mig: Migration, req: Req) -> bool:
    """Use a wheel built by an earlier run, if the wheelhouse has one for `req`."""
    if not mig.args.wheelhouse:
        return False
    folder = Path(mig.args.wheelhouse)
    best: tuple[Version, str] | None = None
    for name, facts in read_manifest(folder).items():
        norm, version = wheel_parts(name)
        if norm != req.norm or not req.spec.contains(str(version)):
            continue
        path = folder / name
        try:
            if path.is_symlink() or file_sha256(path) != facts.get("sha256"):
                continue
        except OSError:
            continue
        if best is None or best[0] < version:
            best = (version, name)
    if best is None:
        return False
    try:
        copy_private(folder / best[1], mig.build_dir / best[1])
    except OSError as exc:
        log(f"Could not reuse {best[1]}: {exc}")
        return False
    mig.reused.add(req.norm)
    mig.ui.note(f"using {best[1]} from the wheelhouse")
    log(f"Reusing built wheel {best[1]}")
    return True


def run_builds(mig: Migration) -> None:
    """Build what is waiting to be built, as far as that is allowed, and resolve
    again. New builds can turn up: each package is built or refused only once."""
    while True:
        waiting = [b for b in mig.builds.values()
                   if b.norm not in mig.built and b.norm not in mig.refused
                   and any(b.norm in s.waiting for s in mig.selected)]
        if not waiting:
            return
        waiting.sort(key=lambda b: b.norm)
        approve_builds(mig, waiting)
        for build in waiting:
            if build.norm not in mig.refused:
                build_one(mig, build)
        for sel in mig.with_how("build"):
            refused = next((n for n in sorted(sel.waiting) if n in mig.refused), None)
            if refused is not None:
                prefix = "" if refused == sel.norm else f"needs {mig.builds[refused].name}: "
                mig.drop(sel, prefix + mig.refused[refused])
            elif all(norm in mig.built for norm in sel.waiting):
                sel.waiting.clear()
                sel.how, sel.why = "wheel", ""
                sel.built = sel.norm in mig.built
        if mig.strict_stop():
            return
        solve(mig)


def approve_builds(mig: Migration, waiting: list[Build]) -> None:
    ui = mig.ui
    to_ask = []
    for build in waiting:
        policy = mig.build_policy(build.name)
        if policy == "no":
            mig.refused[build.norm] = build_refusal(build.name)
        elif policy == "ask":
            to_ask.append(build)
    if not to_ask:
        return
    ui.blank()
    ui.step("warn", f"{plural(len(to_ask), 'package')} must be built from source", YELLOW)
    for build in to_ask:
        users = sorted(build.for_names - {build.norm})
        why = f" (needed by {listing(users)})" if users else ""
        ui.always(f"    {build.requirement if not build.url else clean(build.requirement)}{why}")
    ui.note("building runs the package's own code on this machine")
    if not confirm(ui, f"\n{ui.g['bullet']} Build {'it' if len(to_ask) == 1 else 'them'}? (y/N): "):
        for build in to_ask:
            mig.refused[build.norm] = "needs a source build, which was declined"


def build_one(mig: Migration, build: Build) -> None:
    """`pip wheel` one package. Its build dependencies come as wheels only."""
    ui = mig.ui
    out = mig.ctx.new_dir("wheel")
    parts = ["wheel", "--no-deps", "--only-binary", ":all:", "--no-binary", build.norm,
             "--wheel-dir", str(out)]
    if mig.args.pre:
        parts.append("--pre")
    if mig.constraints is not None:
        parts += ["-c", str(mig.constraints)]
    with ui.status(f"Building {build.name}", live=mig.live) as st:
        res = online(mig, *parts, build.requirement, timeout=mig.args.timeout, stream=True,
                     guard=False)
        if mig.ctx.stopped:
            raise KeyboardInterrupt
        error = ""
        wheels = list(out.iterdir()) if out.is_dir() else []
        found = wheel_parts(wheels[0].name) if len(wheels) == 1 else None
        if not res.ok:
            error = res.message if res.rc == RC_TIMEOUT else build_error_line(res.err + res.out)
        elif found is None or found[0] != build.norm:
            error = f"the build produced {listing(w.name for w in wheels) or 'nothing'}"
        elif not all(Specifier(spec).contains(str(found[1])) for spec in build.specs):
            error = f"the build produced version {found[1]}"
        if error:
            mig.refused[build.norm] = f"build failed: {clip(error, 300)}"
            st.done(f"Could not build {build.name}: {error}", glyph="fail", color=RED)
            log(f"Build of {build.name} failed: {error}")
            return
        wheel = mig.build_dir / wheels[0].name
        os.chmod(wheels[0], 0o600)
        os.replace(wheels[0], wheel)
        mig.built[build.norm] = (str(found[1]), wheel)
        st.done(f"Built {build.name} {found[1]}")
    keep_wheel(mig, wheel, built=True)


# --------------------------------------------------------------------------
# The wheelhouse
# --------------------------------------------------------------------------

def check_wheelhouse(mig: Migration) -> None:
    """Make the --wheelhouse directory, and refuse one others could write to."""
    if not mig.args.wheelhouse:
        return
    folder = Path(mig.args.wheelhouse)
    if mig.ctx.read_only and not folder.exists():
        return
    try:
        for new in [path for path in (folder, *folder.parents) if not path.exists()][::-1]:
            new.mkdir(mode=0o700)
        info = folder.stat()
    except OSError as exc:
        raise Fatal(f"--wheelhouse: cannot use {folder}: {exc.strerror or exc}")
    if not stat.S_ISDIR(info.st_mode):
        raise Fatal(f"--wheelhouse: not a directory: {folder}")
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise Fatal(f"--wheelhouse: {folder} must belong to you, and be writable by you only",
                    shlex.join(["chmod", "go-w", str(folder)]))


def keep_wheel(mig: Migration, path: Path, built: bool = False) -> None:
    """Keep a copy of a verified wheel in the wheelhouse."""
    if not mig.args.wheelhouse or mig.ctx.read_only:
        return
    folder = Path(mig.args.wheelhouse)
    try:
        sha = file_sha256(path)
        kept = folder / path.name
        if kept.is_symlink() or not kept.is_file() or file_sha256(kept) != sha:
            copy_private(path, kept)
        if built:
            manifest = read_manifest(folder)
            manifest[path.name] = {"sha256": sha, "built": datetime.date.today().isoformat()}
            write_private(folder / BUILD_MANIFEST, json.dumps(manifest, indent=2) + "\n")
    except OSError as exc:
        mig.ui.warn(f"Could not keep {path.name} in the wheelhouse: {exc.strerror or exc}")
        log(f"Could not keep {path} in {folder}: {exc}")


# --------------------------------------------------------------------------
# Lock and download
# --------------------------------------------------------------------------

def users_of(mig: Migration, norm: str) -> list[Sel]:
    """The selected packages that `norm` is going to be installed for."""
    requires = {n: d.requires for n, d in mig.before.dists.items()}
    requires.update({n: item.requires for n, item in mig.items.items()})
    graph = Graph(requires, mig.before.env)
    return [sel for sel in mig.active()
            if norm in graph.closure({sel.norm: sel.spec.extras})]


def drop_file(mig: Migration, norm: str, why: str) -> list[Sel]:
    """Give up everything that needs the file for `norm`."""
    sels = users_of(mig, norm)
    name = mig.items[norm].name if norm in mig.items else norm
    for sel in sels:
        mig.drop(sel, why if sel.norm == norm else f"needs {name}: {why}")
    return sels


def stage(mig: Migration) -> None:
    """Collect every file to be installed in one private directory, verified."""
    ui = mig.ui
    todo: list[Item] = []
    for item in mig.items.values():
        if item.path is not None:
            continue
        local = mig.build_dir / item.filename
        if item.norm in mig.built or item.norm in mig.reused:
            if local.is_file() and not local.is_symlink():
                accept(mig, item, local)
                continue
        if mig.args.wheelhouse and item.sha256:
            # Only a file with the hash the index gives. What else may be in
            # the wheelhouse under that name is not trusted.
            kept = Path(mig.args.wheelhouse) / item.filename
            try:
                if not kept.is_symlink() and kept.is_file() and file_sha256(kept) == item.sha256:
                    accept(mig, item, kept)
                    continue
            except OSError:
                pass
        todo.append(item)
    if todo:
        with ui.status(f"Downloading {plural(len(todo), 'file')}", live=mig.live) as st:
            download(mig, todo)
            missing = [item for item in todo if item.path is None]
            size = sum(item.path.stat().st_size for item in todo if item.path)
            if not missing:
                st.done(f"Downloaded {plural(len(todo), 'file')} ({human_size(size)})")
            else:
                st.done(f"{plural(len(missing), 'file')} could not be downloaded",
                        glyph="warn", color=YELLOW)
    elif mig.items:
        ui.ok(f"All {plural(len(mig.items), 'file')} at hand, nothing to download")


def accept(mig: Migration, item: Item, path: Path) -> str:
    """Take `path` as the file for `item`. Returns what is wrong with it, or ""."""
    parts = wheel_parts(path.name)
    if parts is None or parts[0] != item.norm or parts[1].key != Version(item.version).key:
        return f"unexpected file {clean(path.name)}"
    staged = mig.stage_dir / path.name
    if staged != path:
        copy_private(path, staged)
    os.chmod(staged, 0o600)
    sha = file_sha256(staged)
    if item.sha256 and sha != item.sha256:
        staged.unlink()
        return "the file is not the one the index describes (its hash differs)"
    try:
        with zipfile.ZipFile(staged) as zf:
            zf.namelist()
    except (OSError, zipfile.BadZipFile) as exc:
        staged.unlink()
        return f"not a usable wheel: {exc}"
    item.sha256, item.path, item.filename = sha, staged, staged.name
    return ""


def download(mig: Migration, todo: list[Item]) -> None:
    """Download pinned versions, a few pip processes at a time."""
    jobs = min(mig.args.jobs, max(1, len(todo) // 4))
    chunks = [chunk for i in range(jobs) if (chunk := todo[i::jobs])]
    errors: dict[str, str] = {}
    fresh: dict[str, str] = {}
    lock = threading.Lock()

    def fetch(items: list[Item]) -> None:
        # Its own directory: what is in it afterwards is what this pip fetched.
        folder = mig.ctx.new_dir("download")
        parts = ["download", "--no-deps", "--only-binary", ":all:", "--dest", str(folder)]
        res = online(mig, *parts, *(item.pin for item in items),
                     timeout=mig.args.timeout * len(items))
        if mig.ctx.stopped:
            return
        by_name = {item.norm: item for item in items}
        for path in folder.iterdir():
            parts_of = wheel_parts(path.name)
            item = by_name.get(parts_of[0]) if parts_of else None
            if item is not None and item.path is None:
                wrong = accept(mig, item, path)
                with lock:
                    if wrong:
                        errors[item.norm] = wrong
                    else:
                        fresh[item.norm] = path.name
        remove_tree(folder)
        missing = [item for item in items if item.path is None and item.norm not in errors]
        if res.ok or not missing:
            for item in missing:
                with lock:
                    errors[item.norm] = "pip did not download it"
        elif len(items) == 1:
            if is_network_error(res):
                raise unreachable(res.err + res.out)
            with lock:
                errors[items[0].norm] = f"download failed: {first_error_line(res.message)}"
        else:
            # pip gives up at the first failure: the rest deserve a try.
            for item in missing:
                fetch([item])

    parallel(fetch, chunks, mig.args.jobs)
    if mig.ctx.stopped:
        raise KeyboardInterrupt
    for item in todo:
        if item.norm in fresh:
            keep_wheel(mig, item.path)
    for norm, why in errors.items():
        if not drop_file(mig, norm, why):
            raise Fatal(f"{mig.items[norm].pin}: {why}", "nothing was changed")


def relock(mig: Migration) -> None:
    """Work out, from the files at hand and at the same versions, what is still
    to be installed after some packages were dropped."""
    active = mig.active()
    if not active:
        mig.items = {}
        return
    pins = [item.pin for item in mig.items.values() if item.path is not None]
    if mig.pins is not None:
        pins += mig.pins.read_text(encoding="utf-8").splitlines()
    report = mig.ctx.new_file("report")
    res = mig.pip.run(
        mig.target.path, "install", "--dry-run", "--report", str(report), mig.site_flag(),
        "--only-binary", ":all:", "--no-index", "--find-links", str(mig.stage_dir),
        *(["--pre"] if mig.args.pre else []),
        "-c", str(mig.ctx.new_file("same", "\n".join(pins) + "\n")),
        *(mig.requirement(s) for s in active),
        timeout=set_timeout(mig.args, len(active)), offline=True)
    if mig.ctx.stopped:
        raise KeyboardInterrupt
    if not res.ok:
        raise Fatal(f"the packages that are left could not be locked again: "
                    f"{first_error_line(res.err or res.message)}", "nothing was changed")
    try:
        names = read_report(report)
    except (OSError, ValueError) as exc:
        raise Fatal(f"pip's report could not be used: {exc}", "nothing was changed")
    items = {}
    for norm, fresh in names.items():
        item = mig.items.get(norm)
        if item is None or item.path is None or Version(item.version) != Version(fresh.version):
            raise Fatal(f"locking again gave {fresh.pin}, which was not planned",
                        "nothing was changed")
        items[norm] = item
    mig.items = items


def lock_text(items: dict[str, Item]) -> str:
    return "".join(f"{item.pin} --hash=sha256:{item.sha256}\n"
                   for _, item in sorted(items.items()) if item.sha256)


def check_disk(mig: Migration) -> None:
    """Refuse to start what would fill the disk."""
    total = 0
    for item in mig.items.values():
        with zipfile.ZipFile(item.path) as zf:
            total += sum(info.file_size for info in zf.infolist())
    need = int(total * BYTECODE_FACTOR) + DISK_MARGIN
    places = []
    if not mig.args.no_rehearsal:
        places.append(("the rehearsal", mig.ctx.work))
    target = mig.new_venv or Path(mig.target.user_dir if mig.args.user else mig.target.purelib)
    places.append(("the target", target))
    for what, path in places:
        while not path.exists() and path != path.parent:
            path = path.parent
        free = shutil.disk_usage(path).free
        if free < need:
            raise Fatal(f"not enough disk space for {what}: {human_size(need)} needed, "
                        f"{human_size(free)} free on {path}", "nothing was changed")


def prepare_files(mig: Migration) -> None:
    """Lock and download. Ends with every file verified, or with fewer packages."""
    while mig.items:
        stage(mig)
        if all(item.path is not None for item in mig.items.values()):
            break
        if mig.strict_stop():
            return
        relock(mig)
    if mig.items:
        mig.lock_text = lock_text(mig.items)
        check_disk(mig)


# --------------------------------------------------------------------------
# Installing
# --------------------------------------------------------------------------

def install(mig: Migration, python: str, flags: list[str], patient: bool = False) -> Res:
    """Install the locked files, offline. The rehearsal and the real thing are
    this same command, and pip compares every file with the lock."""
    lock = mig.ctx.new_file("lock", mig.lock_text)
    return mig.pip.run(
        python, "install", "--no-index", "--find-links", str(mig.stage_dir), "--no-deps",
        "--only-binary", ":all:", "--require-hashes", *flags, "-r", str(lock),
        timeout=set_timeout(mig.args, len(mig.items)), stream=True, offline=True, patient=patient)


def target_flags(mig: Migration) -> list[str]:
    flags = [mig.site_flag()]
    if mig.target.managed and not mig.new_venv and mig.args.break_system_packages:
        flags.append("--break-system-packages")
    return flags


# --------------------------------------------------------------------------
# Rehearsal
# --------------------------------------------------------------------------

def rehearse(mig: Migration) -> None:
    """Install into a throwaway venv that also sees what the target has, look
    for new conflicts and import the packages. Whatever fails is dropped, and
    what is left is rehearsed again from the start."""
    ui = mig.ui
    while mig.items:
        ui.blank()
        ui.step("sync", f"Rehearsing {plural(len(mig.items), 'file')} in a throwaway venv", BLUE)
        python = rehearsal_venv(mig)
        with ui.status("Installing offline", live=mig.live) as st:
            res = install(mig, python, ["--no-user"])
            if mig.ctx.stopped:
                raise KeyboardInterrupt
            if res.ok:
                st.done(f"Installed {plural(len(mig.items), 'file')}")
            else:
                st.done(f"The rehearsal install failed: {first_error_line(res.message)}",
                        glyph="warn", color=YELLOW)
        if not res.ok:
            dropped = find_bad_files(mig, res)
        else:
            dropped = rehearsal_conflicts(mig, python)
            if not mig.args.no_import_check and not (dropped and mig.args.strict):
                dropped = rehearsal_imports(mig, python) or dropped
        remove_tree(Path(python).parent.parent.parent)
        if not dropped:
            mig.rehearsed = True
            return
        if mig.strict_stop():
            return
        relock(mig)
        mig.lock_text = lock_text(mig.items)


def rehearsal_venv(mig: Migration) -> str:
    """Make the throwaway venv. Returns its python."""
    target = mig.target
    path = mig.ctx.new_dir("rehearsal") / "venv"
    shared = target.system_site or not target.venv
    options = ["--without-pip"] + (["--system-site-packages"] if shared else [])
    res = make_venv(mig.ctx, target.path, path, *options)
    python = str(path / "bin" / "python")
    venv = probe_python(mig.ctx, python) if res.ok else None
    if venv is None:
        raise Fatal(f"could not make a venv to rehearse in: {first_error_line(res.message)}",
                    "skip it with --no-rehearsal", "nothing was changed")
    if target.venv:
        # A venv cannot be based on a venv, so the target's site-packages are
        # added behind the rehearsal's own.
        lines = [f"import site; site.addsitedir({d!r})\n" for d in target.site_dirs]
        write_private(Path(venv.purelib) / "_paklibmigrate_target.pth", "".join(lines))
    return python


def find_bad_files(mig: Migration, res: Res) -> list[Sel]:
    """The offline install failed. Find the files that cannot be installed."""
    dropped: list[Sel] = []
    with mig.ui.status("Finding the file that cannot be installed", live=mig.live):
        python = rehearsal_venv(mig)
        for item in list(mig.items.values()):
            lock = mig.ctx.new_file("lock", lock_text({item.norm: item}))
            one = mig.pip.run(python, "install", "--no-index", "--find-links",
                              str(mig.stage_dir), "--no-deps", "--only-binary", ":all:",
                              "--require-hashes", "--no-user", "-r", str(lock),
                              timeout=mig.args.timeout, offline=True)
            if mig.ctx.stopped:
                raise KeyboardInterrupt
            if not one.ok:
                dropped += drop_file(mig, item.norm,
                                     f"cannot be installed: {first_error_line(one.message)}")
    if not dropped:
        raise Fatal(f"the rehearsal install failed: {first_error_line(res.message)}",
                    "nothing was changed")
    return dropped


def rehearsal_conflicts(mig: Migration, python: str) -> list[Sel]:
    """Drop what would break something that works on the target now."""
    ui = mig.ui
    with ui.status("Checking dependencies", live=mig.live) as st:
        after = pip_check(mig.pip, python)
        if after is None:
            if mig.ctx.stopped:
                raise KeyboardInterrupt
            st.done("Could not check dependencies: pip check failed", glyph="warn", color=YELLOW)
            return []
        if mig.baseline is None:
            st.done("Could not tell which dependency conflicts are new: pip check failed "
                    "on the target", glyph="warn", color=YELLOW)
            return []
        fresh = new_conflicts(mig.baseline, after)
        if not fresh:
            st.done("No new dependency conflicts")
            return []
        st.done(f"{plural(len(fresh), 'new dependency conflict')}", glyph="warn", color=YELLOW)
    dropped: list[Sel] = []
    for line in fresh:
        ui.warn(line)
        m = CHECK_LINE_RE.match(line)
        name = normalize_name(m["name"]) if m else normalize_name(line.split(" ")[0])
        culprit = name
        if m and name not in mig.items:
            # Something on the target: what breaks it is the package it needs.
            needed = re.match(_NAME, m["req"])
            culprit = normalize_name(needed.group()) if needed else ""
        if culprit in mig.items:
            dropped += drop_file(mig, culprit, f"dependency conflict: {line}")
    return dropped


IMPORT_SCRIPT = one_line('''
import importlib, importlib.util, json, os, site, sys, sysconfig
names, user = json.loads(sys.argv[1])
if user:
    known = set(sys.path)
    site.addsitedir(user)
    added = [p for p in sys.path if p not in known]
    lib = sysconfig.get_path("purelib")
    rest = [p for p in sys.path if p in known]
    at = rest.index(lib) + (sys.prefix != sys.base_prefix) if lib in rest else len(rest)
    sys.path[:] = rest[:at] + added + rest[at:]
out = os.dup(1)
def say(name, error, there):
    os.write(out, ("\\nPLM " + json.dumps([name, error, there]) + "\\n").encode())
for name in names:
    try:
        there = importlib.util.find_spec(name.split(".")[0]) is not None
    except BaseException:
        there = False
    say(name, "the interpreter crashed or exited", there)
    try:
        importlib.import_module(name)
        error = ""
    except BaseException as exc:
        error = (type(exc).__name__ + ": " + str(exc).strip()).split("\\n")[0][:300]
        missing = isinstance(exc, ModuleNotFoundError) and exc.name
        there = there and not (missing and (name + ".").startswith(missing + "."))
    say(name, error, there)
os._exit(0)
''')


def try_imports(ctx: Ctx, python: str, names: list[str], user: str,
                existing: bool = False) -> dict[str, str]:
    """Import each module in a child. {name: error}, "" for one that worked. With
    `existing`, only a module that is there can have an error."""
    cmd = isolated(python, IMPORT_SCRIPT, json.dumps([names, user]))
    res = run(ctx, cmd, timeout=IMPORT_TIMEOUT)
    results: dict[str, str] = {}
    for line in res.out.split("\n"):
        if line.startswith("PLM "):
            try:
                name, error, there = json.loads(line[4:])
                results[str(name)] = clean(str(error)) if there or not existing else ""
            except (ValueError, TypeError):
                continue
    if res.rc == RC_TIMEOUT:
        for name, error in results.items():
            if error.startswith("the interpreter crashed"):
                results[name] = f"did not finish importing in {IMPORT_TIMEOUT}s"
    for name in names:
        results.setdefault(name, "" if results or existing else first_error_line(res.message))
    return results


def import_names(wheel: Path) -> list[str]:
    """The modules a wheel is for. Empty when there is nothing to import."""
    with zipfile.ZipFile(wheel) as zf:
        files = zf.namelist()
        declared = []
        for name in files:
            if name.endswith(".dist-info/top_level.txt") and name.count("/") == 1:
                if zf.getinfo(name).file_size < 65536:
                    declared = zf.read(name).decode("utf-8", "replace").split()
    modules: set[str] = set()
    packages: set[str] = set()          # directories that have an __init__
    for name in files:
        parts = name.split("/")
        if parts[0].endswith(".data"):
            if len(parts) < 3 or parts[1] not in ("purelib", "platlib"):
                continue
            parts = parts[2:]
        stem, dot, ext = parts[-1].partition(".")
        if parts[0].endswith(".dist-info") or not dot or not (
                ext == "py" or ext == "so" or ext.endswith(".so")):
            continue
        path = [*parts[:-1], stem]
        if not all(part.isidentifier() for part in path) or stem == "__main__":
            continue
        if stem == "__init__":
            if len(path) > 1:
                packages.add(".".join(path[:-1]))
        else:
            modules.add(".".join(path))
    top: dict[str, list[str]] = {}
    for dotted in sorted(packages | modules, key=lambda d: (d.count("."), d)):
        first = dotted.partition(".")[0]
        # The shallowest name that is a module or a real package: a namespace
        # package imports without error whatever is, or is not, in it.
        if not any(dotted.startswith(f"{known}.") for known in top.get(first, ())):
            top.setdefault(first, []).append(dotted)
    wanted = [first for first in dict.fromkeys(declared) if first in top] or sorted(top)
    names = [dotted for first in wanted for dotted in top[first]
             if not any(part.startswith("_") or part in NOT_FOR_IMPORT
                        for part in dotted.split("."))]
    return names[:MAX_IMPORTS]


def rehearsal_imports(mig: Migration, python: str) -> list[Sel]:
    """Import every selected package. One that fails here but works on the
    source is a regression, and is dropped."""
    ui, ctx = mig.ui, mig.ctx
    jobs: list[tuple[Sel, list[str]]] = []
    for sel in mig.active():
        item = mig.items.get(sel.norm)
        if item is not None:
            try:
                names = import_names(item.path)
            except (OSError, zipfile.BadZipFile, KeyError):
                names = []
            if names:
                jobs.append((sel, names))
    if not jobs:
        return []
    user = "" if mig.target.venv else mig.target.user_site
    with ui.progress(len(jobs), "importing", live=mig.live) as bar:
        bar.set_current("importing")
        results = parallel(lambda job: (job[0], try_imports(ctx, python, job[1], user)),
                           jobs, mig.args.jobs, on_done=lambda _: bar.advance())
    if mig.ctx.stopped:
        raise KeyboardInterrupt
    failing = [(sel, {name: error for name, error in found.items() if error})
               for sel, found in results]
    failing = [(sel, errors) for sel, errors in failing if errors]
    on_source = parallel(lambda job: source_imports(mig, *job), failing, mig.args.jobs)
    if mig.ctx.stopped:
        raise KeyboardInterrupt
    dropped: list[Sel] = []
    for (sel, errors), known in zip(failing, on_source):
        worse = {name: error for name, error in errors.items() if not known.get(name)}
        if not worse:
            name, error = next(iter(errors.items()))
            ui.note(f"{sel.name}: cannot be imported, but neither can it on the source "
                    f"({error})")
            log(f"Import failure on both sides: {sel.name}: {error}")
            continue
        name, error = next(iter(worse.items()))
        mig.import_failures.append((sel.name, f"import {name}: {error}"))
        mig.drop(sel, f"import {name} failed: {error}")
        dropped.append(sel)
        ui.warn(f"{sel.name}: import {name} failed: {error}")
    ui.ok(f"{plural(len(jobs) - len(failing), 'package')} imported")
    return dropped


def source_imports(mig: Migration, sel: Sel, errors: dict[str, str]) -> dict[str, str]:
    """The same imports on the source, to tell a regression from a package that
    never could be imported. A module the source does not have says nothing."""
    if mig.source is None:
        return {}
    return try_imports(mig.ctx, mig.source.path, list(errors),
                       "" if mig.source.venv else mig.source.user_site, existing=True)


# --------------------------------------------------------------------------
# Changing the target
# --------------------------------------------------------------------------

def write_rollback(mig: Migration) -> None:
    """Record how to undo the run, before it changes anything (more)."""
    added, changed = [], []
    planned = [(item.name, item.version) for _, item in sorted(mig.items.items())]
    for name, version in dict.fromkeys(planned + mig.developed):
        there = mig.before.dists.get(normalize_name(name))
        # A release of the same version makes way for an editable all the same.
        editable = (name, version) in mig.developed
        if parse_version(version) is None:
            continue
        if there is None:
            added.append({"name": name, "version": version})
        elif (editable or there.version != version) and parse_version(there.version) is not None:
            changed.append({"name": name, "from": there.version, "to": version,
                            "editable": editable})
    data = {
        "version": VERSION,
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "python": mig.target_path,
        "target_version": mig.target.version,
        "implementation": mig.target.implementation,
        "free_threaded": mig.target.free_threaded,
        "source": {"path": mig.source_path, "version": mig.source_version},
        "new_venv": str(mig.new_venv) if mig.new_venv else "",
        "user": mig.args.user,
        "break_system_packages": "--break-system-packages" in target_flags(mig),
        "added": added,
        "changed": changed,
    }
    path = mig.rollback
    while path is None:
        # UTC: the newest must sort last when the clocks go back, too.
        stamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
        path = HOME / f".paklibmigrate_rollback_{stamp}.json"
        if path.exists():
            path = None                 # two runs in one second
            pause(0.2)
    try:
        write_private(path, json.dumps(data, indent=2) + "\n")
    except OSError as exc:
        raise Fatal(f"could not write the rollback file {path}: {exc.strerror or exc}",
                    "nothing was changed: a run that cannot be undone is not started")
    log(f"Rollback file written: {path}")
    if mig.rollback is None:
        prune_rollbacks(mig.ui, path)
    mig.rollback = path


def make_new_venv(mig: Migration) -> None:
    """Create the --new-venv, and make it the target."""
    path = check_new_venv(mig.new_venv)
    mig.made_venv = True
    with mig.ui.status(f"Creating {path}", live=mig.live) as st:
        res = make_venv(mig.ctx, mig.maker.path, path)
        if not res.ok and not mig.ctx.stopped:
            # No ensurepip: the driver pip does not need one in there.
            res = make_venv(mig.ctx, mig.maker.path, path, "--without-pip")
        if mig.ctx.stopped:
            raise KeyboardInterrupt
        venv = probe_python(mig.ctx, mig.target_path) if res.ok else None
        if venv is None:
            raise Fatal(f"could not create {path}: {first_error_line(res.message)}",
                        "nothing else was changed")
        st.done(f"Created {path} ({venv.label})")
    log(f"Created venv {path}")
    mig.target = venv


def apply(mig: Migration) -> None:
    """Install what was rehearsed into the target."""
    ui = mig.ui
    if mig.new_venv:
        make_new_venv(mig)
        mig.before = take_inventory(mig.ctx, mig.target)
    else:
        now = take_inventory(mig.ctx, mig.target)
        if now.versions() != mig.before.versions():
            raise Fatal("the target changed while this run was being prepared",
                        "run it again", "nothing was changed by this run")
    write_rollback(mig)
    ui.ok(f"Rollback file: {mig.rollback}")
    mig.changing = mig.changed_target = True
    with ui.status(f"Installing {plural(len(mig.items), 'file')} into {mig.target_path}",
                   live=mig.live) as st:
        res = install(mig, mig.target.path, target_flags(mig), patient=True)
        if mig.ctx.stopped:
            raise KeyboardInterrupt
        if res.ok:
            st.done(f"Installed {plural(len(mig.items), 'file')}")
        else:
            st.done(f"The install failed: {first_error_line(res.message)}",
                    glyph="fail", color=RED)
            log(f"Install failed: {res.message}")
    verify(mig, "" if res.ok else first_error_line(res.message))
    mig.changing = False


def verify(mig: Migration, error: str) -> None:
    """Find out what is really installed now."""
    ui = mig.ui
    mig.migrated, mig.dependencies = [], []
    with ui.status("Verifying", live=mig.live) as st:
        now = take_inventory(mig.ctx, mig.target)
        after = pip_check(mig.pip, mig.target.path)
        if mig.ctx.stopped:
            raise KeyboardInterrupt
        mig.conflicts = after or []
        mig.new_conflicts = [] if mig.baseline is None else new_conflicts(mig.baseline, after)
        wrong = 0
        selected = {sel.norm: sel for sel in mig.active()}
        for norm, item in sorted(mig.items.items()):
            there = now.dists.get(norm)
            good = there is not None and (parse_version(there.version) == Version(item.version))
            sel = selected.get(norm)
            was = mig.have.dists[norm].version if norm in mig.have.dists else ""
            if good and sel is not None:
                mig.migrated.append((sel.name, sel.source_version, item.version))
                log(f"Migrated: {sel.name} {sel.source_version} -> {item.version}")
            elif good:
                mig.dependencies.append((item.name, was, item.version))
            else:
                wrong += 1
                have = f"{there.version} is installed" if there else "not installed"
                why = error or f"expected {item.version}, {have}"
                if sel is not None:
                    mig.drop(sel, f"install failed: {why}")
                else:
                    mig.new_conflicts.append(f"{item.pin}: {why}")
        if wrong:
            st.done(f"{plural(wrong, 'package')} not installed as planned", glyph="fail", color=RED)
        else:
            st.done(f"{plural(len(mig.items), 'package')} installed at the planned versions")
    if after is None:
        ui.warn("Could not verify dependencies: pip check failed.")
    for line in mig.new_conflicts:
        ui.warn(f"New conflict: {line}")
        log(f"NEW CONFLICT: {line}")
    mig.verified = True


def editable_problem(dist: Dist) -> str:
    """Why an editable cannot be installed from its project again, or ""."""
    path = Path(dist.editable)
    if not path.is_absolute() or not path.is_dir():
        return f"its project is not there any more: {clean(dist.editable)}"
    if not any((path / name).is_file() for name in ("pyproject.toml", "setup.py")):
        return f"no pyproject.toml or setup.py in {clean(dist.editable)}"
    return ""


def install_editables(mig: Migration) -> None:
    """`pip install -e` the source's editable projects on the target."""
    ui, args = mig.ui, mig.args
    if not args.editables or not mig.editables:
        return
    ui.blank()
    ui.step("up", f"Installing {plural(len(mig.editables), 'editable project')}", BLUE)
    for dist in mig.editables:
        why = editable_problem(dist)
        if not why:
            # In the rollback file before it is installed, so that an interrupted
            # install can be undone too.
            mig.developed.append((dist.name, dist.version))
            write_rollback(mig)
            mig.changing = mig.changed_target = True
            with ui.status(f"pip install -e {dist.editable}", live=mig.live) as st:
                # What it needs is selected and migrated like everything else.
                res = online(mig, "install", "--no-deps", "--only-binary", ":all:",
                             *target_flags(mig), "-e", dist.editable, timeout=args.timeout,
                             stream=True, patient=True, guard=False)
                if mig.ctx.stopped:
                    raise KeyboardInterrupt
                if res.ok:
                    st.done(f"Installed {dist.name} from {dist.editable}")
                else:
                    why = build_error_line(res.err + res.out)
                    st.done(f"Could not install {dist.name}: {why}", glyph="fail", color=RED)
            there = take_inventory(mig.ctx, mig.target).dists.get(dist.norm)
            if not why:
                version = there.version if there is not None else dist.version
                mig.migrated.append((dist.name, dist.version, version))
                if version != dist.version:     # the project has moved on
                    mig.developed.append((dist.name, version))
                    write_rollback(mig)
            mig.changing = False
        if why:
            mig.failures.append((dist.name, why))
            log(f"FAILED: editable {dist.name}: {why}")
    if mig.changed_target and mig.baseline is not None:
        after = pip_check(mig.pip, mig.target.path)
        mig.conflicts = after or []
        for line in new_conflicts(mig.baseline, after):
            if line not in mig.new_conflicts:
                mig.new_conflicts.append(line)
                ui.warn(f"New conflict: {line}")
                log(f"NEW CONFLICT: {line}")


def reconcile(mig: Migration) -> None:
    """Account for everything the source has."""
    now = take_inventory(mig.ctx, mig.target) if mig.changed_target else mig.before
    requires = {norm: (dist.name, dist.requires) for norm, dist in now.dists.items()}
    if not mig.changed_target:          # as planned
        requires.update({norm: (i.name, i.requires) for norm, i in mig.items.items()})
    there = set(requires)
    asked = Graph({n: reqs for n, (_, reqs) in requires.items()}, now.env)
    wanted = {req.norm: requires[norm][0] for norm, extras in asked.closure(there).items()
              for req in needs(requires[norm][1], extras, now.env)}
    mig.not_selected = [name for name in mig.not_selected if normalize_name(name) not in there]
    settled = {normalize_name(name) for name, _ in mig.skipped}
    settled |= {sel.norm for sel in mig.selected} | there
    settled |= {normalize_name(name) for name in mig.not_selected}
    settled |= {dist.norm for dist in mig.editables}
    graph = Graph({n: d.requires for n, d in mig.have.dists.items()}, mig.have.env)
    lost_with: dict[str, str] = {}
    gone = [(sel.norm, sel.name) for sel in mig.with_how("problem")]
    gone += [(normalize_name(name), name) for name, _ in mig.skipped
             if normalize_name(name) not in {dist.norm for dist in mig.editables}]
    for norm, name in gone:
        for needed in graph.closure({norm}):
            lost_with.setdefault(needed, name)
    for sel in mig.with_how("build"):       # a plan: whether they are built is open
        settled |= set(graph.closure({sel.norm}))
    unselected = graph.closure({normalize_name(name) for name in mig.not_selected})
    for norm, dist in sorted(mig.have.dists.items()):
        if norm in settled:
            continue
        if norm in wanted:
            mig.missing.append((dist.name, wanted[norm]))
        elif norm in lost_with:
            mig.lost.append((dist.name, lost_with[norm]))
        elif norm in unselected:
            mig.not_selected.append(dist.name)
        else:
            mig.no_longer_needed.append(dist.name)


def follow_ups(mig: Migration) -> list[str]:
    """Commands left for the user. Printed, never run."""
    lines = []
    python = shlex.quote(mig.target_path)
    names = {normalize_name(name) for name, _, _ in (*mig.migrated, *mig.dependencies)}
    if not mig.args.editables:
        for dist in mig.editables:
            lines.append(f"{python} -m pip install -e {shlex.quote(clean(dist.editable))}")
    for name, shown in mig.urls:
        lines.append(f"{name} came from {shown}")
    if "playwright" in names:
        lines.append(f"{python} -m playwright install")
    if "ipykernel" in names:
        lines.append(f"{python} -m ipykernel install --user "
                     f"--name python{mig.target.short} --display-name 'Python {mig.target.short}'")
    return lines


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------

PLAN_HOW = {"wheel": GREEN, "build": YELLOW, "already": GREY, "problem": RED,   # in this order
            "editable": YELLOW, "skipped": GREY}


def plan_rows(mig: Migration) -> list[dict]:
    """The plan, as --json prints it and show_plan() draws it."""
    rows = []
    for sel in mig.selected:
        older = bool(sel.target_version) and sel.older
        notes = list(sel.notes)
        if older and sel.how != "problem":
            notes.append("arrives older" if sel.how != "already" else "older on the target")
        source, target = parse_version(sel.source_version), parse_version(sel.target_version)
        if source and target and source.is_pre and target.is_pre and source < target:
            notes.append("a newer pre-release")
        rows.append({
            "name": sel.name, "source_version": sel.source_version,
            "target_version": sel.target_version if sel.how != "problem" else "",
            "spec": clean(sel.url) or str(sel.spec), "how": sel.how, "reason": sel.why,
            "notes": notes, "older": older,
        })
    others = [(dist.name, "problem" if problem else "editable",
               problem or f"pip install -e {clean(dist.editable)}")
              for dist in mig.pending_editables() for problem in [editable_problem(dist)]]
    for name, how, why in others + [(name, "skipped", why) for name, why in mig.skipped]:
        known = mig.have.dists.get(normalize_name(name))
        rows.append({"name": name, "source_version": known.version if known else "",
                     "target_version": "", "spec": "", "how": how, "reason": why,
                     "notes": [], "older": False})
    return rows


def dependency_items(mig: Migration) -> list[Item]:
    names = {sel.norm for sel in mig.active()}
    return [item for norm, item in sorted(mig.items.items()) if norm not in names]


def show_plan(mig: Migration) -> None:
    ui = mig.ui
    ui.blank()
    ui.step("search", f"Plan: {plural(len(mig.selected), 'selected package')}", BLUE)
    rows = []
    order = list(PLAN_HOW)
    for row in sorted(plan_rows(mig), key=lambda r: (order.index(r["how"]),
                                                     normalize_name(r["name"]))):
        how = "already there" if row["how"] == "already" else row["how"]
        if row["reason"]:
            how += f": {row['reason']}"
        rows.append([
            ui.c(row["name"], BOLD),
            ui.c(clean(row["source_version"]) or ("" if how.startswith("skipped") else "?"), GREY),
            ui.c(row["target_version"], YELLOW if row["older"] else GREEN),
            ui.c(how, PLAN_HOW[row["how"]])
            + (f" ({', '.join(row['notes'])})" if row["notes"] else ""),
        ])
        if ui.quiet and row["how"] == "problem":
            ui.error(f"{row['name']}: {row['reason']}")
    ui.table(["Package", "Source", "Target", "How"], rows)
    deps = dependency_items(mig)
    counts = [f"{len(mig.active())} to migrate"]
    if deps:
        counts.append(f"{len(deps)} dependenc{'y' if len(deps) == 1 else 'ies'}")
    for how, word in (("build", "to build"), ("already", "already there"),
                      ("problem", "cannot be migrated")):
        if mig.with_how(how):
            counts.append(f"{len(mig.with_how(how))} {word}")
    if mig.pending_editables():
        counts.append(plural(len(mig.pending_editables()), "editable project"))
    if mig.skipped:
        counts.append(f"{len(mig.skipped)} skipped")
    if mig.not_selected:
        counts.append(f"{len(mig.not_selected)} not selected")
    ui.note(", ".join(counts))
    older = [sel.name for sel in mig.active() if sel.target_version and sel.older]
    if older:
        ui.warn(f"{plural(len(older), 'package')} would arrive older than on the source: "
                f"{listing(older)}")

    def moves(items: list[Item], where: Inventory) -> list[str]:
        return [f"{item.name} {where.dists[item.norm].version} {ui.g['arrow']} {item.version}"
                for item in items if item.norm in where.dists]

    older_deps = moves([item for item in deps if item.norm in mig.have.dists and is_older(
        item.version, mig.have.dists[item.norm].version)], mig.have)
    if older_deps:
        ui.note(f"dependencies that arrive older than on the source: {listing(older_deps)}")
    replaced = moves([item for _, item in sorted(mig.items.items())], mig.before)
    if replaced:
        ui.note(f"replaced on the target: {listing(replaced)}")


def build_record(mig: Migration, exit_code: int) -> dict:
    """The history record of a run, and what --json and --summary-json print."""
    return {
        "version": VERSION,
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "source": {"path": mig.source_path, "version": mig.source_version},
        "python": mig.target_path,
        "target_version": mig.target.version if mig.target else "",
        "installer": "pip",
        "scope": mig.args.scope,
        "versions": mig.args.versions,
        "rehearsed": mig.rehearsed,
        "selected": [s.name for s in mig.selected],
        "migrated": [{"name": n, "from": a, "to": b} for n, a, b in mig.migrated],
        "dependencies": [{"name": n, "from": a, "to": b} for n, a, b in mig.dependencies],
        "already": [s.name for s in mig.with_how("already")],
        "skipped": [{"name": n, "reason": r} for n, r in mig.skipped],
        "not_selected": mig.not_selected,
        "failures": [{"name": n, "error": e} for n, e in mig.all_failures()],
        "conflicts": mig.conflicts,
        "new_conflicts": mig.new_conflicts,
        "import_failures": [{"name": n, "error": e} for n, e in mig.import_failures],
        "no_longer_needed": mig.no_longer_needed,
        "lost": [{"name": n, "with": w} for n, w in mig.lost],
        "missing": [{"name": n, "needed_by": w} for n, w in mig.missing],
        "rollback": str(mig.rollback) if mig.rollback else "",
        "elapsed_secs": round(time.monotonic() - mig.start, 1),
        "interrupted": mig.interrupted,
        "dry_run": mig.args.dry_run,
        "exit_code": exit_code,
    }


def plan_record(mig: Migration, exit_code: int) -> dict:
    """--json: the record, plus the plan."""
    record = build_record(mig, exit_code)
    record["plan"] = plan_rows(mig)
    record["strict_stop"] = mig.strict_stop()       # a real run would change nothing
    record["dependencies"] = [{
        "name": item.name,
        "from": mig.have.dists[item.norm].version if item.norm in mig.have.dists else "",
        "to": item.version,
    } for item in dependency_items(mig)]
    return record


def write_json(payload) -> None:
    try:
        json.dump(payload, sys.stdout, indent=2)
        sys.stdout.write("\n")
        sys.stdout.flush()
    except OSError:
        silence_stream(sys.stdout)


def summary_panel(mig: Migration, exit_code: int) -> None:
    ui = mig.ui
    failed = len(mig.all_failures())
    if mig.interrupted:
        title, color = "Interrupted", YELLOW
    elif exit_code == EXIT_FATAL:
        title, color = "Stopped", RED
    elif mig.undone:
        title, color = "Undone", YELLOW
    elif failed:
        title, color = ("Completed, but not everything was migrated"
                        if mig.changed_target else "Nothing was changed"), YELLOW
    elif mig.new_conflicts:
        title, color = "Done, with new dependency conflicts", YELLOW
    else:
        title, color = ("Done" if mig.changed_target else "Nothing to migrate"), GREEN

    def row(label: str, value: str, value_color: str = "") -> str:
        return f"{ui.c(pad(label, 18), GREY)}{ui.c(value, value_color)}"

    lines = [row("From", f"{mig.source_path}{' (' + mig.source_version + ')' if mig.source_version else ''}"),
             row("To", f"{mig.target_path} ({mig.target.version})" if mig.target else "?"),
             row("Migrated", str(len(mig.migrated)), GREEN if mig.migrated else "")]
    if mig.dependencies:
        lines.append(row("Dependencies", str(len(mig.dependencies))))
    if mig.with_how("already"):
        lines.append(row("Already there", str(len(mig.with_how("already")))))
    lines.append(row("Failed", str(failed), RED if failed else ""))
    for label, items, tint in (("Skipped", mig.skipped, YELLOW),
                               ("Not selected", mig.not_selected, ""),
                               ("No longer needed", mig.no_longer_needed, ""),
                               ("Lost", mig.lost, YELLOW),
                               ("New conflicts", mig.new_conflicts, YELLOW)):
        if items:
            lines.append(row(label, str(len(items)), tint))
    if mig.changed_target and not mig.rehearsed:
        lines.append(row("Rehearsed", "no", YELLOW))
    if mig.rollback is not None:
        lines.append(row("Rollback", str(mig.rollback)))
    lines.append(row("Elapsed", human_time(time.monotonic() - mig.start)))
    if _log_enabled:
        lines.append(row("Log", str(LOG_PATH)))
    ui.blank()
    ui.panel(title, lines, color=color)


def show_failures(mig: Migration) -> None:
    ui = mig.ui
    failures = mig.all_failures()
    if not failures:
        return
    if ui.quiet:
        # --quiet still owes the caller its warnings and errors.
        for name, why in failures:
            ui.error(f"{name}: {why}")
        return
    ui.blank()
    ui.step("warn", "Not migrated", YELLOW)
    ui.table(["Package", "Why"], [[ui.c(n, BOLD), e or "unknown error"] for n, e in failures])


def show_missing(mig: Migration) -> None:
    if mig.missing:
        mig.ui.warn("missing on the target, where something needs it: "
                    + listing((f"{name} ({user})" for name, user in mig.missing), 12))


def show_reconciliation(mig: Migration) -> None:
    ui = mig.ui
    if mig.no_longer_needed:
        ui.note(f"no longer needed (dependencies nothing on the target needs): "
                f"{listing(mig.no_longer_needed, 12)}")
    if mig.lost:
        ui.warn("lost with a package that was not migrated: "
                + listing((f"{name} ({cause})" for name, cause in mig.lost), 12))
    show_missing(mig)
    todo = follow_ups(mig)
    if todo:
        ui.blank()
        ui.step("note", "Left for you to do", BLUE)
        for line in todo:
            ui.command(line)
    ui.note("the source was not changed")


def finish(mig: Migration, exit_code: int) -> int:
    """The last word on a run: one history record, the summary, the notification."""
    args = mig.args
    for name, why in mig.failures:
        log(f"Not migrated: {name}: {why}")
    log(f"Run complete: {len(mig.migrated)} migrated, {len(mig.dependencies)} dependencies, "
        f"{len(mig.all_failures())} failed, "
        f"{len(mig.new_conflicts)} new conflict(s), "
        f"elapsed {time.monotonic() - mig.start:.1f}s, exit {exit_code}")
    record = build_record(mig, exit_code)
    if mig.undo_file:
        record["undo"] = mig.undo_file
    if mig.undone:
        record["undone"] = True
    if args.log_json and not args.dry_run and args.export is None:
        write_history(record)
    if args.json:
        pass                            # the plan, or nothing, is already out
    elif args.summary_json:
        write_json(record)
    if args.notify and not mig.ctx.read_only:
        failed = len(mig.all_failures())
        if mig.interrupted:
            text = "Run interrupted."
        elif exit_code == EXIT_FATAL:
            text = "Stopped by an error. Check the log."
        elif mig.undo_file:
            text = "Undo finished."
        elif failed:
            text = f"{len(mig.migrated)} migrated, {failed} not. Check the log."
        elif mig.new_conflicts:
            text = f"{len(mig.migrated)} migrated, {len(mig.new_conflicts)} new conflict(s)."
        else:
            text = f"{plural(len(mig.migrated), 'package')} migrated."
        send_notification(mig.ctx, "PakLibMigrate", text)
    return exit_code


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------

def parse_overrides(specs: list[str]) -> dict[str, Req]:
    """--spec values by normalized name. ValueError for a bad one."""
    overrides = {}
    for text in specs:
        req = Req(text)
        if req.url or req.marker or not valid_name(req.name):
            raise ValueError(f"not a name with a version specifier: {text!r}")
        overrides[req.norm] = req
    return overrides


def export_path(text: str) -> Path:
    return Path(os.path.abspath(os.path.expanduser(text)))


def write_output(flag: str, text: str, content: str) -> Path:
    path = export_path(text)
    try:
        if path.is_dir():
            raise OSError(0, "is a directory")
        write_private(path, content)
    except OSError as exc:
        raise Fatal(f"{flag}: could not write {path}: {exc.strerror or exc}")
    log(f"Wrote {path}")
    return path


def export_requirements(mig: Migration) -> None:
    lines = [f"# Packages of {mig.source_path}"
             + (f" (Python {mig.source_version})" if mig.source_version else ""),
             f"# Written by PakLibMigrate {VERSION}, --scope {mig.args.scope} "
             f"--versions {mig.args.versions}"]
    lines += [f"{sel.name} @ {sel.url}" if sel.url else str(sel.spec) for sel in mig.selected]
    lines += [f"# skipped: {clean(name)}: {why}" for name, why in mig.skipped]
    path = write_output("--export", mig.args.export, "\n".join(lines) + "\n")
    mig.ui.ok(f"Wrote {plural(len(mig.selected), 'requirement')} to {path}")


def write_lock_file(mig: Migration) -> None:
    if mig.args.lock_file is None:
        return
    lines = [f"# {mig.source_path} to {mig.target.label}, resolved by PakLibMigrate {VERSION}"]
    text = lock_text(mig.items)
    unpinned = [item.pin for item in mig.items.values() if not item.sha256]
    lines += [f"# no hash from the index: {pin}" for pin in unpinned]
    lines += [f"# not resolved, has to be built: {s.name}" for s in mig.with_how("build")]
    lines += [f"# cannot be migrated: {s.name}: {s.why}" for s in mig.with_how("problem")]
    path = write_output("--lock-file", mig.args.lock_file, "\n".join(lines) + "\n" + text)
    mig.ui.ok(f"Wrote {plural(len(mig.items) - len(unpinned), 'pin')} to {path}")


def show_commands(mig: Migration) -> None:
    """--dry-run: what a real run would do from here."""
    ui, pip, target = mig.ui, mig.pip, mig.target

    def would(cmd: list[str]) -> None:
        ui.command(f"[dry-run] {redact(shlex.join(cmd))}")
        log(f"AUDIT: {shlex.join(cmd)} -> exit 0 (dry-run, not executed)")

    ui.blank()
    ui.step("note", "Commands a real run would use", BLUE)
    for build in sorted(mig.builds.values(), key=lambda b: b.norm):
        if build.norm not in mig.built:
            would(pip.cmd(target.path, "wheel", "--no-deps", "--only-binary", ":all:",
                          "--no-binary", build.norm, "--wheel-dir", "WHEELS", build.requirement))
    if mig.items:
        would(pip.cmd(target.path, "download", "--no-deps", "--only-binary", ":all:",
                      "--dest", "FILES", *(item.pin for item in mig.items.values())))
    lock = ["install", "--no-index", "--find-links", "FILES", "--no-deps", "--only-binary",
            ":all:", "--require-hashes"]
    if mig.items or mig.builds:
        if not mig.args.no_rehearsal:
            would([target.path, "-I", "-m", "venv", "--without-pip", "REHEARSAL"])
            would(pip.cmd("REHEARSAL/bin/python", *lock, "--no-user", "-r", "LOCK"))
            would(pip.cmd("REHEARSAL/bin/python", "check"))
        if mig.new_venv:
            would([mig.maker.path, "-I", "-m", "venv", str(mig.new_venv)])
        would(pip.cmd(mig.target_path, *lock, *target_flags(mig), "-r", "LOCK"))
    if mig.args.editables:
        for dist in mig.editables:
            would(pip.cmd(mig.target_path, "install", *target_flags(mig), "-e", dist.editable))


def migrate(ctx: Ctx, start: float) -> int:
    """One run, from its first look at the interpreters to its history record."""
    mig = Migration(ctx, start)
    ui = ctx.ui
    try:
        code = pipeline(mig)
    except KeyboardInterrupt:
        mig.interrupted = True
        ctx.finishing = True
        code = EXIT_INTERRUPT
        ui.blank()
        log("Run interrupted.")
        if mig.changed_target:
            after_interrupt(mig)
        elif mig.made_venv and mig.new_venv.exists():
            ui.warn(f"Interrupted — {mig.new_venv} was left behind, without packages. "
                    f"It can be deleted.")
        else:
            ui.warn("Interrupted — nothing was changed.")
    except Fatal as exc:
        code = EXIT_FATAL
        ui.error(exc.message)
        for hint in exc.hints:
            ui.command_always(hint)
        if mig.changed_target and mig.rollback is not None:
            ui.command_always(f"take it back with: {undo_command(mig.rollback)}")
        log(f"FATAL: {exc.message}")
    except OSError as exc:
        # A full disk, mostly. Everything written so far is temporary or complete.
        code = EXIT_FATAL
        ui.error(f"{exc.strerror or exc}{': ' + str(exc.filename) if exc.filename else ''}")
        if mig.changed_target and mig.rollback is not None:
            ui.command_always(f"take it back with: {undo_command(mig.rollback)}")
        log(f"FATAL: {exc!r}")
    return finish(mig, code)


def after_interrupt(mig: Migration) -> None:
    """The run was stopped while it was changing the target: say where that
    leaves it, and how to take it back."""
    ui = mig.ui
    ui.warn("Interrupted while the target was being changed." if mig.changing
            else "Interrupted after the target was changed.")
    try:
        if mig.changing and mig.items and not mig.verified:
            verify(mig, "the run was interrupted")
    except (Fatal, OSError, KeyboardInterrupt) as exc:
        log(f"Could not look at the target after the interrupt: {exc!r}")
    if mig.rollback is not None:
        ui.command_always(f"take it back with: {undo_command(mig.rollback)}")
        ui.note("or run the same migration again to complete it")
    left = sorted({str(path) for folder in mig.target.site_dirs
                   for path in Path(folder).glob("~*")})
    if left:
        ui.note(f"pip was stopped half-way, and left these behind; they can be deleted: "
                f"{clean(listing(left))}")


def pipeline(mig: Migration) -> int:
    ctx, ui, args = mig.ctx, mig.ui, mig.args
    mig.overrides = parse_overrides(args.spec)
    needs_target = args.export is None or args.lock_file is not None

    # -- interpreters ------------------------------------------------------
    if needs_target:
        with ui.status("Looking at the interpreters", live=mig.live):
            choose_target(mig)
    if not choose_source(mig):
        ui.note("nothing was migrated")
        return EXIT_OK
    sep = " · " if ui.uni else " | "
    facts = [mig.source_path, "export"]
    if mig.target:
        facts = [f"{mig.source_path} {ui.g['arrow']} {mig.target_path}",
                 "new venv" if mig.new_venv else mig.target.kind]
    if args.dry_run:
        facts.append("dry-run")
    route = ""
    if mig.target:
        source_tag = mig.source.tag if mig.source else Path(mig.source_path).name
        route = f"  {source_tag} {ui.g['arrow']} {mig.target.tag}"
    ui.banner(f"PakLibMigrate {VERSION}{route}", sep.join(facts))
    if mig.target:
        check_target(mig)
        check_wheelhouse(mig)

    # -- inventory and selection ---------------------------------------------
    with ui.status("Reading what is installed", live=mig.live) as st:
        if mig.source is not None:
            mig.have = take_inventory(ctx, mig.source)
        if mig.target is not None:
            mig.before = take_inventory(ctx, mig.target)
        st.done(f"{plural(len(mig.have.dists), 'package')} on the source"
                + (f", {len(mig.before.dists)} on the target" if mig.target else ""))
    select(mig)
    if args.export is not None:
        export_requirements(mig)
        if args.lock_file is None:
            return EXIT_OK
    if not mig.selected and not mig.pending_editables():
        return nothing_to_do(mig)

    # -- plan: nothing here runs any package's code ----------------------------
    mig.pip = find_driver(ctx, mig.maker or mig.target)
    log(f"Driver pip: {mig.pip.version} ({mig.pip.owner})")
    if not ctx.read_only:
        mig.baseline = pip_check(mig.pip, mig.target.path)
        if mig.baseline:
            ui.note(f"{len(mig.baseline)} pre-existing dependency conflict(s) on the target")
    check_each(mig)
    if mig.ctx.stopped:
        raise KeyboardInterrupt
    solve(mig)
    editables = mig.pending_editables()
    pending = bool(mig.active() or mig.with_how("build") or editables)
    gone = [dist for dist in editables if editable_problem(dist)]
    show_plan(mig)
    if args.export is not None:
        write_lock_file(mig)
        return EXIT_OK
    if ctx.read_only:
        code = EXIT_FAILURES if mig.with_how("problem") or gone else EXIT_OK
        if (mig.active() or mig.with_how("build") or len(editables) > len(gone)) and (
                args.check_only or args.json):
            code = EXIT_PENDING
        write_lock_file(mig)
        reconcile(mig)
        show_missing(mig)
        if args.json:
            write_json(plan_record(mig, code))
        elif args.dry_run and pending and not mig.strict_stop():
            show_commands(mig)
        if mig.strict_stop():
            ui.warn(f"--strict: {plural(len(mig.with_how('problem')), 'package')} cannot be "
                    f"migrated, so a real run would change nothing.")
        ui.note(f"nothing was changed ({human_time(time.monotonic() - mig.start)})")
        return code
    if mig.strict_stop():
        return nothing_to_do(mig)
    if not pending:
        write_lock_file(mig)
        return nothing_to_do(mig)

    # -- builds, files, rehearsal: nothing here touches the target --------------
    run_builds(mig)
    if not mig.strict_stop():
        prepare_files(mig)
    if mig.items and not mig.strict_stop() and not args.no_rehearsal:
        rehearse(mig)
    if mig.strict_stop():
        return nothing_to_do(mig)
    write_lock_file(mig)
    if not mig.items and not editables:
        return nothing_to_do(mig)

    # -- the target ------------------------------------------------------------
    if not args.yes:
        what = plural(len(mig.active()), "package") if mig.items else ""
        if mig.items and dependency_items(mig):
            what += f" and {plural(len(dependency_items(mig)), 'file')} they need"
        if editables:
            what += f"{' and ' if what else ''}{plural(len(editables), 'editable project')}"
        if mig.with_how("problem"):
            ui.blank()
            show_failures(mig)
        if not confirm(ui, f"\n{ui.g['bullet']} Install {what} into {mig.target_path}? (y/N): "):
            ui.note("canceled: nothing was changed")
            return EXIT_OK
    ui.blank()
    if mig.items:
        apply(mig)
    elif mig.new_venv:
        make_new_venv(mig)
        mig.before = take_inventory(ctx, mig.target)
    install_editables(mig)
    reconcile(mig)
    return wrap_up(mig)


def nothing_to_do(mig: Migration) -> int:
    problems = mig.with_how("problem")
    if not mig.ctx.read_only and not mig.strict_stop():
        reconcile(mig)
    code = EXIT_FAILURES if problems else EXIT_OK
    if mig.args.json:
        write_json(plan_record(mig, code))
        return code
    if not mig.selected and mig.skipped:
        mig.ui.table(["Package", "How"], [[mig.ui.c(n, BOLD), f"skipped: {why}"]
                                          for n, why in mig.skipped])
    show_failures(mig)
    if mig.strict_stop():
        mig.ui.warn(f"--strict: {plural(len(problems), 'package')} cannot be migrated, "
                    f"so nothing was changed.")
    elif problems:
        mig.ui.warn("Nothing was changed: none of the selected packages can be migrated.")
    show_missing(mig)
    summary_panel(mig, code)
    return code


def wrap_up(mig: Migration) -> int:
    """Report a run that changed the target."""
    ui = mig.ui
    code = EXIT_FAILURES if mig.all_failures() or mig.new_conflicts else EXIT_OK
    show_failures(mig)
    show_reconciliation(mig)
    broken = any(sel.why.startswith("install failed") for sel in mig.with_how("problem"))
    if mig.rollback is not None and (broken or mig.new_conflicts):
        if broken and can_ask(mig.ctx) and confirm(
                ui, f"\n{ui.g['bullet']} Undo what was installed? (y/N): "):
            undo_packages(mig, Rollback(mig.rollback))
            mig.undone = True
        else:
            ui.command_always(f"take it back with: {undo_command(mig.rollback)}")
    elif mig.rollback is not None:
        ui.command(f"undo with: {undo_command(mig.rollback)}")
    summary_panel(mig, code)
    return code


# --------------------------------------------------------------------------
# Undo
# --------------------------------------------------------------------------

def undo(ctx: Ctx, start: float) -> int:
    """--undo: reverse a run, using its rollback file."""
    mig = Migration(ctx, start)
    ui = ctx.ui
    try:
        code = run_undo(mig)
    except KeyboardInterrupt:
        ctx.finishing = True
        mig.interrupted = True
        code = EXIT_INTERRUPT
        ui.blank()
        ui.warn("Interrupted — run --undo again to finish." if mig.changed_target
                else "Interrupted — nothing was changed.")
        log("Undo interrupted.")
    except Fatal as exc:
        code = EXIT_FATAL
        ui.error(exc.message)
        for hint in exc.hints:
            ui.command_always(hint)
        log(f"FATAL: {exc.message}")
    except OSError as exc:
        code = EXIT_FATAL
        ui.error(str(exc))
        log(f"FATAL: {exc!r}")
    return finish(mig, code)


def run_undo(mig: Migration) -> int:
    ctx, ui, args = mig.ctx, mig.ui, mig.args
    if args.undo:
        path = export_path(args.undo)
    else:
        files = rollback_files()
        if not files:
            ui.step("note", "No rollback files on disk: nothing to undo.", YELLOW)
            return EXIT_OK
        # One that cannot be used is an error; one that is done with is not.
        path = next((path for path in reversed(files) if not Rollback(path).undone), files[-1])
    mig.undo_file = str(path)
    rollback = Rollback(path)
    if rollback.undone:
        ui.step("note", f"{path.name} was undone at {rollback.undone}: nothing to undo.", YELLOW)
        return EXIT_OK
    if not rollback.own and rollback.python not in {own.python for own in own_rollbacks()}:
        # Undoing runs the interpreter the file names, and this is someone's file.
        ui.warn(f"{path} is not one of this account's rollback files. "
                f"It names this interpreter: {clean(rollback.python)}")
        if not can_ask(ctx):
            raise Fatal("--undo: not running an interpreter named by such a file unasked",
                        "run it on a terminal, without -y", "nothing was changed")
        if not confirm(ui, f"\n{ui.g['bullet']} Run {clean(rollback.python)}? (y/N): "):
            ui.note("canceled: nothing was changed")
            return EXIT_OK
    if not os.path.isfile(rollback.python) or not os.access(rollback.python, os.X_OK):
        raise Fatal(f"--undo: {clean(rollback.python)} does not exist any more",
                    "nothing was changed")
    target = probe_python(ctx, rollback.python)
    if target is None:
        raise Fatal(f"--undo: not a working Python: {clean(rollback.python)}", "nothing was changed")
    if ((target.minor, target.implementation, target.free_threaded)
            != (rollback.minor, rollback.implementation, rollback.free_threaded)):
        raise Fatal(f"--undo: {clean(rollback.python)} is {target.label} now; the run "
                    f"was into {rollback.label}", "nothing was changed")
    mig.target, mig.target_path = target, target.path
    ui.banner(f"PakLibMigrate {VERSION}  undo", f"{target.path}  {path.name}")
    if target.version != rollback.target_version:
        # A patch release keeps its site-packages.
        ui.note(f"the run was into {rollback.label}; this is {target.label} now")
    if rollback.new_venv:
        ui.note(f"that run made the venv {clean(rollback.new_venv)}: if nothing else is in it, "
                f"it can simply be deleted")
    if target.managed and not (rollback.managed or args.break_system_packages):
        raise Fatal(f"the target is externally managed (PEP 668): {target.managed}",
                    "accept the risk: --break-system-packages")
    with ui.status("Reading what is installed", live=mig.live):
        mig.before = take_inventory(ctx, target)
    remove, restore, rows = undo_plan(mig, rollback)
    ui.blank()
    ui.step("search", f"Undo of the run of {rollback.timestamp or path.name}", BLUE)
    ui.table(["Package", "Installed", "Undo"], rows)
    if not remove and not restore:
        ui.note("nothing is left to undo")
        return EXIT_OK
    if args.dry_run:
        mig.pip = find_driver(ctx, target)
        pins = [f"{name}=={version}" for name, version in restore]
        for parts, names in zip(undo_parts(mig, rollback), (pins, remove)):
            if names:
                line = shlex.join(mig.pip.cmd(target.path, *parts, *names))
                ui.command(f"[dry-run] {line}")
                log(f"AUDIT: {line} -> exit 0 (dry-run, not executed)")
        return EXIT_OK
    if not args.yes and not confirm(ui, f"\n{ui.g['bullet']} Uninstall {len(remove)} and restore "
                                        f"{plural(len(restore), 'package')}? (y/N): "):
        ui.note("canceled: nothing was changed")
        return EXIT_OK
    code = undo_packages(mig, rollback)
    summary = [f"{ui.c(pad('Uninstalled', 16), GREY)}{len(remove)}",
               f"{ui.c(pad('Restored', 16), GREY)}{len(restore)}",
               f"{ui.c(pad('Failed', 16), GREY)}{len(mig.failures)}"]
    ui.blank()
    ui.panel("Undone" if code == EXIT_OK else "Undone in part", summary,
             color=GREEN if code == EXIT_OK else YELLOW)
    return code


def undo_plan(mig: Migration, rollback: Rollback
              ) -> tuple[list[str], list[tuple[str, str]], list[list[str]]]:
    """(names to uninstall, (name, version) to restore, table rows). Only what is
    still as the run left it: anything else was changed by someone since."""
    ui, have = mig.ui, mig.before.dists
    remove, restore, rows = [], [], []

    def same(now: str, then: str) -> bool:
        return parse_version(now) is not None and parse_version(now) == parse_version(then)

    for name, version in rollback.added:
        there = have.get(normalize_name(name))
        if there is None:
            action = ui.c("already gone", GREY)
        elif same(there.version, version):
            remove.append(name)
            action = ui.c("uninstall", YELLOW)
        else:
            action = ui.c(f"left alone: {version} was installed by the run", GREY)
            ui.warn(f"{name} is at {clean(there.version)}, not the {version} the run installed: "
                    f"left alone")
        rows.append([ui.c(name, BOLD), clean(there.version) if there else "", action])
    for name, was, now in rollback.changed:
        there = have.get(normalize_name(name))
        developed = (there is not None and bool(there.editable)
                     and normalize_name(name) in rollback.replaced)
        if there is not None and same(there.version, was) and not developed:
            action = ui.c("already restored", GREY)
        elif there is None or same(there.version, now):
            # Gone is what an install that was cut short leaves.
            restore.append((name, was))
            action = ui.c(f"restore {was}", GREEN)
        else:
            action = ui.c(f"left alone: {now} was installed by the run", GREY)
            ui.warn(f"{name} is at {clean(there.version)}, not the {now} the run installed: "
                    f"left alone")
        rows.append([ui.c(name, BOLD), clean(there.version) if there else "", action])
    return remove, restore, rows


def undo_parts(mig: Migration, rollback: Rollback) -> tuple[list[str], list[str]]:
    """The pip commands that restore and that uninstall, without the packages."""
    allowed = rollback.managed or mig.args.break_system_packages
    flags = ["--break-system-packages"] if mig.target.managed and allowed else []
    # --force-reinstall: an editable of the same version is not what was there.
    return (["install", "--no-deps", "--force-reinstall", "--only-binary", ":all:",
             "--user" if rollback.user else "--no-user", *flags],
            ["uninstall", "--yes", *flags])


def undo_packages(mig: Migration, rollback: Rollback) -> int:
    ui, ctx = mig.ui, mig.ctx
    if mig.pip is None:
        mig.pip = find_driver(ctx, mig.target)
    mig.before = take_inventory(ctx, mig.target)
    remove, restore, _ = undo_plan(mig, rollback)
    baseline = pip_check(mig.pip, mig.target.path)
    timeout = set_timeout(mig.args, len(remove) + len(restore))
    install_parts, uninstall_parts = undo_parts(mig, rollback)
    mig.changed_target = True
    errors: dict[str, str] = {}
    if restore:
        # First, because it can fail: what it fails for is still installed then.
        with ui.status(f"Restoring {plural(len(restore), 'package')}", live=mig.live) as st:
            for batch in [restore] if len(restore) == 1 else [restore, *([r] for r in restore)]:
                res = online(mig, *install_parts,
                             *(f"{name}=={version}" for name, version in batch),
                             timeout=timeout, stream=True, patient=True)
                if mig.ctx.stopped:
                    raise KeyboardInterrupt
                if res.ok and batch is restore:
                    break
                if not res.ok and (len(batch) == 1):
                    errors[normalize_name(batch[0][0])] = first_error_line(res.message)
            st.done(f"Restored {plural(len(restore) - len(errors), 'package')}",
                    glyph="warn" if errors else "ok", color=YELLOW if errors else GREEN)
    if remove:
        with ui.status(f"Uninstalling {plural(len(remove), 'package')}", live=mig.live) as st:
            res = mig.pip.run(mig.target.path, *uninstall_parts, *remove,
                              timeout=timeout, stream=True, patient=True)
            if mig.ctx.stopped:
                raise KeyboardInterrupt
            st.done("Uninstalled" if res.ok else f"pip uninstall: {first_error_line(res.message)}",
                    glyph="ok" if res.ok else "fail", color=GREEN if res.ok else RED)
            if not res.ok:
                log(f"Uninstall failed: {res.message}")
    now = take_inventory(ctx, mig.target).versions()
    for name in remove:
        if normalize_name(name) in now:
            errors.setdefault(normalize_name(name), "still installed")
    for name, version in restore:
        have = parse_version(now.get(normalize_name(name), ""))
        if have is None or have != parse_version(version):
            errors.setdefault(normalize_name(name), f"{version} could not be restored")
    for name, why in sorted(errors.items()):
        ui.error(f"{name}: {why}")
        mig.failures.append((name, why))
    after = pip_check(mig.pip, mig.target.path)
    mig.conflicts = after or []
    mig.new_conflicts = new_conflicts(baseline, after)
    if after is None:
        ui.warn("Could not verify dependencies: pip check failed.")
    for line in mig.new_conflicts:
        ui.warn(f"New conflict: {line}")
    log(f"Undo of {rollback.path}: {len(remove)} uninstalled, {len(restore)} restored, "
        f"{len(errors)} failed")
    if not errors:
        rollback.mark_undone()
    return EXIT_FAILURES if errors or mig.new_conflicts else EXIT_OK


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

class Parser(argparse.ArgumentParser):
    """argparse exits 2 on a usage error, which here means "some packages were
    not migrated". A usage error is fatal, so it exits 1."""

    def error(self, message: str):
        self.print_usage(sys.stderr)
        self.exit(EXIT_FATAL, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = Parser(
        prog="PakLibMigrate.py",
        description="PakLibMigrate: copy the Python packages of one interpreter (the source) "
                    "to another (the target). The source is only ever read; the target is "
                    "changed only after a plan, a rehearsal and a confirmation.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"PakLibMigrate {VERSION}")

    sel = parser.add_argument_group("selection")
    sel.add_argument("--from", dest="source", metavar="SRC",
                     help="Interpreter to copy from: its path, a venv directory, or a "
                          "version such as 3.14 (see --pythons)")
    sel.add_argument("--from-file", metavar="FILE",
                     help="Read `name` and `name==version` lines from a requirements or "
                          "freeze file instead of an interpreter")
    sel.add_argument("--to", dest="target", metavar="DST",
                     help="Interpreter to copy to, in the same forms as --from; without it, "
                          "the Python running this script")
    sel.add_argument("--new-venv", metavar="DIR",
                     help="Create a venv at DIR from the --to Python and migrate into that "
                          "instead (DIR must not exist, or be empty)")
    sel.add_argument("--scope", choices=SCOPES, default="top",
                     help="Packages to migrate: top = nothing else installed needs them, "
                          "requested = pip installed them by name, all = everything")
    sel.add_argument("--only", nargs="+", action="extend", default=[], metavar="PATTERN",
                     help="Migrate only these packages; glob patterns supported")
    sel.add_argument("--exclude", nargs="+", action="extend", default=[], metavar="PATTERN",
                     help="Packages to leave out; glob patterns supported (e.g. --exclude 'boto*')")
    sel.add_argument("--include", nargs="+", action="extend", default=[], metavar="PATTERN",
                     help="Put back packages that are skipped automatically: pip, setuptools "
                          "and wheel, obsolete backports, and dependencies")
    sel.add_argument("-y", "--yes", action="store_true", help="Auto-approve the migration")
    sel.add_argument("-i", "--interactive", action="store_true",
                     help="Pick packages to migrate from a numbered list")

    ver = parser.add_argument_group("versions")
    ver.add_argument("--versions", choices=VERSION_MODES, default="min",
                     help="min = the source's version or newer, compatible = same series "
                          "(~=), exact = same version, latest = no constraint (a package "
                          "may arrive older)")
    ver.add_argument("--spec", action="append", default=[], metavar="SPEC",
                     help="Version specifier for one package, e.g. --spec 'numpy<3' (repeatable)")
    ver.add_argument("--constraint", action="append", default=[], metavar="FILE",
                     help="Constraints file for pip's resolver (repeatable)")
    ver.add_argument("--pre", action="store_true", help="Allow pre-release versions")
    ver.add_argument("--allow-downgrade", action="store_true",
                     help="Let packages already on the target be replaced by older ones")

    bld = parser.add_argument_group("builds")
    bld.add_argument("--builds", choices=BUILD_MODES, default="ask",
                     help="Packages with no wheel must be built, which runs their code: ask = "
                          "list them and ask (with -y or no terminal: never), allow, or never")
    bld.add_argument("--allow-build", nargs="+", action="extend", default=[], metavar="NAME",
                     help="Allow these packages to be built, whatever --builds says")
    bld.add_argument("--direct-urls", action="store_true",
                     help="Also migrate packages installed from a VCS or direct URL "
                          "(they are built, so --builds applies)")
    bld.add_argument("--editables", action="store_true",
                     help="After everything else, install editable projects on the target "
                          "with pip install -e (runs their build backend)")

    saf = parser.add_argument_group("safety")
    saf.add_argument("--no-rehearsal", action="store_true",
                     help="Skip the trial install into a throwaway venv")
    saf.add_argument("--no-import-check", action="store_true",
                     help="Skip importing the packages in the rehearsal")
    saf.add_argument("--strict", action="store_true",
                     help="Change nothing if any selected package cannot be migrated (exit 2)")
    saf.add_argument("--require-venv", action="store_true",
                     help="Refuse a target that is not a virtual environment")
    saf.add_argument("--break-system-packages", action="store_true",
                     help="Allow an externally managed (PEP 668) target")
    saf.add_argument("--user", action="store_true",
                     help="Install into the target's user site (not with a venv target)")
    saf.add_argument("--wheelhouse", metavar="DIR",
                     help="Keep downloaded and built wheels in DIR and reuse them; without it "
                          "they are temporary")
    saf.add_argument("--no-lock", action="store_true",
                     help="Allow concurrent PakLibMigrate runs (skips the instance lock)")
    saf.add_argument("--no-config", action="store_true", help=f"Ignore {CONFIG_PATH}")
    saf.add_argument("--notify", action="store_true",
                     help="Send a macOS notification when done")

    mod = parser.add_argument_group("modes")
    mod.add_argument("--check-only", action="store_true",
                     help="Show the plan and exit (exit 3 if there is something to migrate)")
    mod.add_argument("--json", action="store_true",
                     help="Print the plan as JSON and exit (exit 3 if there is something to migrate)")
    mod.add_argument("--dry-run", action="store_true",
                     help="Show the plan and the commands that would run, without running them")
    mod.add_argument("--export", metavar="FILE",
                     help="Write the requirements list to FILE and exit; works offline and "
                          "needs no target")
    mod.add_argument("--lock-file", metavar="FILE",
                     help="Also write the resolved versions, with hashes, to FILE")
    mod.add_argument("--undo", nargs="?", const="", metavar="FILE",
                     help="Reverse a run, using its rollback file (the newest one without "
                          "FILE). This changes the target")
    mod.add_argument("--rollbacks", action="store_true",
                     help="List the rollback files on disk and exit")
    mod.add_argument("--pythons", action="store_true",
                     help="List the Python interpreters on this machine and exit")
    mod.add_argument("--history", nargs="?", type=int, const=15, metavar="N",
                     help="Show the last N recorded runs and exit")

    perf = parser.add_argument_group("performance")
    perf.add_argument("--jobs", type=int, default=8, metavar="N",
                      help="Parallel checks, downloads and imports (1-16)")
    perf.add_argument("--retries", type=int, default=2, metavar="N",
                      help="Attempts per network step before it is given up on (min: 1)")
    perf.add_argument("--timeout", type=int, default=600, metavar="SECS",
                      help="Timeout per package")

    out = parser.add_argument_group("output")
    out.add_argument("--color", choices=COLOR_MODES, default="auto",
                     help="Colorise output")
    out.add_argument("--ascii", action="store_true",
                     help="ASCII-only output (no box drawing or emoji)")
    out.add_argument("-q", "--quiet", action="store_true",
                     help="Print only warnings and errors")
    out.add_argument("-v", "--verbose", action="store_true",
                     help="Stream raw pip output instead of progress indicators")
    out.add_argument("--summary-json", action="store_true",
                     help="Print a machine-readable run summary to stdout when the run ends")
    out.add_argument("--log-json", action="store_true", default=True,
                     help=f"Append a structured JSON record per run to {HISTORY_PATH}")
    out.add_argument("--no-log-json", dest="log_json", action="store_false",
                     help="Do not record this run in the history file")

    return parser


def make_ui(args: argparse.Namespace) -> UI:
    # A terminal with a non-UTF-8 encoding should lose a glyph, not the run.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    # Machine-readable output owns stdout; the human UI moves to stderr.
    listing_only = args.pythons or args.rollbacks or args.history is not None
    machine = (args.json or args.summary_json) and not listing_only
    return UI(
        stream=sys.stderr if machine else sys.stdout,
        color=args.color,
        force_ascii=args.ascii,
        quiet=args.quiet,
    )


def apply_cli_precedence(cli: argparse.Namespace, config: dict) -> None:
    """Command-line flags override the config file, so a flag must not collide
    with the opposite setting there and be reported as a usage error."""
    if cli.source is not None or cli.from_file is not None:
        config.pop("from", None)
    for key in ("only", "exclude", "include", "spec", "constraint", "allow_build"):
        if getattr(cli, key):
            config.pop(key, None)       # these would be added to, not replaced
    for mine, other in (("only", "exclude"), ("exclude", "only")):
        named = {normalize_name(pat) for pat in getattr(cli, mine)}
        if named and other in config:
            config[other] = [p for p in config[other] if normalize_name(p) not in named]
    if cli.new_venv is not None:
        config.pop("user", None)


def validate(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.interactive and args.yes:
        parser.error("--interactive and --yes are mutually exclusive")
    if args.interactive and args.quiet:
        parser.error("--interactive and --quiet are mutually exclusive")
    if args.interactive and args.json:
        parser.error("--interactive and --json are mutually exclusive")
    if args.source is not None and args.from_file is not None:
        parser.error("--from and --from-file are mutually exclusive")
    if args.new_venv is not None and args.user:
        parser.error("--new-venv and --user are mutually exclusive")
    if args.new_venv is not None and not args.new_venv.strip():
        parser.error("--new-venv needs a directory")
    if args.undo is not None and (args.check_only or args.json or args.export is not None):
        parser.error("--undo cannot be combined with --check-only, --json or --export")
    if args.retries < 1:
        parser.error("--retries must be at least 1")
    if args.timeout < 1:
        parser.error("--timeout must be at least 1")
    if not 1 <= args.jobs <= 16:
        parser.error("--jobs must be between 1 and 16")
    if args.history is not None and args.history < 1:
        parser.error("--history must be at least 1")
    overlap = ({normalize_name(p) for p in args.only} & {normalize_name(p) for p in args.exclude})
    if overlap:
        parser.error("package(s) appear in both --only and --exclude: "
                     + ", ".join(sorted(overlap)))
    try:
        parse_overrides(args.spec)
    except ValueError as exc:
        parser.error(f"--spec: {exc}")
    args.constraint_lines = []
    for name in args.constraint:
        try:
            args.constraint_lines += read_constraints(os.path.abspath(os.path.expanduser(name)))
        except OSError as exc:
            parser.error(f"--constraint: cannot read {name}: {exc.strerror or exc}")
        except ValueError as exc:
            parser.error(f"--constraint: {name}: {exc}")
    if args.wheelhouse is not None:
        if not args.wheelhouse.strip():
            parser.error("--wheelhouse needs a directory")
        args.wheelhouse = os.path.abspath(os.path.expanduser(args.wheelhouse))


def _raise_interrupt(signum, frame) -> None:
    """Turn a signal into the KeyboardInterrupt path, stopping children first.

    They run in their own sessions, so nothing else will tell them to stop. A
    second signal stops the one that was allowed to finish, and no more than
    that: cleaning up is bounded, and must not be cut short.
    """
    again = _stopping.is_set()
    if signum != signal.SIGINT:
        _terminated.set()
    stop_children(everything=again)
    if not again:
        raise KeyboardInterrupt


def install_signal_handlers() -> None:
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        # An ignored signal was ignored on purpose: nohup, or `&` in a script.
        if signal.getsignal(sig) != signal.SIG_IGN:
            signal.signal(sig, _raise_interrupt)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    ui = make_ui(args)

    log_ok = setup_logging()

    ignored_target = None
    if not args.no_config:
        config = load_config(ui)
        if config:
            apply_cli_precedence(args, config)
            # Running from inside a venv is already a choice of interpreter.
            if args.target is None and in_virtualenv():
                ignored_target = config.pop("to", None)
            parser.set_defaults(**{CONFIG_DEST.get(k, k): v for k, v in config.items()})
            args = parser.parse_args(argv)
            ui = make_ui(args)

    validate(parser, args)

    if not log_ok:
        ui.warn(f"Could not open {LOG_PATH}; continuing without a log file.")

    if args.history is not None:
        return show_history(ui, args.history)
    if args.rollbacks:
        return show_rollbacks(ui)

    # On its own, with nobody to ask, --lock-file can only mean: look, and write it.
    terminal = sys.stdin is not None and sys.stdin.isatty()
    if (args.lock_file is not None and args.undo is None
            and not (args.yes or args.interactive or terminal)):
        args.check_only = args.check_only or not (args.json or args.dry_run or args.export)

    # Fail fast in cron/launchd instead of hanging on input()
    read_only = bool(args.check_only or args.json or args.dry_run or args.export is not None)
    needs_tty = not args.pythons and (args.interactive or not (args.yes or read_only))
    if needs_tty and not terminal:
        ui.error("Non-interactive session and no -y/--yes flag; refusing to prompt.")
        return EXIT_FATAL

    # SIGTERM (launchd stopping the job) takes the same clean path as Ctrl-C.
    install_signal_handlers()

    start = time.monotonic()
    log(f"--- PakLibMigrate {VERSION} run started: {redact(shlex.join(sys.argv[1:]))} ---")
    if ignored_target is not None:
        ui.note(f"ignoring \"to\": \"{ignored_target}\" from {CONFIG_PATH}: "
                f"PakLibMigrate is running in a venv")

    try:
        work = Path(os.path.realpath(tempfile.mkdtemp(prefix="paklibmigrate_")))
    except OSError as exc:
        ui.error(f"Could not make a temporary directory: {exc}")
        return EXIT_FATAL
    try:
        ctx = Ctx(ui, args, work)
        if args.pythons:
            return show_pythons(ctx)
        # These only read, so they need not wait for (or be refused by) a real run.
        with single_instance(ui, enabled=not args.no_lock and not read_only) as acquired:
            if not acquired:
                return EXIT_FATAL
            return undo(ctx, start) if args.undo is not None else migrate(ctx, start)
    finally:
        remove_tree(work)
        # Apple's Python keeps bytecode apart from what it belongs to.
        shutil.rmtree(HOME / "Library" / "Caches" / "com.apple.python" / str(work).lstrip("/"),
                      ignore_errors=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.stderr.write("\nInterrupted.\n")
        log("Run interrupted by user.")
        sys.exit(EXIT_INTERRUPT)
    except BrokenPipeError:
        os._exit(EXIT_OK)
