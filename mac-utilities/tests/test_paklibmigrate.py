#!/usr/bin/env python3
"""
Black-box tests for PakLibMigrate.py.

Each test runs the real script in a subprocess against a throwaway $HOME, a
throwaway source venv, a throwaway target venv, and a package index made of
local files. Nothing is downloaded, and no interpreter on this machine is
looked for, listed or changed.

    python3 -m unittest discover -s mac-utilities/tests -v

One run of the tool starts a few dozen pip processes, so the tests of this file
are run side by side (see ParallelSuite). PLM_TEST_JOBS=1 runs them one by one.
"""

from __future__ import annotations

import ast
import atexit
import base64
import collections
import concurrent.futures
import contextlib
import fcntl
import functools
import hashlib
import http.server
import io
import json
import os
import pty
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import time
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAKLIBMIGRATE = ROOT / "PakLibMigrate.py"
SYSTEM_PATH = "/usr/bin:/bin"
PY = "%d.%d" % sys.version_info[:2]
TIMEOUT = 240
JOBS = int(os.environ.get("PLM_TEST_JOBS") or max(2, os.cpu_count() or 2))

EXIT_OK, EXIT_FATAL, EXIT_FAILURES, EXIT_FOUND, EXIT_INTERRUPT = 0, 1, 2, 3, 130

# What no child may inherit: each would redirect or alter an install.
FORBIDDEN_ENV = """
    PYTHONPATH PYTHONHOME PYTHONSTARTUP VIRTUAL_ENV __PYVENV_LAUNCHER__
    PIP_TARGET PIP_PREFIX PIP_ROOT PIP_USER PIP_PYTHON PIP_DRY_RUN PIP_REPORT PIP_NO_DEPS
    PIP_ONLY_BINARY PIP_NO_BINARY PIP_PREFER_BINARY PIP_IGNORE_INSTALLED PIP_FORCE_REINSTALL
    PIP_UPGRADE PIP_UPGRADE_STRATEGY PIP_REQUIREMENT PIP_CONSTRAINT PIP_EDITABLE PIP_PRE
    PIP_BREAK_SYSTEM_PACKAGES PIP_REQUIRE_VIRTUALENV PIP_QUIET PIP_VERBOSE PIP_PLATFORM
    PIP_PYTHON_VERSION PIP_IMPLEMENTATION PIP_ABI PIP_LOG PIP_REQUIRE_HASHES
    """.split()
REQUIRED_ENV = {"PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1",
                "PYTHONUNBUFFERED": "1", "PYTHONSAFEPATH": "1"}

# For tests about something else: the rehearsal is most of the time a run takes.
QUICK = "--no-rehearsal"

HISTORY_KEYS = """
    version timestamp source python target_version installer scope versions rehearsed selected
    migrated already skipped failures conflicts new_conflicts import_failures no_longer_needed
    rollback elapsed_secs interrupted dry_run exit_code""".split()

LONG_OPTIONS = """
    --from --from-file --to --new-venv --scope --only --exclude --include --yes --interactive
    --versions --spec --constraint --pre --allow-downgrade --builds --allow-build --direct-urls
    --editables --no-rehearsal --no-import-check --strict --require-venv --break-system-packages
    --user --wheelhouse --no-lock --no-config --notify --check-only --json --dry-run --export
    --lock-file --undo --rollbacks --pythons --history --version --jobs --retries --timeout
    --color --ascii --summary-json --log-json --no-log-json""".split()


# --------------------------------------------------------------------------
# What every test shares: the script under test and two template venvs
# --------------------------------------------------------------------------
# Made on first use rather than in setUpModule, which the parallel runner would
# run once per test.

_shared_lock = threading.RLock()


def once(make):
    """Call `make` a single time, whichever thread gets there first."""
    cached = functools.lru_cache(maxsize=None)(make)

    @functools.wraps(make)
    def wrapper():
        with _shared_lock:
            return cached()
    return wrapper


@once
def shared_dir():
    path = Path(tempfile.mkdtemp(prefix="plm_shared_")).resolve()
    atexit.register(shutil.rmtree, path, ignore_errors=True)
    return path


# Runs inside the script under test, last thing before main(): keeps discovery
# away from the real machine, and writes down every process the script starts,
# as an account of its own to hold the AUDIT lines against.
HOOK = '''
def _plm_test_hook():
    import json, os, shutil, sys
    config = json.loads(os.environ.pop("PLM_TEST_HOOK", "{}"))
    globals()["INTERPRETER_GLOBS"] = config.get("globs", [])
    if config.get("not_a_venv"):
        sys.prefix = sys.exec_prefix = sys.base_prefix
    if config.get("executable"):
        sys.executable = config["executable"]
    if not config.get("osascript"):
        # A test must not be able to put a notification on somebody's screen.
        config["osascript"] = "/nonexistent"
    if config.get("notification"):
        # What is said has no names from packages in it, so hostile text is added.
        send = globals()["send_notification"]
        globals()["send_notification"] = lambda *args: send(*args[:-1], config["notification"])
    if config.get("disk_full"):
        real_usage, real_statvfs = shutil.disk_usage, os.statvfs
        def disk_usage(path):
            return real_usage(path)._replace(free=0)
        def statvfs(path):
            info = list(real_statvfs(path))
            info[3] = info[4] = 0
            return os.statvfs_result(info)
        shutil.disk_usage, os.statvfs = disk_usage, statvfs
    fd = os.open(config["spawns"], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    def record(event, args):
        if event in ("os.system", "os.posix_spawn", "os.exec", "os.fork", "os.forkpty",
                     "os.spawn", "pty.spawn"):
            os.write(fd, (json.dumps({"event": event, "args": [event]}) + "\\n").encode())
        if event != "subprocess.Popen":
            return
        _, argv, cwd, env = args
        program = os.fsdecode(argv[0]) if not isinstance(argv, (str, bytes)) else ""
        if os.path.basename(program) == "osascript":
            found = shutil.which(program, path=(env or os.environ).get("PATH"))
            if found != config["osascript"]:
                raise OSError("a real notification")
        try:
            listing = os.listdir(cwd) if cwd else None
            mode = os.stat(cwd).st_mode & 0o777 if cwd else None
        except OSError:
            listing = mode = None
        argv = [argv] if isinstance(argv, (str, bytes)) else list(argv)
        line = {"event": event, "args": [os.fsdecode(a) for a in argv],
                "cwd": None if cwd is None else os.fsdecode(cwd), "listing": listing,
                "mode": mode, "env": None if env is None else
                {os.fsdecode(k): os.fsdecode(v) for k, v in env.items()}}
        os.write(fd, (json.dumps(line) + "\\n").encode())
    sys.addaudithook(record)


_plm_test_hook()
'''


@once
def script_copy():
    """PakLibMigrate.py with HOOK in it: the same code, run the same way."""
    text = PAKLIBMIGRATE.read_text()
    main_guard = '\nif __name__ == "__main__":'
    if text.count(main_guard) != 1:
        raise AssertionError(f"expected one main guard in {PAKLIBMIGRATE}")
    if not re.search(r"^INTERPRETER_GLOBS\b", text, re.M):
        raise AssertionError("no INTERPRETER_GLOBS: tests could not keep discovery off this machine")
    path = shared_dir() / "bin" / "PakLibMigrate.py"
    path.parent.mkdir()
    path.write_text(text.replace(main_guard, HOOK + "\n" + main_guard))
    return path


def make_venv(path, *options):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PIP_", "PYTHON")) and k != "__PYVENV_LAUNCHER__"}
    env["HOME"] = str(shared_dir())
    subprocess.run([sys.executable, "-m", "venv", *options, str(path)], check=True, env=env,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    return path


@once
def template_bare():
    """A venv without pip: all a source needs to be."""
    return make_venv(shared_dir() / "bare", "--without-pip")


@once
def template_full():
    """A venv with pip. Its pip is a link to one that is never changed, and is
    already compiled: copying a thousand files per test would take longer than
    most of the tests."""
    whole = make_venv(shared_dir() / "whole")
    subprocess.run([str(whole / "bin" / "python"), "-I", "-m", "compileall", "-q", str(whole / "lib")],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    path = shared_dir() / "full"
    shutil.copytree(template_bare(), path, symlinks=True)
    site, = path.glob("lib/python*/site-packages")
    for entry in whole.glob("lib/python*/site-packages/pip*"):
        if entry.name == "pip":
            (site / "pip").symlink_to(entry)
        else:
            shutil.copytree(entry, site / entry.name)
    return path


# --------------------------------------------------------------------------
# Packages
# --------------------------------------------------------------------------

def norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def slug(name):
    return re.sub(r"[-_.]+", "_", name)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def dist_files(name, version="1.0", *, requires=(), modules=None, top_level=True, meta=(),
               entry_points="", tag="py3-none-any"):
    """({dist-info directory}, {path: text}) of an installable package. Its one
    module is named after it, unless `modules` says otherwise."""
    if modules is None:
        modules = {f"{slug(name)}.py": f"VERSION = {version!r}\n"}
    info = f"{slug(name)}-{version}.dist-info"
    files = dict(modules)
    files[f"{info}/METADATA"] = "\n".join([
        "Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}",
        *[f"Requires-Dist: {r}" for r in requires], *meta, "", ""])
    files[f"{info}/WHEEL"] = ("Wheel-Version: 1.0\nGenerator: tests\nRoot-Is-Purelib: true\n"
                              f"Tag: {tag}\n")
    if top_level:
        tops = {top_level} if isinstance(top_level, str) else {
            p.split("/")[0].removesuffix(".py") for p in modules if p.endswith((".py", ".pyi"))}
        files[f"{info}/top_level.txt"] = "".join(f"{t}\n" for t in sorted(tops))
    if entry_points:
        files[f"{info}/entry_points.txt"] = entry_points
    return info, files


def with_record(info, files):
    rows = []
    for path, text in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).rstrip(b"=")
        rows.append(f"{path},sha256={digest.decode()},{len(text.encode())}")
    return {**files, f"{info}/RECORD": "\n".join([*rows, f"{info}/RECORD,,", ""])}


def make_wheel(directory, name, version="1.0", *, tag="py3-none-any", **kwargs):
    info, files = dist_files(name, version, tag=tag, **kwargs)
    path = Path(directory) / f"{slug(name)}-{version}-{tag}.whl"
    with zipfile.ZipFile(path, "w") as zf:
        for arcname, text in with_record(info, files).items():
            zf.writestr(arcname, text)
    return path


# A PEP 517 backend that needs nothing but itself. Importing it is what
# "running a package's code" means here, so that is what leaves a mark.
BACKEND = '''\
import os, sys, time, zipfile
MARKER, FAIL, SLEEP = {marker!r}, {fail!r}, {sleep!r}
NAME, INFO, FILES, TAG = {wheel!r}, {info!r}, {files!r}, {tag!r}
if MARKER:
    with open(MARKER, "a") as fh:
        fh.write("backend ran\\n")

def _write(directory, files):
    if SLEEP:
        time.sleep(SLEEP)
    if FAIL:
        print("compiling the widget")
        sys.stderr.write(FAIL + "\\n")
        raise SystemExit(1)
    with zipfile.ZipFile(os.path.join(directory, NAME), "w") as zf:
        for path, text in files.items():
            zf.writestr(path, text)
        zf.writestr(INFO + "/RECORD", "".join(p + ",,\\n" for p in [*files, INFO + "/RECORD"]))
    return NAME

def get_requires_for_build_wheel(config_settings=None):
    return []

get_requires_for_build_editable = get_requires_for_build_sdist = get_requires_for_build_wheel

def build_wheel(directory, config_settings=None, metadata_directory=None):
    return _write(directory, FILES)

def build_editable(directory, config_settings=None, metadata_directory=None):
    here = os.path.dirname(os.path.abspath(__file__))
    files = {{p: t for p, t in FILES.items() if p.startswith(INFO)}}
    files["_editable_" + NAME.split("-")[0] + ".pth"] = here + "\\n"
    return _write(directory, files)
'''


def project_files(name, version="1.0", *, marker="", fail="", sleep=0, tag="py3-none-any",
                  build_requires=(), **kwargs):
    info, files = dist_files(name, version, tag=tag, **kwargs)
    backend = BACKEND.format(marker=str(marker), fail=fail, sleep=sleep, info=info, files=files,
                             wheel=f"{slug(name)}-{version}-{tag}.whl", tag=tag)
    modules = {p: t for p, t in files.items() if not p.startswith(info)}
    return {
        **modules, "in_tree_backend.py": backend,
        "PKG-INFO": files[f"{info}/METADATA"],
        "pyproject.toml": f'[build-system]\nrequires = {json.dumps(list(build_requires))}\n'
                          'build-backend = "in_tree_backend"\nbackend-path = ["."]\n',
    }


def make_sdist(directory, name, version="1.0", **kwargs):
    top = f"{slug(name)}-{version}"
    path = Path(directory) / f"{top}.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for arcname, text in project_files(name, version, **kwargs).items():
            member = tarfile.TarInfo(f"{top}/{arcname}")
            member.size = len(text.encode())
            tar.addfile(member, io.BytesIO(text.encode()))
    return path


def make_project(directory, name, version="1.0", **kwargs):
    """The same thing as an unpacked directory, for editable installs."""
    directory.mkdir(parents=True)
    for path, text in project_files(name, version, **kwargs).items():
        (directory / path).parent.mkdir(parents=True, exist_ok=True)
        (directory / path).write_text(text)
    return directory


class Venv:
    """A throwaway environment, copied from a template."""

    def __init__(self, path, template):
        self.path = Path(path)
        shutil.copytree(template, self.path, symlinks=True)
        self.python = self.path / "bin" / "python"
        self.site, = self.path.glob("lib/python*/site-packages")

    def add(self, name, version="1.0", *, requested=True, direct_url=None, requires=(), **kwargs):
        """Install a package the way pip leaves it, without running pip."""
        info, files = dist_files(name, version, requires=requires, **kwargs)
        files[f"{info}/INSTALLER"] = "pip\n"
        if requested:
            files[f"{info}/REQUESTED"] = ""
        if direct_url is not None:
            files[f"{info}/direct_url.json"] = json.dumps(direct_url)
        for path, text in with_record(info, files).items():
            (self.site / path).parent.mkdir(parents=True, exist_ok=True)
            (self.site / path).write_text(text)
        return self

    def add_editable(self, name, version, project, **kwargs):
        self.add(name, version, modules={f"_editable_{slug(name)}.pth": f"{project}\n"},
                 top_level=False,
                 direct_url={"url": Path(project).as_uri(), "dir_info": {"editable": True}}, **kwargs)
        return self

    def add_metadata(self, directory, metadata):
        """A distribution whose metadata says exactly `metadata`."""
        info = self.site / f"{directory}.dist-info"
        info.mkdir()
        if metadata is not None:
            (info / "METADATA").write_text(metadata)
        (info / "INSTALLER").write_text("pip\n")
        (info / "RECORD").write_text("")
        return self

    def installed(self):
        """{normalized name: version}, read from disk; pip itself left out."""
        found = {}
        for path in self.site.glob("*.dist-info/METADATA"):
            fields = dict(re.findall(r"^(Name|Version): (.*)$", path.read_text(), re.M))
            found[norm(fields["Name"])] = fields["Version"]
        return {n: v for n, v in found.items() if n not in ("pip", "setuptools", "wheel")}

    def importable(self, module):
        return subprocess.run([str(self.python), "-I", "-c", f"import {module}"],
                              capture_output=True).returncode == 0

    def snapshot(self):
        """Everything about every file, to the byte."""
        found = {}
        for path in [self.path, *self.path.rglob("*")]:
            info = path.lstat()
            if path.is_symlink():
                body = os.readlink(path)
            else:
                body = sha256(path.read_bytes()) if path.is_file() else ""
            found[str(path.relative_to(self.path))] = (
                stat.filemode(info.st_mode), body, info.st_mtime_ns if not path.is_dir() else 0)
        return found

    def own_pip(self):
        """A pip of its own, to be changed at will."""
        pip = self.site / "pip"
        if pip.is_symlink():
            whole = pip.resolve()
            pip.unlink()
            shutil.copytree(whole, pip)
        return pip

    def patch_pip(self, code):
        """Run `code` at the start of every `python -m pip` here. It has `argv`."""
        main = self.own_pip() / "__main__.py"
        original = main.read_text()
        main.write_text("import sys\nargv = sys.argv\n" + textwrap.dedent(code) + "\n" + original)


# --------------------------------------------------------------------------
# Running the tool
# --------------------------------------------------------------------------

# Runs a child's `-I -c SCRIPT` for real, after dressing this interpreter up as
# the one described in a JSON file.
STAGE = """\
import collections, json, os, platform, site, sys, sysconfig
with open(sys.argv[1]) as fh:
    fake = json.load(fh)
script = sys.argv[2]
sys.argv = ["-c", *sys.argv[3:]]
sys.executable = fake["path"]
if fake["version"]:
    info = collections.namedtuple("version_info", "major minor micro releaselevel serial")
    sys.version_info = info(*map(int, fake["version"].split(".")), "final", 0)
    sys.version = fake["version"] + sys.version[sys.version.index(" "):]
    platform.python_version = lambda: fake["version"]
real_path, real_paths = sysconfig.get_path, sysconfig.get_paths()
real_var = sysconfig.get_config_var
faked = {"stdlib": fake["stdlib"], "platstdlib": fake["stdlib"]} if fake["managed"] else {}
sysconfig.get_path = lambda name, *a, **k: faked.get(name) or (
    real_paths[name] if not a and not k else real_path(name, *a, **k))
sysconfig.get_paths = lambda *a, **k: {**real_paths, **faked}
if fake["free_threaded"]:
    sysconfig.get_config_var = lambda n: 1 if n == "Py_GIL_DISABLED" else real_var(n)
    sys._is_gil_enabled = lambda: False
    sys.abiflags = "t"
if not fake["venv"]:
    sys.prefix = sys.exec_prefix = sys.base_prefix = sys.base_exec_prefix = fake["prefix"]
exec(compile(script, "<string>", "exec"), {"__name__": "__main__"})
"""


class PlmCase(unittest.TestCase):
    """A source venv, a target venv, an index of local files, and the tool."""

    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plm_test_")).resolve()
        self.addCleanup(self._rmtree)
        for name in ("home", "index", "tmpdir", "cwd"):
            (self.tmp / name).mkdir(mode=0o700)
            setattr(self, name, self.tmp / name)
        self.marker = self.tmp / "code_was_run"
        self.spawn_log = self.tmp / "spawns.jsonl"
        self.calls = self.tmp / "calls.log"
        self.globs = []
        self.hook = {}
        self.source_before = None
        self.log_expected = True
        self.src = Venv(self.tmp / "src", template_bare())
        self.dst = Venv(self.tmp / "dst", template_full())

    def _rmtree(self):
        # Some tests take write permission away.
        for path in [self.tmp, *self.tmp.rglob("*")]:
            if path.is_dir() and not path.is_symlink():
                with contextlib.suppress(OSError):
                    path.chmod(0o700)
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _changed(before, after):
        return sorted(p for p in {*before, *after} if before.get(p) != after.get(p))

    # -- the environment --------------------------------------------------

    def wheel(self, name, version="1.0", **kwargs):
        return make_wheel(self.index, name, version, **kwargs)

    def sdist(self, name, version="1.0", **kwargs):
        kwargs.setdefault("marker", self.marker)
        return make_sdist(self.index, name, version, **kwargs)

    def code_ran(self):
        return self.marker.exists()

    def env(self, **extra):
        env = {"HOME": str(self.home), "PATH": SYSTEM_PATH, "TERM": "dumb", "LANG": "en_US.UTF-8",
               "TMPDIR": str(self.tmpdir), "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(self.index),
               "PLM_TEST_HOOK": json.dumps({"globs": self.globs, "spawns": str(self.spawn_log),
                                            **self.hook})}
        for key, value in extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)
        return env

    def command(self, *args, runner=None):
        # Run by the target's own python, so that even a default is a throwaway one.
        return [str(runner or self.dst.python), str(script_copy()), "--ascii", *map(str, args)]

    def start(self):
        self.source_before = self.src.snapshot()

    def finish(self):
        """Promises that every run keeps, whatever the test is about."""
        self.assertEqual(self._changed(self.source_before, self.src.snapshot()), [],
                         "the source was changed")
        self.assertEqual([p.name for p in self.tmpdir.iterdir()], [], "temporary files left behind")
        for path in self.home.glob(".paklibmigrate[._]*"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, f"{path.name} is not 0600")
        self.assert_spawns_were_private()
        if self.log_expected:
            self.assert_spawns_were_audited()

    def run_tool(self, *args, env=None, cwd=None, runner=None, timeout=TIMEOUT):
        self.start()
        res = subprocess.run(
            self.command(*args, runner=runner), capture_output=True, text=True,
            stdin=subprocess.DEVNULL, env=env or self.env(), cwd=cwd or self.cwd, timeout=timeout)
        res.all = res.stdout + res.stderr
        self.assertNotIn("Traceback (most recent call last)", res.stderr, res.stderr)
        self.finish()
        return res

    def migrate(self, *args, **kwargs):
        return self.run_tool("--from", self.src.path, "--to", self.dst.path, *args, **kwargs)

    def expect(self, code, *args, **kwargs):
        res = self.migrate(*args, **kwargs)
        self.assertEqual(res.returncode, code, res.all)
        return res

    def run_tty(self, *args, answers=(), env=None, deadline=180, runner=None):
        """Run on a terminal. `answers` are (pattern, reply): whenever new output
        matches a pattern, its reply is typed, sent if it is a signal, or called
        for what to type. Returns (exit code, output)."""
        self.start()
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        proc = subprocess.Popen(
            self.command(*args, runner=runner), stdin=slave, stdout=slave, stderr=slave,
            env=env or self.env(COLUMNS="140"), cwd=self.cwd, start_new_session=True)
        os.close(slave)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        text, seen, end = "", 0, time.monotonic() + deadline
        while time.monotonic() < end:
            if not select.select([master], [], [], 0.1)[0]:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            text += chunk.decode("utf-8", "replace")
            for pattern, reply in answers:
                if re.search(pattern, text[seen:]):
                    seen = len(text)
                    if isinstance(reply, signal.Signals):
                        proc.send_signal(reply)
                    else:
                        os.write(master, (reply() if callable(reply) else reply).encode())
                    break
        try:
            proc.wait(timeout=max(1.0, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            self.fail(f"still waiting for an answer:\n{text}")
        text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\r", "", text)
        self.assertNotIn("Traceback (most recent call last)", text, text)
        self.finish()
        return proc.returncode, text

    def migrate_tty(self, *args, **kwargs):
        return self.run_tty("--from", self.src.path, "--to", self.dst.path, *args, **kwargs)

    # -- what it did --------------------------------------------------------

    def spawns(self):
        if not self.spawn_log.exists():
            return []
        return [json.loads(line) for line in self.spawn_log.read_text().splitlines()]

    @staticmethod
    def script_of(spawn):
        """The code of a `python -c CODE` (pip has a -c of its own)."""
        for flag, value in zip(spawn["args"][1:], spawn["args"][2:]):
            if flag in ("-m", "-c") or not flag.startswith("-"):
                return value if flag == "-c" else None
        return None

    def arguments(self):
        """Every argument of every process, except the code of a -c."""
        return [a for s in self.spawns() for a in s["args"] if a != self.script_of(s)]

    def spawn_lines(self):
        return [shlex.join(s["args"]) for s in self.spawns()]

    @staticmethod
    def runs_pip(script):
        return script is not None and "pip" in script and "run_module" in script

    def pip_calls(self, *words):
        """The argument lists, after `-m pip`, of calls that have all of `words`.
        pip may also be started by a script that first takes away what it must
        not be able to do: what follows that script counts then."""
        calls = []
        for spawn in self.spawns():
            args, script = spawn["args"], self.script_of(spawn)
            if "pip" in args and args[args.index("pip") - 1] == "-m":
                rest = args[args.index("pip") + 1:]
            elif self.runs_pip(script):
                rest = args[args.index(script) + 1:]
            else:
                continue
            if all(w in rest for w in words):
                calls.append(rest)
        return calls

    def target_installs(self):
        """pip install calls that would really change something, the target included."""
        return [c for c in self.pip_calls("install") if "--dry-run" not in c]

    def log_text(self):
        path = self.home / ".paklibmigrate.log"
        return path.read_text() if path.exists() else ""

    def history(self):
        path = self.home / ".paklibmigrate_history.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def record(self):
        records = self.history()
        self.assertEqual(len(records), 1, "expected exactly one history record")
        return records[0]

    def rollbacks(self):
        return sorted(self.home.glob(".paklibmigrate_rollback_*.json"))

    def everything_written(self, res=None):
        """All the text a run left anywhere a person could read it."""
        parts = [p.read_text(errors="replace") for p in self.home.rglob("*") if p.is_file()
                 and p.name.startswith(".paklibmigrate")]
        return "\n".join([*parts, res.all if res is not None else ""])

    # -- assertions -----------------------------------------------------------

    def assert_target(self, **versions):
        self.assertEqual(self.dst.installed(),
                         {norm(n): v for n, v in versions.items()})

    def assert_unchanged(self, before):
        self.assertEqual(self._changed(before, self.dst.snapshot()), [], "the target was changed")

    def assert_spawns_were_private(self):
        for spawn in self.spawns():
            line = shlex.join(spawn["args"])[:300]
            self.assertEqual(spawn["event"], "subprocess.Popen", line)
            self.assertIsNotNone(spawn["cwd"], f"inherits the working directory: {line}")
            self.assertEqual(spawn["listing"], [], f"not an empty directory: {line}")
            self.assertEqual(spawn["mode"] & 0o077, 0, f"not a private directory: {line}")
            self.assertIsNotNone(spawn["env"], f"inherits the environment: {line}")
            self.assertEqual([k for k in FORBIDDEN_ENV if k in spawn["env"]], [], line)
            for key, value in REQUIRED_ENV.items():
                self.assertEqual(spawn["env"].get(key), value, f"{key} for {line}")
            script = self.script_of(spawn)
            # Not pip itself, which may need the user site (for a keyring, say).
            if script is not None and not self.runs_pip(script):
                self.assertIn("-I", spawn["args"], line)
            self.assertNotEqual(os.path.basename(spawn["args"][0]), "sudo", line)

    def assert_spawns_were_audited(self):
        log = self.log_text()
        wanted = collections.Counter(self.spawn_lines())
        for line, count in wanted.items():
            found = log.count(f"AUDIT: {line} -> exit ")
            self.assertEqual(found, count, f"started {count} time(s), audited {found}: {line[:300]}")
        lines = [l for l in log.splitlines() if re.search(r"\] AUDIT: .* -> exit -?\d+", l)
                 and "(dry-run" not in l]
        self.assertEqual(len(lines), sum(wanted.values()), "AUDIT lines for things that never ran")

    def names(self, entries):
        return sorted(norm(e["name"] if isinstance(e, dict) else e) for e in entries)

    def plan(self, *args, code=EXIT_FOUND, **kwargs):
        """The plan of `--json`, after checking that stdout is nothing else."""
        res = self.expect(code, "--json", *args, **kwargs)
        return json.loads(res.stdout)

    def exported(self, *args, code=EXIT_OK):
        """{name: spec} of what --export would carry over: the cheapest way to
        see a selection, since it needs neither an index nor a target."""
        out = self.tmp / "exported.txt"
        out.unlink(missing_ok=True)
        res = self.expect(code, "--export", out, *args)
        self.last = res
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        found = {}
        for line in out.read_text().splitlines():
            line = line.split(" #")[0].strip()
            if line and not line.startswith("#"):
                name, spec = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)\s*(.*)", line).groups()
                found[norm(name)] = spec.replace(" ", "")
        return found

    def fake_python(self, path, venv, *, version="", managed=False, is_venv=False,
                    free_threaded=False):
        """An interpreter at `path` that is really `venv`'s, but describes itself
        as told: any version, not a venv, or externally managed."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        state = Path(tempfile.mkdtemp(dir=self.tmp, prefix="fake_"))
        stdlib = state / "stdlib"
        stdlib.mkdir()
        if managed:
            (stdlib / "EXTERNALLY-MANAGED").write_text("[externally-managed]\nError=managed\n")
        (state / "stage.py").write_text(STAGE)
        (state / "fake.json").write_text(json.dumps({
            "path": str(path), "version": version, "venv": is_venv, "prefix": str(state),
            "stdlib": str(stdlib), "managed": managed, "free_threaded": free_threaded}))
        path.write_text("#!/bin/bash\n" + textwrap.dedent(f"""\
            echo "$0 $*" >> "{self.calls}"
            [ /dev/stdin -ef /dev/null ] || echo "stdin is not /dev/null" >> "{self.calls}"
            opts=()
            while [ $# -gt 0 ]; do
              if [ "$1" = -c ]; then
                shift
                exec "{venv.python}" "${{opts[@]}}" "{state}/stage.py" "{state}/fake.json" "$@"
              fi
              case "$1" in -*) opts+=("$1"); shift;; *) break;; esac
              if [ "${{opts[${{#opts[@]}}-1]}}" = -m ]; then break; fi
            done
            exec "{venv.python}" "${{opts[@]}}" "$@"
            """))
        path.chmod(0o755)
        return path


# --------------------------------------------------------------------------
# A whole migration
# --------------------------------------------------------------------------

class EndToEndCase(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("Demo_App", "1.0", requires=["demo-lib>=1.0"])
        self.src.add("demo-lib", "1.0", requested=False)
        self.src.add("solo", "2.0")
        for version in ("1.0", "1.1"):
            self.wheel("Demo_App", version, requires=["demo-lib>=1.0"])
        self.wheel("demo-lib", "1.0")
        self.wheel("demo-lib", "1.2")
        self.wheel("solo", "2.0")


class TestOneRun(EndToEndCase):
    """One plain `-y` run, looked at from every side."""

    @classmethod
    def setUpClass(cls):
        cls.case = EndToEndCase()
        cls.addClassCleanup(cls.case.doCleanups)
        cls.case.setUp()
        cls.res = cls.case.expect(EXIT_OK, "-y", "--summary-json")

    def setUp(self):
        for name in ("tmp", "home", "cwd", "tmpdir", "src", "dst", "spawn_log"):
            setattr(self, name, getattr(self.case, name))

    def test_top_level_packages_arrive_with_their_dependencies(self):
        self.assert_target(demo_app="1.1", demo_lib="1.2", solo="2.0")
        for module in ("Demo_App", "demo_lib", "solo"):
            self.assertTrue(self.dst.importable(module), module)
        self.assertRegex(self.res.all, r"(?i)source was not (changed|touched|modified)")

    def test_history_record(self):
        record = self.record()
        self.assertEqual([k for k in HISTORY_KEYS if k not in record], [])
        self.assertRegex(record["version"], r"^1\.0\.0$")
        self.assertEqual(Path(record["source"]["path"]).parent.parent, self.src.path)
        self.assertEqual(record["source"]["version"], record["target_version"])
        self.assertTrue(record["target_version"].startswith(PY + "."), record["target_version"])
        self.assertEqual(Path(record["python"]).parent.parent, self.dst.path)
        self.assertEqual(record["installer"], "pip")
        self.assertEqual((record["scope"], record["versions"]), ("top", "min"))
        self.assertIs(record["rehearsed"], True)
        self.assertIs(record["interrupted"], False)
        self.assertIs(record["dry_run"], False)
        self.assertEqual(record["exit_code"], 0)
        self.assertGreater(record["elapsed_secs"], 0)
        # Only what was asked for was selected; the dependency came along.
        self.assertIn("solo", json.dumps(record["selected"]))
        moved = {norm(m["name"]): (m["from"], m["to"]) for m in record["migrated"]}
        self.assertEqual(moved["demo-app"], ("1.0", "1.1"))
        self.assertEqual(moved["solo"], ("2.0", "2.0"))
        for key in ("failures", "new_conflicts", "conflicts", "import_failures"):
            self.assertEqual(record[key], [], key)
        self.assertEqual([str(p) for p in self.rollbacks()], [record["rollback"]])

    def test_summary_json_is_the_same_record_and_nothing_else_on_stdout(self):
        self.assertEqual(json.loads(self.res.stdout), self.record())

    def test_rollback_file_knows_what_was_added(self):
        path, = self.rollbacks()
        self.assertRegex(path.name, r"^\.paklibmigrate_rollback_\d{8}_\d{6}\.json$")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        data = json.loads(path.read_text())
        text = json.dumps(data)
        for wanted in (r"(?i)demo[-_]lib", r"solo", r"1\.2", re.escape(str(self.dst.path))):
            self.assertRegex(text, wanted)

    def test_the_source_is_only_ever_probed_in_isolated_mode(self):
        mine = [s["args"] for s in self.spawns() if s["args"][0].startswith(str(self.src.path))]
        self.assertTrue(mine)
        for args in mine:
            self.assertIn("-I", args[1:4])
            self.assertIn("-c", args[1:5])

    def test_target_gets_exactly_the_rehearsed_files_offline(self):
        installs = self.target_installs()
        self.assertEqual(len(installs), 2, "one rehearsal, one installation")
        for call in installs:
            for flag in ("--no-index", "--no-deps", "--require-hashes"):
                self.assertIn(flag, call)
            self.assertTrue(any(a.startswith("--find-links") for a in call), call)
        lines = self.spawn_lines()
        venv = [i for i, l in enumerate(lines) if " -m venv " in l]
        self.assertTrue(venv, "no rehearsal venv was made")
        last_install = max(i for i, l in enumerate(lines)
                           if "--require-hashes" in l and "--dry-run" not in l)
        self.assertLess(venv[0], last_install)

    def test_everything_is_private_and_cleaned_up(self):
        self.assertEqual(list(self.tmpdir.iterdir()), [])
        names = {p.name for p in self.home.glob(".paklibmigrate*")}
        self.assertLessEqual({".paklibmigrate.log", ".paklibmigrate_history.jsonl",
                              ".paklibmigrate.lock"}, names)
        for path in self.home.glob(".paklibmigrate*"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path.name)
        self.assertEqual(list(self.cwd.iterdir()), [])

    def test_log_names_the_run_and_every_command(self):
        self.assertRegex(self.log_text(), r"run started: .*--from .* -y")
        self.assert_spawns_were_audited()
        self.assertGreater(self.log_text().count("AUDIT: "), 8)


class TestMoreRuns(EndToEndCase):

    def test_a_second_run_finds_nothing_left_to_do(self):
        self.expect(EXIT_OK, "-y")
        before = self.dst.snapshot()
        self.expect(EXIT_OK, "-y")
        self.assert_unchanged(before)
        record = self.history()[-1]
        self.assertEqual(record["migrated"], [])
        self.assertEqual(self.names(record["already"])[:1], ["demo-app"])
        self.assertIn("solo", self.names(record["already"]))
        self.assertEqual(len(self.rollbacks()), 1, "a run that changed nothing left a rollback")

    def test_default_target_is_the_python_running_the_script(self):
        res = self.run_tool("--from", self.src.path, "-y")
        self.assertEqual(res.returncode, 0, res.all)
        self.assertIn("solo", self.dst.installed())

    def test_interpreter_paths_and_relative_paths_are_accepted(self):
        res = self.run_tool("--from", "../src/bin/python", "--to", "../dst", "--json", cwd=self.cwd)
        self.assertEqual(res.returncode, EXIT_FOUND, res.all)

    def test_verbose_and_quiet(self):
        res = self.expect(EXIT_FOUND, "--check-only", "-q")
        self.assertEqual(res.stdout.strip(), "")
        self.expect(EXIT_OK, "-y", "-v")
        self.assertIn("solo", self.dst.installed())


class TestMigration(PlmCase):

    def test_entry_point_scripts_work_on_the_target(self):
        scripts = "[console_scripts]\ntooly = tooly:main\n"
        modules = {"tooly.py": "def main():\n    print('tooly ran')\n"}
        self.src.add("tooly", modules=modules)
        self.wheel("tooly", modules=modules, entry_points=scripts)
        self.expect(EXIT_OK, "-y")
        out = subprocess.run([str(self.dst.path / "bin" / "tooly")], capture_output=True, text=True)
        self.assertEqual(out.stdout, "tooly ran\n", out.stderr)

    def test_a_damaged_distribution_is_reported_not_fatal(self):
        self.src.add("solo")
        self.src.add_metadata("broken-1.0", None)
        self.wheel("solo")
        res = self.expect(EXIT_OK, "-y")
        self.assert_target(solo="1.0")
        self.assertIn("broken", res.all)

    def test_metadata_that_is_not_utf_8(self):
        self.src.add("solo")
        self.wheel("solo")
        info = self.src.site / "latin-1.0.dist-info"
        info.mkdir()
        (info / "METADATA").write_bytes(b"Metadata-Version: 2.1\nName: latin\nVersion: 1.0\n"
                                        b"Author: Andr\xe9\n\nna\xefve\n")
        self.wheel("latin")
        res = self.expect(EXIT_OK, "-y")
        # Migrated or reported as damaged, but not lost without a word.
        self.assertIn("latin", res.all)
        self.assertEqual(self.dst.installed().get("solo"), "1.0")

    def test_old_style_egg_info_counts_too(self):
        info = self.src.site / "oldie-1.0.egg-info"
        info.mkdir()
        (info / "PKG-INFO").write_text("Metadata-Version: 1.1\nName: oldie\nVersion: 1.0\n")
        self.wheel("oldie")
        self.expect(EXIT_OK, "-y")
        self.assert_target(oldie="1.0")

    def test_a_reader_that_goes_away_is_not_an_error(self):
        self.src.add("solo")
        self.wheel("solo")
        self.start()
        proc = subprocess.Popen(
            self.command("--from", self.src.path, "--to", self.dst.path, "--check-only"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
            env=self.env(), cwd=self.cwd)
        proc.stdout.close()
        err = proc.stderr.read()
        proc.stderr.close()
        proc.wait(timeout=TIMEOUT)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("Exception ignored", err)

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_without_a_place_for_the_rollback_nothing_is_installed(self):
        self.src.add("solo")
        self.wheel("solo")
        before = self.dst.snapshot()
        self.log_expected = False   # there is nowhere to write that either
        self.home.chmod(0o555)
        try:
            res = self.migrate("-y", "--no-lock")
        finally:
            self.home.chmod(0o755)
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        self.assert_unchanged(before)

    def test_nothing_on_the_source_is_not_an_error(self):
        before = self.dst.snapshot()
        self.expect(EXIT_OK, "-y")
        self.expect(EXIT_OK, "--check-only")
        self.assert_unchanged(before)

    def test_what_was_a_dependency_and_is_no_longer_needed_is_said_so(self):
        self.src.add("app", "1.0", requires=["oldlib"]).add("oldlib", requested=False)
        self.wheel("app", "2.0")
        self.wheel("oldlib")
        res = self.expect(EXIT_OK, "-y")
        self.assert_target(app="2.0")
        self.assertEqual(self.names(self.record()["no_longer_needed"]), ["oldlib"])
        self.assertRegex(res.stdout, r"(?i)no longer needed")


    def test_dependencies_lost_with_a_dropped_package_are_named(self):
        self.src.add("app", requires=["helper"]).add("helper", requested=False).add("solo")
        self.wheel("helper")
        self.wheel("solo")
        res = self.expect(EXIT_FAILURES, "-y")
        self.assert_target(solo="1.0")
        self.assertRegex(res.stdout, r"\bhelper\b")

    def test_follow_up_steps_are_printed_and_never_run(self):
        mark = {"playwright/__init__.py": "", "playwright/__main__.py":
                f"open({str(self.marker)!r}, 'a').close()\n"}
        self.src.add("playwright", modules=mark).add("ipykernel")
        self.wheel("playwright", modules=mark)
        self.wheel("ipykernel")
        res = self.expect(EXIT_OK, "-y")
        self.assertIn("-m playwright install", res.stdout)
        self.assertRegex(res.stdout, r"ipykernel.*install")
        self.assertFalse(self.code_ran())


# --------------------------------------------------------------------------
# Selection
# --------------------------------------------------------------------------

class TestScope(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("app", requires=["lib"], requested=True)
        self.src.add("lib", requested=False)
        self.src.add("asked", requires=[], requested=True)
        self.src.add("parent", requires=["asked"], requested=False)

    def test_top_is_the_default_and_means_nothing_else_needs_it(self):
        self.assertEqual(sorted(self.exported()), ["app", "parent"])
        self.assertEqual(sorted(self.exported("--scope", "top")), ["app", "parent"])

    def test_requested_goes_by_pips_marker(self):
        self.assertEqual(sorted(self.exported("--scope", "requested")), ["app", "asked"])

    def test_all(self):
        self.assertEqual(sorted(self.exported("--scope", "all")), ["app", "asked", "lib", "parent"])

    def test_scope_reaches_the_plan_and_the_record(self):
        for name in ("app", "lib", "asked", "parent"):
            self.wheel(name)
        self.expect(EXIT_OK, "-y", "--scope", "requested")
        self.assertEqual(self.record()["scope"], "requested")
        self.assertEqual(self.names(self.record()["selected"]), ["app", "asked"])
        self.assert_target(app="1.0", asked="1.0")


class TestScopeGraph(PlmCase):

    def test_an_extra_is_not_a_requirement(self):
        self.src.add("app", requires=['lib; extra == "fancy"']).add("lib")
        self.assertEqual(sorted(self.exported()), ["app", "lib"])

    def test_a_marker_that_does_not_apply_is_not_a_requirement(self):
        # Markers can only be evaluated by the copy of packaging inside pip.
        self.src = Venv(self.tmp / "src_with_pip", template_full())
        self.src.add("app", requires=['lib; python_version < "3"', 'other; python_version > "3"'])
        self.src.add("lib").add("other")
        self.assertEqual(sorted(self.exported()), ["app", "lib"])

    def test_requirements_of_an_editable_do_not_hide_a_package(self):
        project = make_project(self.tmp / "project", "mine")
        self.src.add_editable("mine", "1.0", project, requires=["lib"]).add("lib")
        self.assertEqual(sorted(self.exported()), ["lib"])

    def test_a_package_that_requires_itself_is_still_top_level(self):
        self.src.add("app", requires=["app", 'app[x]; extra == "all"'])
        self.assertEqual(sorted(self.exported()), ["app"])

    def test_a_cycle_at_the_top_loses_nothing(self):
        for where in (self.src.add, self.wheel):
            where("ping", requires=["pong"])
            where("pong", requires=["ping"])
            where("solo")
        self.assertIn("solo", self.exported())
        self.assertTrue({"ping", "pong"} & set(self.exported()))
        self.expect(EXIT_OK, "-y")
        self.assert_target(ping="1.0", pong="1.0", solo="1.0")

    def test_two_separate_cycles_are_both_kept(self):
        for a, b in (("a1", "a2"), ("b1", "b2")):
            self.src.add(a, requires=[b]).add(b, requires=[a])
        names = set(self.exported())
        self.assertTrue(names & {"a1", "a2"})
        self.assertTrue(names & {"b1", "b2"})

    def test_a_cycle_hanging_off_a_root_is_reached_through_it(self):
        self.src.add("app", requires=["x1"]).add("x1", requires=["x2"]).add("x2", requires=["x1"])
        self.assertEqual(sorted(self.exported()), ["app"])

    def test_names_are_matched_however_they_are_spelt(self):
        self.src.add("app", requires=["Some.Lib_Name"]).add("some-lib-name")
        self.assertEqual(sorted(self.exported()), ["app"])


class TestFilters(PlmCase):

    def setUp(self):
        super().setUp()
        for name in ("Foo_Bar", "foo-baz", "other"):
            self.src.add(name)

    def test_only_matches_normalized_names_whatever_the_case(self):
        self.assertEqual(sorted(self.exported("--only", "FOO.bar")), ["foo-bar"])
        self.assertEqual(sorted(self.exported("--only", "Foo_*")), ["foo-bar", "foo-baz"])
        self.assertEqual(sorted(self.exported("--only", "foo-bar", "oth*")), ["foo-bar", "other"])

    def test_exclude(self):
        self.assertEqual(sorted(self.exported("--exclude", "foo_B*")), ["other"])

    def test_only_and_exclude_together(self):
        self.assertEqual(sorted(self.exported("--only", "foo*", "--exclude", "*baz")), ["foo-bar"])

    def test_excluded_packages_are_not_migrated(self):
        for name in ("Foo_Bar", "foo-baz", "other"):
            self.wheel(name)
        self.expect(EXIT_OK, "-y", "--exclude", "foo-baz", "other")
        self.assert_target(foo_bar="1.0")

    def test_pip_and_stdlib_backports_are_skipped_with_a_reason(self):
        for name in ("pip", "setuptools", "wheel", "enum34", "dataclasses", "futures"):
            self.src.add(name, modules={})
        res = self.migrate("--export", self.tmp / "out.txt")
        self.assertEqual(res.returncode, 0, res.all)
        self.assertEqual(sorted(self.exported()), ["foo-bar", "foo-baz", "other"])
        for name in ("Foo_Bar", "foo-baz", "other", "enum34"):
            self.wheel(name)
        self.expect(EXIT_OK, "-y")
        reasons = {norm(s["name"]): s["reason"] for s in self.record()["skipped"]}
        for name in ("setuptools", "enum34", "dataclasses", "futures"):
            self.assertTrue(reasons.get(name), f"{name} was dropped without a word")
        self.assertNotIn("enum34", self.dst.installed())

    def test_include_puts_a_skipped_package_back(self):
        self.src.add("setuptools", "70.0", modules={}).add("enum34", modules={})
        self.assertEqual(sorted(self.exported("--include", "setup*")),
                         ["foo-bar", "foo-baz", "other", "setuptools"])

    def test_include_puts_a_dependency_back(self):
        self.src.add("app", requires=["lib"]).add("lib", requested=False)
        self.assertNotIn("lib", self.exported())
        self.assertIn("lib", self.exported("--include", "LIB"))

    def test_filters_that_match_nothing(self):
        before = self.dst.snapshot()
        res = self.migrate("-y", "--only", "nothing-like-this")
        self.assertEqual(res.returncode, 0, res.all)
        self.assert_unchanged(before)


# --------------------------------------------------------------------------
# Versions
# --------------------------------------------------------------------------

class TestVersionSpecs(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("three", "1.2.3").add("one", "5").add("local", "2.0+cu118")

    def test_min_is_the_default(self):
        self.assertEqual(self.exported(), {"three": ">=1.2.3", "one": ">=5", "local": ">=2.0"})
        self.assertEqual(self.exported("--versions", "min"), self.exported())

    def test_compatible(self):
        specs = self.exported("--versions", "compatible")
        self.assertEqual(specs["three"], "~=1.2.3")
        self.assertEqual(specs["local"], "~=2.0")
        # ~=5 is not valid: a one-part version becomes a range.
        self.assertEqual(sorted(specs["one"].split(",")), ["<6", ">=5"])

    def test_exact(self):
        self.assertEqual(self.exported("--versions", "exact"),
                         {"three": "==1.2.3", "one": "==5", "local": "==2.0"})

    def test_latest_has_no_constraint(self):
        self.assertEqual(self.exported("--versions", "latest"), {"three": "", "one": "", "local": ""})

    def test_spec_overrides_one_package(self):
        specs = self.exported("--spec", "Three<2", "--spec", "one==5.*")
        self.assertEqual((specs["three"], specs["one"], specs["local"]), ("<2", "==5.*", ">=2.0"))

    def test_spec_for_something_not_selected_is_a_warning(self):
        specs = self.exported("--spec", "absent<3")
        self.assertNotIn("absent", specs)
        self.assertRegex(self.last.all, r"(?i)absent")

    def test_a_spec_that_is_not_one_is_a_usage_error(self):
        for spec in ("--index-url=http://evil.invalid", "three @ http://evil.invalid/x.whl",
                     "three<2; touch pwned", "-r/etc/hosts", "three<2 --pre", "", "three<<2",
                     "three==1.0\n--pre", "../three"):
            with self.subTest(spec=spec):
                out = self.tmp / "out.txt"
                res = self.migrate("--export", out, f"--spec={spec}")
                self.assertEqual(res.returncode, EXIT_FATAL, res.all)
                self.assertFalse(out.exists())


class TestVersionSpecsAreValid(PlmCase):
    """Whatever a source has installed, what reaches pip is a valid specifier
    that the installed version itself satisfies."""

    VERSIONS = ("1", "1.0", "1.2.3.4", "2024.10.5", "1!2.0", "1!2", "5a1", "5.dev1", "5rc2",
                "1.0a1", "1.0.dev3", "1.0.post1", "3.post2", "1.0rc1.post2.dev3", "0", "0.0.0",
                "v1.2", "1.0-beta", "1.0-1", "2.0+cu118", "7+local.1", "1.0.0.RC1", "00.01")

    def check(self, mode):
        for i, version in enumerate(self.VERSIONS):
            self.src.add_metadata(f"dist{i}-1.0",
                                  f"Metadata-Version: 2.1\nName: dist{i}\nVersion: {version}\n\n")
        specs = self.exported("--versions", mode, "--scope", "all")
        self.assertEqual(len(specs), len(self.VERSIONS))
        script = ("import json, sys; from pip._vendor.packaging.requirements import Requirement\n"
                  "for name, spec, version in json.loads(sys.argv[1]):\n"
                  "    req = Requirement(name + spec)\n"
                  "    if not req.specifier.contains(version.split('+')[0], prereleases=True):\n"
                  "        print(version, spec)\n")
        rows = [(f"dist{i}", specs[f"dist{i}"], v) for i, v in enumerate(self.VERSIONS)]
        res = subprocess.run([str(self.dst.python), "-I", "-c", script, json.dumps(rows)],
                             capture_output=True, text=True)
        self.assertEqual((res.stdout, res.stderr), ("", ""))
        self.assertFalse([s for s in specs.values() if "+" in s], "a local label was kept")

    def test_min(self):
        self.check("min")

    def test_compatible(self):
        self.check("compatible")

    def test_exact(self):
        self.check("exact")


class TestVersions(PlmCase):

    def test_a_prerelease_on_the_source_may_be_installed_again(self):
        self.src.add("solo", "2.0rc1")
        self.wheel("solo", "1.0")
        self.wheel("solo", "2.0rc1")
        self.expect(EXIT_OK, "-y", QUICK)
        self.assert_target(solo="2.0rc1")

    def test_min_never_installs_an_older_version(self):
        self.src.add("solo", "2.0").add("fine")
        self.wheel("solo", "1.0")
        self.wheel("fine")
        self.expect(EXIT_FAILURES, "-y", QUICK)
        self.assert_target(fine="1.0")
        failure, = self.record()["failures"]
        self.assertEqual(failure["name"], "solo")
        # Says what there is instead.
        self.assertRegex(failure["error"], r"2\.0")
        self.assertRegex(failure["error"], r"\b1\.0\b")

    def test_latest_may_arrive_older_and_the_plan_flags_it(self):
        self.src.add("solo", "2.0")
        self.wheel("solo", "1.0")
        res = self.expect(EXIT_FOUND, "--check-only", "--versions", "latest")
        self.assertRegex(res.stdout, r"(?i)older")
        self.expect(EXIT_OK, "-y", QUICK, "--versions", "latest")
        self.assert_target(solo="1.0")

    def test_exact(self):
        self.src.add("solo", "2.0")
        self.wheel("solo", "2.0")
        self.wheel("solo", "2.1")
        self.expect(EXIT_OK, "-y", QUICK, "--versions", "exact")
        self.assert_target(solo="2.0")

    def test_compatible_stays_within_the_series(self):
        self.src.add("solo", "2.0.1").add("one", "5")
        for version in ("2.0.1", "2.0.9", "2.1"):
            self.wheel("solo", version)
        for version in ("5", "5.4", "6"):
            self.wheel("one", version)
        self.expect(EXIT_OK, "-y", QUICK, "--versions", "compatible")
        self.assert_target(solo="2.0.9", one="5.4")

    def test_a_local_version_label_is_dropped_and_the_plan_says_so(self):
        self.src.add("torchy", "2.0+cu118")
        self.wheel("torchy", "2.0")
        res = self.expect(EXIT_OK, "-y", QUICK, "--versions", "exact")
        self.assert_target(torchy="2.0")
        self.assertIn("cu118", res.stdout)

    def test_spec_reaches_the_resolver(self):
        self.src.add("solo", "1.0")
        for version in ("1.0", "1.5", "2.0"):
            self.wheel("solo", version)
        self.expect(EXIT_OK, "-y", QUICK, "--spec", "solo<2")
        self.assert_target(solo="1.5")

    def test_constraint_file_bounds_dependencies_too(self):
        self.src.add("app", requires=["lib"]).add("lib", requested=False)
        self.wheel("app", requires=["lib"])
        self.wheel("lib", "1.0")
        self.wheel("lib", "3.0")
        (self.cwd / "limits.txt").write_text("lib<2\n")
        # Relative, although no child runs in this directory.
        self.expect(EXIT_OK, "-y", QUICK, "--constraint", "limits.txt")
        self.assert_target(app="1.0", lib="1.0")

    def test_a_constraint_file_is_constraints_and_nothing_else(self):
        # pip would take options, URLs and paths from it, and build what they name.
        self.src.add("solo")
        self.sdist("solo")
        away = self.tmp / "away"
        away.mkdir()
        url = make_sdist(away, "solo", "2.0", marker=self.marker).as_uri()
        (self.cwd / "other.txt").write_text("lib<2\n")
        for line in (f"solo @ {url}", url, f"-e {away}", str(away), "./away", "--no-binary solo",
                     "--no-binary=:all:", "--index-url https://127.0.0.1:9/simple", "-r other.txt",
                     "-c other.txt", "--pre", "lib<2 --hash=sha256:" + "0" * 64,
                     "lib<2 \\\n--no-binary solo", "${HOME}"):
            with self.subTest(line=line):
                self.marker.unlink(missing_ok=True)
                (self.cwd / "limits.txt").write_text(f"# fine\nlib<2\n{line}\n")
                res = self.expect(EXIT_FATAL, "--check-only", "--constraint", "limits.txt")
                self.assertIn(line.split()[0][:40], res.all)
                self.assertFalse(self.code_ran())
        self.assertEqual(self.pip_calls("install"), [])

    def test_constraints_may_have_comments_and_markers(self):
        self.src.add("app", requires=["lib"]).add("lib", requested=False)
        self.wheel("app", requires=["lib"])
        for version in ("1.0", "2.0", "3.0"):
            self.wheel("lib", version)
        (self.cwd / "limits.txt").write_text(
            '# why\n\nlib < 3, != 9  # not yet\nlib<2; python_version < "3"\nApp>=1.0\n')
        self.expect(EXIT_OK, "-y", QUICK, "--constraint", "limits.txt")
        self.assert_target(app="1.0", lib="2.0")

    def test_missing_constraint_file_is_fatal(self):
        self.src.add("solo")
        before = self.dst.snapshot()
        self.expect(EXIT_FATAL, "-y", QUICK, "--constraint", "nowhere.txt")
        self.assert_unchanged(before)

    def test_prereleases_only_when_asked_for(self):
        self.src.add("solo", "1.0")
        self.wheel("solo", "1.0")
        self.wheel("solo", "1.1rc1")
        self.expect(EXIT_OK, "-y", QUICK)
        self.assert_target(solo="1.0")
        shutil.rmtree(self.dst.path)
        self.dst = Venv(self.tmp / "dst", template_full())
        self.expect(EXIT_OK, "-y", QUICK, "--pre")
        self.assert_target(solo="1.1rc1")

    def test_requires_python_rules_a_version_out(self):
        self.src.add("solo", "1.0").add("fine")
        self.wheel("solo", "1.0", meta=["Requires-Python: <3"])
        self.wheel("fine")
        self.expect(EXIT_FAILURES, "-y", QUICK)
        self.assert_target(fine="1.0")
        self.assertEqual(self.names(self.record()["failures"]), ["solo"])


class TestAlreadyOnTheTarget(PlmCase):

    def test_satisfied_packages_are_left_alone(self):
        self.src.add("solo", "1.0").add("fresh", "1.0")
        self.dst.add("solo", "1.4")
        self.wheel("solo", "2.0")
        self.wheel("fresh", "1.0")
        res = self.expect(EXIT_OK, "-y", QUICK)
        self.assert_target(solo="1.4", fresh="1.0")
        record = self.record()
        self.assertEqual(self.names(record["already"]), ["solo"])
        self.assertEqual(self.names(record["migrated"]), ["fresh"])
        self.assertRegex(res.stdout, r"(?i)already")

    def test_a_dependency_the_target_already_has_is_not_replaced(self):
        self.src.add("app", requires=["lib>=1"])
        self.dst.add("lib", "1.5")
        self.wheel("app", requires=["lib>=1"])
        self.wheel("lib", "2.0")
        self.expect(EXIT_OK, "-y", QUICK)
        self.assert_target(app="1.0", lib="1.5")

    def test_never_downgraded_by_default(self):
        self.src.add("app", requires=["lib<2"]).add("fine")
        self.dst.add("lib", "2.0")
        self.wheel("app", requires=["lib<2"])
        self.wheel("lib", "1.0")
        self.wheel("fine")
        self.expect(EXIT_FAILURES, "-y", QUICK)
        self.assert_target(lib="2.0", fine="1.0")
        self.assertEqual(self.names(self.record()["failures"]), ["app"])

    def test_allow_downgrade(self):
        self.src.add("app", requires=["lib<2"])
        self.dst.add("lib", "2.0")
        self.wheel("app", requires=["lib<2"])
        self.wheel("lib", "1.0")
        self.expect(EXIT_OK, "-y", QUICK, "--allow-downgrade")
        self.assert_target(lib="1.0", app="1.0")

    def test_a_selected_package_older_than_the_spec_is_upgraded(self):
        self.src.add("solo", "2.0")
        self.dst.add("solo", "1.0")
        self.wheel("solo", "2.0")
        self.expect(EXIT_OK, "-y", QUICK)
        self.assert_target(solo="2.0")


# --------------------------------------------------------------------------
# Modes that change nothing
# --------------------------------------------------------------------------

class TestReadOnlyModes(PlmCase):

    def setUp(self):
        super().setUp()
        # Importing it, or building it, would leave a mark.
        self.mark = f"open({str(self.marker)!r}, 'a').close()\n"
        self.src.add("solo", modules={"solo.py": self.mark}).add("builds", modules={"builds.py": self.mark})
        self.wheel("solo", modules={"solo.py": self.mark})
        self.sdist("builds", modules={"builds.py": self.mark})
        self.before = self.dst.snapshot()

    def finish(self):
        super().finish()
        self.assertFalse(self.code_ran(), "package code was run")
        self.assert_unchanged(self.before)
        self.assertEqual(self.rollbacks(), [])
        self.assertEqual(self.target_installs(), [])

    def test_check_only_exits_3(self):
        res = self.expect(EXIT_FOUND, "--check-only")
        self.assertIn("solo", res.stdout)
        self.assertIn("builds", res.stdout)

    def test_check_only_exits_0_when_there_is_nothing_to_do(self):
        self.expect(EXIT_OK, "--check-only", "--only", "nothing")
        self.assertEqual(json.loads(self.expect(EXIT_OK, "--json", "--only", "nothing").stdout) is None,
                         False)

    def test_json_is_the_plan_and_nothing_else_on_stdout(self):
        plan = self.plan()
        text = json.dumps(plan)
        self.assertIn("solo", text)
        self.assertIn("builds", text)

    def test_json_stays_pure_when_verbose_or_warned(self):
        rc = self.home / ".paklibmigraterc.json"
        rc.write_text(json.dumps({"nonsense": 1}))
        res = self.expect(EXIT_FOUND, "--json", "-v")
        json.loads(res.stdout)
        self.assertIn("nonsense", res.stderr)

    def test_dry_run_shows_the_commands(self):
        res = self.expect(EXIT_OK, "--dry-run")
        self.assertIn("solo", res.stdout)
        self.assertRegex(res.stdout, r"pip\b.*\binstall\b")
        self.assertEqual(self.history(), [], "a dry run was recorded")

    def test_dry_run_with_builds_allowed_still_builds_nothing(self):
        self.expect(EXIT_OK, "--dry-run", "--builds", "allow", "-y")

    def test_check_only_with_builds_allowed_still_builds_nothing(self):
        self.expect(EXIT_FOUND, "--check-only", "--builds", "allow")
        self.expect(EXIT_FOUND, "--json", "--allow-build", "builds")

    def test_export_works_offline_and_records_nothing(self):
        out = self.cwd / "reqs.txt"
        res = self.migrate("--export", "reqs.txt", cwd=self.cwd,
                           env=self.env(PIP_FIND_LINKS=None, PIP_NO_INDEX=None,
                                        PIP_INDEX_URL="http://127.0.0.1:9/simple"))
        self.assertEqual(res.returncode, 0, res.all)
        self.assertRegex(out.read_text(), r"(?m)^solo *>= *1\.0")
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        self.assertEqual(self.pip_calls("install"), [])
        self.assertEqual(self.history(), [])

    def test_export_needs_no_target(self):
        out = self.cwd / "reqs.txt"
        self.dst.patch_pip("raise SystemExit('the target was asked')")
        self.before = self.dst.snapshot()
        res = self.run_tool("--from", self.src.path, "--export", out)
        self.assertEqual(res.returncode, 0, res.all)
        self.assertIn("solo", out.read_text())

    def test_export_to_an_impossible_place_is_fatal(self):
        self.expect(EXIT_FATAL, "--export", self.tmp / "no" / "such" / "dir" / "x.txt")

    def test_an_exported_file_is_private_even_if_it_already_existed(self):
        out = self.cwd / "reqs.txt"
        out.write_text("was-here-before\n")
        out.chmod(0o644)
        self.expect(EXIT_OK, "--export", out)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        self.assertNotIn("was-here-before", out.read_text())

    def test_reading_needs_no_lock(self):
        with open(self.home / ".paklibmigrate.lock", "w") as held:
            os.chmod(held.fileno(), 0o600)
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            self.expect(EXIT_FOUND, "--check-only")
            self.expect(EXIT_OK, "--dry-run")
            self.expect(EXIT_OK, "--export", self.cwd / "x.txt")

    def test_listing_modes_are_not_runs(self):
        for args in (["--history"], ["--rollbacks"], ["--pythons"], ["--version"], ["--help"]):
            with self.subTest(args=args):
                res = self.run_tool(*args)
                self.assertEqual(res.returncode, 0, res.all)
        self.assertEqual(self.history(), [])
        self.assertEqual(self.pip_calls("install"), [])


# --------------------------------------------------------------------------
# Builds
# --------------------------------------------------------------------------

class TestBuilds(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("needs_build").add("solo")
        self.wheel("solo")

    def test_yes_does_not_mean_yes_to_builds(self):
        self.sdist("needs_build")
        res = self.expect(EXIT_FAILURES, "-y")
        self.assertFalse(self.code_ran())
        self.assert_target(solo="1.0")
        self.assertEqual(self.names(self.record()["failures"]), ["needs-build"])
        self.assertRegex(res.all, r"(?i)build")

    def test_allow_builds_from_source(self):
        self.sdist("needs_build")
        self.expect(EXIT_OK, "-y", "--builds", "allow")
        self.assertTrue(self.code_ran())
        self.assert_target(solo="1.0", needs_build="1.0")
        wheel, = self.pip_calls("wheel")
        self.assertIn("--no-deps", wheel)

    def test_never(self):
        self.sdist("needs_build")
        self.expect(EXIT_FAILURES, "-y", "--builds", "never")
        self.assertFalse(self.code_ran())
        self.assert_target(solo="1.0")

    def test_allow_build_allows_only_what_it_names(self):
        self.src.add("other_build")
        self.sdist("needs_build")
        unwanted = self.tmp / "unwanted"
        self.sdist("other_build", marker=unwanted)
        self.expect(EXIT_FAILURES, "-y", "--builds", "never", "--allow-build", "Needs-Build")
        self.assert_target(solo="1.0", needs_build="1.0")
        self.assertFalse(unwanted.exists())

    def test_a_wheel_is_preferred_over_a_newer_sdist_only_when_it_satisfies(self):
        self.src.add("mixed", "1.0")
        self.sdist("needs_build")
        self.wheel("mixed", "1.0")
        self.sdist("mixed", "1.5")
        self.expect(EXIT_FAILURES, "-y", "--builds", "never")
        self.assert_target(solo="1.0", mixed="1.0")
        self.assertFalse(self.code_ran())

    def test_a_failed_build_is_dropped_and_the_rest_continue(self):
        self.sdist("needs_build", fail="error: the widget did not compile")
        self.src.add("good_build")
        self.sdist("good_build")
        self.expect(EXIT_FAILURES, "-y", "--builds", "allow")
        self.assert_target(solo="1.0", good_build="1.0")
        failure, = self.record()["failures"]
        self.assertEqual(norm(failure["name"]), "needs-build")
        self.assertIn("the widget did not compile", failure["error"])

    def test_strict_changes_nothing_when_a_build_fails(self):
        self.sdist("needs_build", fail="error: no")
        before = self.dst.snapshot()
        self.expect(EXIT_FAILURES, "-y", "--builds", "allow", "--strict")
        self.assert_unchanged(before)
        self.assertEqual(self.rollbacks(), [])

    def test_a_build_that_hangs_is_stopped(self):
        self.sdist("needs_build", sleep=120)
        started = time.monotonic()
        self.expect(EXIT_FAILURES, "-y", "--builds", "allow", "--timeout", "8")
        self.assertLess(time.monotonic() - started, 90)
        self.assert_target(solo="1.0")
        self.assertRegex(self.record()["failures"][0]["error"], r"(?i)timed out|timeout")
        self.assertRegex(self.log_text(), r"AUDIT: .* wheel .*timed out")

    def test_a_dependency_is_built_when_builds_are_allowed(self):
        self.src.add("app", requires=["clib"]).add("clib", requested=False)
        self.wheel("app", requires=["clib"])
        self.sdist("clib")
        self.sdist("needs_build")
        self.expect(EXIT_OK, "-y", "--builds", "allow")
        self.assert_target(solo="1.0", needs_build="1.0", app="1.0", clib="1.0")

    def test_build_dependencies_come_as_wheels_only(self):
        self.sdist("needs_build", build_requires=["helper"], marker="")
        self.sdist("helper")
        self.expect(EXIT_FAILURES, "-y", "--allow-build", "needs-build")
        self.assertFalse(self.code_ran(), "ran the code of a package nobody allowed")
        self.assert_target(solo="1.0")
        self.wheel("helper")
        self.expect(EXIT_OK, "-y", "--allow-build", "needs-build")
        self.assert_target(solo="1.0", needs_build="1.0")

    def test_a_wheel_for_another_python_is_no_wheel(self):
        self.wheel("needs_build", tag="cp399-cp399-any")
        self.sdist("needs_build")
        self.expect(EXIT_FAILURES, "-y")
        self.assert_target(solo="1.0")
        self.assertFalse(self.code_ran())
        self.expect(EXIT_OK, "-y", "--builds", "allow")
        self.assertIn("needs-build", self.dst.installed())

    def test_ask_on_a_terminal_builds_only_after_a_yes(self):
        self.sdist("needs_build")
        rc, out = self.migrate_tty(answers=[(r"(?i)build[^\n]*\(y/N\)", "n\n"), (r"\(y/N\)", "y\n")])
        self.assertEqual(rc, EXIT_FAILURES, out)
        self.assertFalse(self.code_ran())
        self.assert_target(solo="1.0")
        rc, out = self.migrate_tty(answers=[(r"\(y/N\)", "y\n")])
        self.assertEqual(rc, EXIT_OK, out)
        self.assert_target(solo="1.0", needs_build="1.0")


# --------------------------------------------------------------------------
# What cannot be migrated
# --------------------------------------------------------------------------

class TestProblems(PlmCase):

    def test_a_package_no_index_knows_is_dropped(self):
        self.src.add("vanished").add("solo")
        self.wheel("solo")
        self.expect(EXIT_FAILURES, "-y")
        self.assert_target(solo="1.0")
        self.assertEqual(self.names(self.record()["failures"]), ["vanished"])

    def test_no_compatible_version_says_which_versions_exist(self):
        self.src.add("stuck", "3.0").add("solo")
        self.wheel("solo")
        self.wheel("stuck", "1.7")
        res = self.expect(EXIT_FOUND, "--check-only")
        self.assertRegex(res.stdout, r"\b1\.7\b(?!s)")
        self.assertRegex(res.stdout, r"(?<![.\d])3\.0\b(?!s)")

    def test_strict_changes_nothing(self):
        self.src.add("vanished").add("solo")
        self.wheel("solo")
        before = self.dst.snapshot()
        self.expect(EXIT_FAILURES, "-y", "--strict")
        self.assert_unchanged(before)
        self.assertEqual(self.rollbacks(), [])
        self.assertEqual(self.record()["migrated"], [])

    def test_strict_says_so_while_checking(self):
        self.src.add("solo").add("unknown-here")
        self.wheel("solo")
        said = r"(?im)^(?=.*strict\b)(?=.*\bwould\b).*\b(?:nothing|not change|no change)"
        before = self.dst.snapshot()
        for mode in ("--check-only", "--dry-run"):
            with self.subTest(mode=mode):
                self.assertNotRegex(self.migrate(mode).all, said)
                res = self.migrate(mode, "--strict")
                self.assertNotEqual(res.returncode, EXIT_FATAL, res.all)
                self.assertRegex(res.all, said)
        self.assert_unchanged(before)

    def test_a_dependency_without_a_wheel_takes_its_dependents_with_it(self):
        self.src.add("app", requires=["middle"]).add("middle", requires=["clib"], requested=False)
        self.src.add("clib", requested=False).add("solo")
        self.wheel("app", requires=["middle"])
        self.wheel("middle", requires=["clib"])
        self.wheel("clib", tag="cp399-cp399-any")
        self.wheel("solo")
        self.expect(EXIT_FAILURES, "-y")
        self.assert_target(solo="1.0")
        failures = {norm(f["name"]): f["error"] for f in self.record()["failures"]}
        self.assertEqual(list(failures), ["app"])
        self.assertIn("clib", failures["app"])

    def test_a_conflict_between_two_packages_does_not_stop_the_others(self):
        self.src.add("aaa", requires=["lib<2"]).add("bbb", requires=["lib>=2"])
        self.src.add("lib", "2.0", requested=False).add("solo").add("another")
        self.wheel("aaa", requires=["lib<2"])
        self.wheel("bbb", requires=["lib>=2"])
        for name, version in (("lib", "1.0"), ("lib", "2.0"), ("solo", "1.0"), ("another", "1.0")):
            self.wheel(name, version)
        self.expect(EXIT_FAILURES, "-y")
        installed = self.dst.installed()
        self.assertIn("solo", installed)
        self.assertIn("another", installed)
        self.assertEqual(len({"aaa", "bbb"} & set(installed)), 1, installed)
        self.assertEqual(installed["lib"], "1.0" if "aaa" in installed else "2.0")
        self.assertEqual(len(self.record()["failures"]), 1)

    def test_several_problems_at_once_still_come_to_an_end(self):
        for name in ("gone1", "gone2", "gone3"):
            self.src.add(name)
        self.src.add("needs", requires=["missing-dep"]).add("solo")
        self.wheel("needs", requires=["missing-dep"])
        self.wheel("solo")
        self.expect(EXIT_FAILURES, "-y")
        self.assert_target(solo="1.0")
        self.assertEqual(self.names(self.record()["failures"]), ["gone1", "gone2", "gone3", "needs"])

    def test_nothing_migratable_is_not_a_success(self):
        self.src.add("vanished")
        before = self.dst.snapshot()
        self.expect(EXIT_FAILURES, "-y")
        self.assert_unchanged(before)
        self.assertEqual(self.rollbacks(), [])

    def test_a_selected_dependency_with_a_problem_is_named(self):
        # --scope all selects the dependency itself as well.
        self.src.add("app", requires=["clib"]).add("clib", requested=False).add("solo")
        self.wheel("app", requires=["clib"])
        self.wheel("clib", tag="cp399-cp399-any")
        self.wheel("solo")
        self.expect(EXIT_FAILURES, "-y", "--scope", "all")
        self.assert_target(solo="1.0")
        self.assertEqual(self.names(self.record()["failures"]), ["app", "clib"])

    def test_one_job_gives_the_same_answer(self):
        self.src.add("vanished").add("solo").add("more")
        self.wheel("solo")
        self.wheel("more")
        self.expect(EXIT_FAILURES, "-y", "--jobs", "1")
        self.assert_target(solo="1.0", more="1.0")
        self.assertEqual(self.names(self.record()["failures"]), ["vanished"])


class TestIndexTrouble(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("solo")

    def serve(self, handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def index_env(self, url, retries="1"):
        return self.env(PIP_NO_INDEX=None, PIP_FIND_LINKS=None, PIP_INDEX_URL=f"{url}/simple",
                        PIP_RETRIES=retries, PIP_TIMEOUT="5", NO_PROXY="*")

    def closed_port(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return f"http://127.0.0.1:{probe.getsockname()[1]}"

    def test_an_unreachable_index_is_fatal_not_a_missing_version(self):
        url = self.closed_port()
        for mode in (["-y"], ["--check-only"], ["--json"]):
            with self.subTest(mode=mode):
                res = self.migrate(*mode, env=self.index_env(url))
                self.assertEqual(res.returncode, EXIT_FATAL, res.all)
                self.assertNotRegex(res.all, r"(?i)no (compatible )?version")
        self.assert_target()

    def test_also_when_pip_is_told_not_to_retry(self):
        # pip then says nothing at all about the connection.
        res = self.migrate("-y", env=self.index_env(self.closed_port(), retries="0"))
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        self.assert_target()

    def test_an_index_that_only_answers_errors_is_fatal(self):
        class Broken(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_error(503)

            def log_message(self, *args):
                pass
        res = self.migrate("-y", env=self.index_env(self.serve(Broken)))
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        self.assert_target()

    def simple_index(self, broken_requests=0):
        """The index directory over HTTP, hanging up on the first few callers."""
        index, left, lock = self.index, [broken_requests], threading.Lock()

        class Simple(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                with lock:
                    left[0] -= 1
                    if left[0] >= 0:
                        self.close_connection = True
                        self.connection.close()
                        return
                name = self.path.strip("/").split("/")[-1]
                files = [f for f in index.iterdir() if norm(f.name.split("-")[0]) == norm(name)]
                if self.path.startswith("/simple/") and files:
                    body = "".join(f'<a href="/files/{f.name}">{f.name}</a>\n' for f in files).encode()
                    kind = "text/html"
                elif self.path.startswith("/files/") and (index / name).exists():
                    body, kind = (index / name).read_bytes(), "application/octet-stream"
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

            def handle(self):
                with contextlib.suppress(OSError, ValueError):
                    super().handle()

            def finish(self):
                with contextlib.suppress(OSError, ValueError):
                    super().finish()
        return self.serve(Simple)

    def test_a_password_in_the_index_url_is_not_shown_when_it_fails(self):
        url = self.closed_port().replace("http://", "http://me:hunter2@")
        res = self.migrate("-y", "-v", env=self.index_env(url))
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        self.assertNotIn("hunter2", self.everything_written(res))

    def test_a_dropped_connection_is_tried_again(self):
        self.wheel("solo")
        res = self.migrate("-y", env=self.index_env(self.simple_index(broken_requests=2)))
        self.assertEqual(res.returncode, EXIT_OK, res.all)
        self.assert_target(solo="1.0")

    def test_a_package_missing_from_a_working_index_is_only_its_own_problem(self):
        self.wheel("solo")
        self.src.add("vanished")
        # A private index works through the environment, password and all.
        url = self.simple_index().replace("http://", "http://me:hunter2@")
        res = self.migrate("-y", env=self.index_env(url))
        self.assertEqual(res.returncode, EXIT_FAILURES, res.all)
        self.assert_target(solo="1.0")
        self.assertEqual(self.names(self.record()["failures"]), ["vanished"])
        self.assertNotIn("hunter2", self.everything_written(res))
        self.assertFalse([l for l in self.spawn_lines() if "hunter2" in l])


# --------------------------------------------------------------------------
# Rehearsal and import check
# --------------------------------------------------------------------------

class TestRehearsal(PlmCase):

    def test_an_import_regression_is_dropped_before_the_target_is_touched(self):
        self.src.add("fragile", "1.0").add("solo")
        self.wheel("fragile", "1.1", modules={"fragile.py": "raise RuntimeError('not on this Python')\n"})
        self.wheel("solo")
        res = self.expect(EXIT_FAILURES, "-y")
        self.assert_target(solo="1.0")
        record = self.record()
        self.assertEqual(self.names(record["import_failures"]), ["fragile"])
        self.assertIn("not on this Python", json.dumps(record) + res.all)
        self.assertEqual(self.names(record["migrated"]), ["solo"])

    def test_strict_stops_at_a_regression(self):
        self.src.add("fragile").add("solo")
        self.wheel("fragile", modules={"fragile.py": "raise RuntimeError('no')\n"})
        self.wheel("solo")
        before = self.dst.snapshot()
        self.expect(EXIT_FAILURES, "-y", "--strict")
        self.assert_unchanged(before)
        self.assertEqual(self.rollbacks(), [])

    def test_failing_on_the_source_too_is_not_a_regression(self):
        broken = {"fragile.py": "raise RuntimeError('needs a display')\n"}
        self.src.add("fragile", modules=broken)
        self.wheel("fragile", modules=broken)
        self.expect(EXIT_OK, "-y")
        self.assert_target(fragile="1.0")
        self.assertEqual(self.record()["import_failures"], [])

    def test_failing_on_the_source_for_a_missing_dependency_is_not_a_regression(self):
        broken = {"fragile.py": "import no_such_module_anywhere\n"}
        self.src.add("fragile", modules=broken)
        self.wheel("fragile", modules=broken)
        self.expect(EXIT_OK, "-y")
        self.assert_target(fragile="1.0")

    def test_a_module_that_is_not_on_the_source_is_held_to_the_same_standard(self):
        self.src.add("renamed", "1.0", modules={"oldname.py": ""}).add("solo")
        self.wheel("renamed", "2.0", modules={"newname.py": "1/0\n"})
        self.wheel("solo")
        self.expect(EXIT_FAILURES, "-y")
        self.assert_target(solo="1.0")
        self.assertIn("newname", json.dumps(self.record()["import_failures"]))

    def test_a_dropped_package_does_not_change_the_other_versions(self):
        self.src.add("fragile", requires=["lib"]).add("solo", requires=["lib"])
        self.src.add("lib", requested=False)
        self.wheel("fragile", requires=["lib<2"], modules={"fragile.py": "1/0\n"})
        self.wheel("solo", requires=["lib"])
        self.wheel("lib", "1.0")
        self.wheel("lib", "2.0")
        self.expect(EXIT_FAILURES, "-y")
        # What was rehearsed is what is installed, not a fresh resolution.
        self.assert_target(solo="1.0", lib="1.0")

    def test_no_import_check(self):
        self.src.add("fragile")
        self.wheel("fragile", modules={"fragile.py": f"open({str(self.marker)!r}, 'w').close()\n1/0\n"})
        self.expect(EXIT_OK, "-y", "--no-import-check")
        self.assert_target(fragile="1.0")
        self.assertFalse(self.code_ran())
        self.assertIs(self.record()["rehearsed"], True)

    def test_no_rehearsal(self):
        self.src.add("solo")
        self.wheel("solo")
        self.expect(EXIT_OK, "-y", "--no-rehearsal")
        self.assert_target(solo="1.0")
        self.assertIs(self.record()["rehearsed"], False)
        self.assertEqual(len(self.target_installs()), 1)
        self.assertFalse([l for l in self.spawn_lines() if " -m venv " in l])

    def test_the_module_name_need_not_be_the_package_name(self):
        self.src.add("dist-name", modules={"othername/__init__.py": ""})
        self.wheel("dist-name", modules={"othername/__init__.py": "1/0\n"})
        self.expect(EXIT_FAILURES, "-y")
        self.assert_target()

    def test_module_names_are_found_without_top_level_txt(self):
        self.src.add("dist-name", modules={"othername/__init__.py": ""}, top_level=False)
        self.wheel("dist-name", modules={"othername/__init__.py": "1/0\n"}, top_level=False)
        self.expect(EXIT_FAILURES, "-y")
        self.assert_target()

    def test_private_test_and_stub_modules_are_not_imported(self):
        modules = {"good.py": "", "_native.py": "1/0\n", "tests/__init__.py": "1/0\n",
                   "docs/__init__.py": "1/0\n"}
        self.src.add("good", modules={"good.py": ""}).add("types-x", modules={"x-stubs/__init__.pyi": ""})
        self.wheel("good", modules=modules)
        self.wheel("types-x", modules={"x-stubs/__init__.pyi": ""})
        self.expect(EXIT_OK, "-y")
        self.assert_target(good="1.0", types_x="1.0")

    def test_hostile_top_level_txt_is_not_code(self):
        self.src.add("sneaky", modules={"sneaky.py": ""})
        self.wheel("sneaky", modules={"sneaky.py": ""},
                   top_level=f"sneaky\nos; open({str(self.marker)!r}, 'w')\n--help\n-c")
        self.migrate("-y")
        self.assertFalse(self.code_ran())
        self.assertFalse([l for l in self.spawn_lines() if str(self.marker) in l])

    def test_an_import_that_ends_the_process_is_a_failure_of_that_package_only(self):
        self.src.add("quitter").add("solo")
        self.wheel("quitter", modules={"quitter.py": "import os\nos._exit(0)\n"})
        self.wheel("solo")
        self.migrate("-y")
        self.assertEqual(self.dst.installed().get("solo"), "1.0")

    def test_import_output_does_not_reach_stdout(self):
        noisy = {"noisy.py": "print('NOISE FROM A PACKAGE')\n"}
        self.src.add("noisy", modules=noisy)
        self.wheel("noisy", modules=noisy)
        res = self.expect(EXIT_OK, "-y", "--summary-json")
        json.loads(res.stdout)
        self.assertNotIn("NOISE", res.stdout)

    def test_an_import_sees_what_the_target_already_has(self):
        self.src.add("app")
        self.dst.add("helper", modules={"helper.py": "VALUE = 1\n"})
        # Not declared: only there because the target has it.
        self.wheel("app", modules={"app.py": "import helper\n"})
        self.expect(EXIT_OK, "-y")
        self.assertIn("app", self.dst.installed())

    def test_conflicts_the_target_already_had_are_not_blamed_on_the_run(self):
        self.dst.add("lame", requires=["leg"])
        self.src.add("solo")
        self.wheel("solo")
        self.expect(EXIT_OK, "-y")
        record = self.record()
        self.assertEqual(record["new_conflicts"], [])
        self.assertIn("lame", json.dumps(record["conflicts"]))

    def test_a_conflict_the_run_would_add_is_not_silent(self):
        # pip's resolver does not protect what is already installed.
        self.dst.add("keeper", requires=["lib<2"]).add("lib", "1.0")
        self.src.add("app", requires=["lib>=2"])
        self.wheel("app", requires=["lib>=2"])
        self.wheel("lib", "2.0")
        self.expect(EXIT_FAILURES, "-y")
        installed = self.dst.installed()
        if installed["lib"] != "1.0":
            self.assertIn("keeper", json.dumps(self.record()["new_conflicts"]))
        else:
            self.assertNotIn("app", installed)
            self.assertEqual(self.names(self.record()["failures"]), ["app"])

    def test_a_conflict_that_is_there_afterwards_is_reported(self):
        self.dst.add("keeper")
        # Only there once something was installed.
        self.dst.patch_pip("""
            import pathlib
            site = pathlib.Path(__file__).parent.parent
            if "check" in argv and (site / "solo.py").exists():
                print("keeper 1.0 requires solo, which is not really installed.")
                raise SystemExit(1)
            """)
        self.src.add("solo")
        self.wheel("solo")
        self.expect(EXIT_FAILURES, "-y", QUICK)
        self.assert_target(keeper="1.0", solo="1.0")
        self.assertIn("keeper", json.dumps(self.record()["new_conflicts"]))

    def test_a_wheel_that_cannot_be_installed_never_reaches_the_target(self):
        self.src.add("escape")
        path = self.wheel("escape")
        info, files = dist_files("escape")
        files["../../../../escaped.py"] = "x = 1\n"
        with zipfile.ZipFile(path, "w") as zf:
            for name, text in with_record(info, files).items():
                zf.writestr(name, text)
        before = self.dst.snapshot()
        res = self.migrate("-y")
        self.assertIn(res.returncode, (EXIT_FATAL, EXIT_FAILURES), res.all)
        self.assert_unchanged(before)
        self.assertEqual(self.rollbacks(), [])

    def test_the_target_has_no_room(self):
        self.src.add("solo")
        self.wheel("solo")
        self.hook["disk_full"] = True
        before = self.dst.snapshot()
        res = self.expect(EXIT_FATAL, "-y")
        self.assertRegex(res.all, r"(?i)space|disk")
        self.assert_unchanged(before)


# --------------------------------------------------------------------------
# Editable and direct-URL installs
# --------------------------------------------------------------------------

class TestEditables(PlmCase):

    def setUp(self):
        super().setUp()
        self.project = make_project(self.tmp / "project", "mine", marker=self.marker,
                                    modules={"mine.py": "WHERE = __file__\n"})
        self.src.add_editable("mine", "1.0", self.project)
        self.src.add("solo")
        self.wheel("solo")

    def test_left_out_by_default_with_the_command_to_do_it(self):
        res = self.expect(EXIT_OK, "-y")
        self.assert_target(solo="1.0")
        self.assertFalse(self.code_ran())
        self.assertIn("mine", self.names(self.record()["skipped"]))
        self.assertRegex(res.stdout, rf"install -e .*{re.escape(str(self.project))}")

    def test_editables_option_installs_the_same_project(self):
        self.expect(EXIT_OK, "-y", "--editables")
        self.assertIn("mine", self.dst.installed())
        out = subprocess.run([str(self.dst.python), "-I", "-c", "import mine; print(mine.WHERE)"],
                             capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), str(self.project / "mine.py"), out.stderr)

    def test_editables_come_after_everything_else(self):
        self.expect(EXIT_OK, "-y", "--editables")
        calls = self.target_installs()
        self.assertIn("-e", [a for a in calls[-1]] + ["-e" for a in calls[-1] if a == "--editable"])

    def test_undo_takes_the_editable_out_again(self):
        self.expect(EXIT_OK, "-y", "--editables")
        res = self.run_tool("--undo", "-y")
        self.assertEqual(res.returncode, EXIT_OK, res.all)
        self.assert_target()
        self.assertTrue((self.project / "mine.py").exists())

    def test_undo_removes_only_what_the_run_installed(self):
        userpkg = self.wheel("userpkg")
        self.dst.add("solo")

        def meanwhile():
            subprocess.run([str(self.dst.python), "-m", "pip", "install", "-q", "--no-index",
                            str(userpkg)], env=self.env(), check=True, capture_output=True)
            return "y\n"
        self.migrate_tty("--editables", QUICK, answers=[(r"(?i)install .*\(y/N\)", meanwhile)])
        if self.rollbacks():
            self.assertNotIn("userpkg", self.rollbacks()[-1].read_text())
            self.run_tool("--undo", "-y")
        self.assert_target(userpkg="1.0", solo="1.0")

    def test_an_editable_brings_nothing_along_and_breaks_nothing_silently(self):
        shutil.rmtree(self.project)
        make_project(self.project, "mine", requires=["lib>=2", "absent-lib"])
        self.dst.add("keeper", requires=["lib<2"]).add("lib", "1.0")
        for version in ("1.0", "2.0"):
            self.wheel("lib", version)
        self.wheel("absent-lib")
        res = self.expect(EXIT_FAILURES, "-y", QUICK, "--editables")
        self.assert_target(mine="1.0", solo="1.0", keeper="1.0", lib="1.0")
        conflicts = json.dumps(self.record()["new_conflicts"])
        self.assertIn("lib>=2", conflicts)
        self.assertIn("absent-lib", conflicts)
        self.assertIn("absent-lib", res.all)

    def test_undo_of_an_editable_that_replaced_a_release_of_the_same_version(self):
        self.dst.add("mine", "1.0").add("solo")
        self.wheel("mine", "1.0")
        self.expect(EXIT_OK, "-y", "--editables")
        self.assertTrue((self.dst.site / "mine-1.0.dist-info" / "direct_url.json").exists())
        res = self.run_tool("--undo", "-y")
        self.assertEqual(res.returncode, EXIT_OK, res.all)
        self.assert_target(mine="1.0", solo="1.0")
        self.assertTrue((self.dst.site / "mine.py").exists(), "the release was not put back")
        self.assertFalse((self.dst.site / "mine-1.0.dist-info" / "direct_url.json").exists())

    def test_an_editable_that_is_already_one_is_not_pending(self):
        self.dst.add("solo").add_editable("mine", "1.0", self.project)
        self.expect(EXIT_OK, "--check-only", "--editables")
        self.expect(EXIT_OK, "--json", "--editables")

    def test_a_project_directory_that_is_gone(self):
        shutil.rmtree(self.project)
        res = self.expect(EXIT_FAILURES, "-y", "--editables")
        self.assert_target(solo="1.0")
        self.assertIn("mine", res.all)

    def test_a_project_whose_backend_fails(self):
        shutil.rmtree(self.project)
        make_project(self.project, "mine", fail="error: boom")
        self.expect(EXIT_FAILURES, "-y", "--editables")
        self.assert_target(solo="1.0")

    def test_check_only_does_not_build_it(self):
        self.expect(EXIT_FOUND, "--check-only", "--editables", "--builds", "allow")
        self.expect(EXIT_OK, "--dry-run", "--editables", "--builds", "allow")
        self.assertFalse(self.code_ran())

    def test_a_pending_editable_is_part_of_the_plan(self):
        # With nothing else to do, so that it alone makes the difference.
        self.dst.add("solo")
        self.expect(EXIT_OK, "--check-only")
        res = self.expect(EXIT_FOUND, "--check-only", "--editables")
        self.assertRegex(res.stdout, r"\bmine\b")
        entry, = [e for e in self.plan("--editables")["plan"] if norm(e["name"]) == "mine"]
        self.assertNotIn(entry["how"], ("skipped", "problem"))
        self.assertFalse(self.code_ran())
        self.dst.add_editable("mine", "1.0", self.project)
        self.expect(EXIT_OK, "--check-only", "--editables")

    def target_editable(self):
        self.dst.add_editable("ours", "1.0", make_project(self.tmp / "ours", "ours"))
        self.wheel("ours", "2.0")

    def assert_target_editable_kept(self):
        self.assertEqual(self.dst.installed(), {"ours": "1.0", "solo": "1.0"})
        info = self.dst.site / "ours-1.0.dist-info" / "direct_url.json"
        self.assertTrue(json.loads(info.read_text())["dir_info"]["editable"])
        self.assertTrue((self.dst.site / "_editable_ours.pth").exists())

    def test_an_editable_on_the_target_is_not_replaced(self):
        self.target_editable()
        self.src.add("ours", "2.0")
        for args in ([], ["--allow-downgrade"], ["--versions", "latest"]):
            with self.subTest(args=args):
                res = self.migrate("-y", QUICK, *args)
                self.assertIn(res.returncode, (EXIT_OK, EXIT_FAILURES), res.all)
                self.assertRegex(res.stdout, r"\bours\b")
                self.assert_target_editable_kept()

    def test_an_editable_on_the_target_is_not_replaced_for_a_dependent(self):
        self.target_editable()
        self.src.add("app", requires=["ours>=2"])
        self.wheel("app", requires=["ours>=2"])
        for args in ([], ["--allow-downgrade"]):
            with self.subTest(args=args):
                self.expect(EXIT_FAILURES, "-y", QUICK, *args)
                self.assert_target_editable_kept()


class TestDirectUrls(PlmCase):

    def setUp(self):
        super().setUp()
        self.sdist_dir = self.tmp / "elsewhere"
        self.sdist_dir.mkdir()
        self.archive = make_sdist(self.sdist_dir, "fromurl", marker=self.marker)
        self.src.add("solo")
        self.wheel("solo")

    def add_url(self, url, name="fromurl", **info):
        self.src.add(name, direct_url={"url": url, **(info or {"archive_info": {}})})

    def test_left_out_by_default(self):
        self.add_url(self.archive.as_uri())
        res = self.expect(EXIT_OK, "-y", "--builds", "allow")
        self.assert_target(solo="1.0")
        self.assertIn("fromurl", self.names(self.record()["skipped"]))
        self.assertIn("fromurl", res.stdout)
        self.assertFalse(self.code_ran())

    def test_built_when_both_are_allowed(self):
        self.add_url(self.archive.as_uri())
        self.expect(EXIT_OK, "-y", "--direct-urls", "--builds", "allow")
        self.assert_target(solo="1.0", fromurl="1.0")
        self.assertTrue(self.code_ran())

    def test_not_built_when_builds_are_not_allowed(self):
        self.add_url(self.archive.as_uri())
        self.expect(EXIT_FAILURES, "-y", "--direct-urls")
        self.assert_target(solo="1.0")
        self.assertFalse(self.code_ran())

    def test_check_only_does_not_build_it(self):
        self.add_url(self.archive.as_uri())
        self.expect(EXIT_FOUND, "--check-only", "--direct-urls", "--builds", "allow")
        self.assertFalse(self.code_ran())

    def test_credentials_are_neither_used_nor_shown(self):
        urls = {
            "withpassword": "https://someone:hunter2@127.0.0.1:9/x.tar.gz",
            "withtoken": "https://ghp_hunter2secret@127.0.0.1:9/y.tar.gz",
            "inquery": "https://127.0.0.1:9/z.tar.gz?token=hunter2query",
        }
        for name, url in urls.items():
            self.add_url(url, name)
        self.add_url("https://hunter2vcs:x-oauth@127.0.0.1:9/repo.git", "fromvcs",
                     vcs_info={"vcs": "git", "commit_id": "0" * 40, "requested_revision": "main"})
        for args in (["-y"], ["--check-only"], ["--json"], ["--dry-run", "--direct-urls"],
                     ["--export", self.cwd / "out.txt"],
                     ["-y", "--direct-urls", "--builds", "allow", "--exclude", "inquery"]):
            with self.subTest(args=args):
                res = self.migrate(*args)
                self.assertNotIn("hunter2", self.everything_written(res))
        self.assertNotIn("hunter2", (self.cwd / "out.txt").read_text())
        self.assertFalse([l for l in self.spawn_lines() if "hunter2" in l])
        self.assertEqual(self.dst.installed(), {"solo": "1.0"})

    def test_a_password_with_an_at_sign_in_it(self):
        self.add_url("https://me:first@hunter2second@127.0.0.1:9/x.tar.gz")
        for args in (["-y", "--no-rehearsal"], ["-y", "--direct-urls", "--builds", "allow"]):
            res = self.migrate(*args)
            self.assertNotIn("hunter2", self.everything_written(res))
        self.assertFalse([l for l in self.spawn_lines() if "hunter2" in l])

    def test_a_url_that_is_not_one_never_reaches_pip(self):
        for i, url in enumerate(("--index-url=http://evil.invalid", "file:///x --pre",
                                 "ext::sh -c touch% /tmp/pwned", "javascript:alert(1)", "")):
            self.add_url(url, f"odd{i}")
        self.migrate("-y", "--direct-urls", "--builds", "allow")
        for call in self.pip_calls():
            for arg in call:
                self.assertNotRegex(arg, r"evil\.invalid|ext::|javascript|--pre$")
        self.assertEqual(self.dst.installed(), {"solo": "1.0"})


# --------------------------------------------------------------------------
# Hostile input
# --------------------------------------------------------------------------

HOSTILE = re.compile(r"evil|pwned|/etc/(passwd|hosts)|\$\(|`|;|\.\./")


class TestHostileInput(PlmCase):

    def assert_nothing_hostile_was_run(self):
        for arg in self.arguments():
            self.assertNotRegex(arg, HOSTILE)

    def test_distribution_names_and_versions_from_metadata(self):
        self.src.add("solo")
        self.wheel("solo")
        for i, (name, version) in enumerate((
                ("--index-url=http://evil.invalid", "1.0"), ("-r/etc/passwd", "1.0"),
                ("evil; touch pwned", "1.0"), ("$(touch pwned)", "1.0"), ("../evil", "1.0"),
                ("evil name", "1.0"), ("evil @ http://evil.invalid/x.whl", "1.0"),
                ("looksfine1", "1.0 --index-url=http://evil.invalid"), ("looksfine2", "1.0; evil"),
                ("looksfine3", "`touch pwned`"), ("looksfine4", "../../evil"), ("", "1.0"),
                ("évil", "1.0"), ("looksfine5", "not a version evil"), ("looksfine6", ""))):
            self.src.add_metadata(f"hostile{i}-1.0",
                                  f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\n")
        res = self.expect(EXIT_OK, "-y", "--scope", "all")
        self.assert_target(solo="1.0")
        self.assert_nothing_hostile_was_run()
        self.assertFalse((self.cwd / "pwned").exists())
        self.assertIn("looksfine5", res.all)

    def test_requirements_in_metadata_are_not_run_either(self):
        self.src.add("solo", requires=["--index-url=http://evil.invalid", "evil @ http://evil.invalid/x",
                                       "evil; touch pwned", "$(pwned)"])
        self.wheel("solo")
        self.expect(EXIT_OK, "-y")
        self.assert_nothing_hostile_was_run()

    def test_terminal_escapes_in_metadata_are_not_printed(self):
        self.src.add("solo")
        self.wheel("solo")
        self.src.add_metadata("esc-1.0", "Metadata-Version: 2.1\nName: e\x1b[2Jsc\nVersion: 1\x1b]0;x\x07\n\n")
        res = self.expect(EXIT_OK, "-y")
        self.assertNotIn("\x1b[2J", res.all + self.log_text())
        self.assertNotIn("\x1b]0;", res.all + self.log_text())

    def test_terminal_escapes_in_what_a_child_says_are_not_printed(self):
        self.src.add("broken").add("native")
        self.wheel("broken", modules={"broken.py": "raise ValueError('bad \\x1b[2J thing \\x1b]0;x\\x07')\n"})
        self.sdist("native", fail="error: bad \x1b[2J build \x1b]0;x\x07")
        res = self.expect(EXIT_FAILURES, "-y", "--builds", "allow", "--color", "never")
        self.assertNotIn("\x1b", res.all + self.log_text() + json.dumps(self.record(), ensure_ascii=False))
        errors = {f["name"]: f["error"] for f in self.record()["failures"]}
        self.assertIn("thing", errors["broken"])
        self.assertIn("build", errors["native"])

    def test_line_breaks_in_what_is_written(self):
        breaks = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"
        self.src.add("solo")
        self.wheel("solo")
        for number, mark in enumerate(breaks):
            self.src.add(f"broken{number}", direct_url={
                "url": f"https://example.org/x{mark}evil-package==6.6{mark}#", "archive_info": {}})
        out = self.cwd / "out.txt"
        texts = [self.expect(EXIT_OK, "--export", out).stdout,
                 self.expect(EXIT_OK, "--dry-run", "--lock-file", self.cwd / "pins.txt").stdout,
                 out.read_bytes().decode(), self.log_text()]
        for text in texts:
            self.assertEqual([l for l in text.splitlines() if l.startswith("evil-package")], [])
        self.assertEqual([l for l in texts[2].splitlines() if l.strip() and not l.startswith("#")],
                         ["solo>=1.0"])

    def test_terminal_escapes_in_paths_and_versions_are_not_printed(self):
        self.src.add("solo")
        self.wheel("solo")
        for name, url in (("edi", "file:///tmp/%1b]0;pwn%07x%0a-e%20evil"),
                          ("edi2", "file:///tmp/\x1b[2Jx")):
            self.src.add(name, modules={}, top_level=False,
                         direct_url={"url": url, "dir_info": {"editable": True}})
        self.dst.add_metadata("solo-1.0", "Metadata-Version: 2.1\nName: solo\nVersion: 1\x1b]0;x\x07\n\n")
        for args in (["--dry-run", "--editables"], ["--check-only"], ["-y", QUICK, "--editables"],
                     ["-y", QUICK, "-v"]):
            with self.subTest(args=args):
                res = self.migrate(*args)
                self.assertNotIn("\x1b", res.all + self.log_text())
                self.assertEqual([l for l in res.all.splitlines() if l.startswith("-e evil")], [])

    def test_option_values_that_look_like_options(self):
        self.src.add("solo")
        self.wheel("solo")
        for args in (["--allow-build=--index-url=http://evil.invalid"],
                     ["--constraint=--index-url=http://evil.invalid"],
                     ["--from=--version"]):
            with self.subTest(args=args):
                self.migrate("-y", *args)
                self.assert_nothing_hostile_was_run()

    def test_modules_planted_in_the_working_directory(self):
        self.src.add("solo")
        self.wheel("solo")
        body = f"open({str(self.marker)!r}, 'a').write(__name__ + chr(10))\n"
        for name in ("json", "pip", "venv", "ensurepip", "importlib", "site", "sitecustomize",
                     "usercustomize", "sysconfig", "re", "solo", "compileall", "encodings"):
            (self.cwd / f"{name}.py").write_text(body)
        self.expect(EXIT_OK, "-y")
        self.assertFalse(self.code_ran(), "ran a file from the working directory")
        self.assert_target(solo="1.0")

    def test_environment_variables_that_redirect_an_install(self):
        self.src.add("app", requires=["lib"]).add("lib", requested=False)
        self.wheel("app", requires=["lib"])
        self.wheel("lib")
        elsewhere = self.tmp / "elsewhere"
        planted = self.tmp / "planted"
        (planted / "pip").mkdir(parents=True)
        for name in ("pip/__init__.py", "pip/__main__.py", "ensurepip.py", "venv.py"):
            (planted / name).write_text(f"open({str(self.marker)!r}, 'a').close()\n")
        res = self.migrate("-y", env=self.env(
            PIP_TARGET=elsewhere, PIP_PREFIX=elsewhere, PIP_ROOT=elsewhere, PIP_USER="1",
            PIP_DRY_RUN="1", PIP_NO_DEPS="1", PIP_REQUIRE_VIRTUALENV="1", PIP_IGNORE_INSTALLED="1",
            PIP_NO_BINARY=":all:", PIP_REPORT=self.tmp / "report", PIP_PYTHON="/usr/bin/false",
            PIP_LOG=self.tmp / "pip.log", PIP_QUIET="3", PIP_PLATFORM="win32",
            PIP_REQUIRE_HASHES="1", PIP_CONSTRAINT="/nonexistent", PIP_REQUIREMENT="/nonexistent",
            PYTHONPATH=planted, PYTHONSTARTUP="/nonexistent", VIRTUAL_ENV=self.src.path))
        self.assertEqual(res.returncode, 0, res.all)
        self.assert_target(app="1.0", lib="1.0")
        self.assertFalse(elsewhere.exists())
        self.assertFalse(self.code_ran(), "PYTHONPATH reached a child")
        self.assertFalse((self.tmp / "pip.log").exists() or (self.tmp / "report").exists())

    def test_a_pip_configuration_that_says_user(self):
        self.src.add("solo")
        self.wheel("solo")
        for directory in (".pip", ".config/pip", "Library/Application Support/pip"):
            (self.home / directory).mkdir(parents=True)
            (self.home / directory / "pip.conf").write_text("[install]\nuser = true\n")
        self.expect(EXIT_OK, "-y")
        self.assert_target(solo="1.0")

    def test_a_pip_configuration_that_redirects_an_install(self):
        self.src.add("app", requires=["lib"]).add("lib", requested=False)
        self.wheel("app", requires=["lib"])
        self.wheel("lib")
        elsewhere = self.tmp / "elsewhere"
        for directory in (".pip", ".config/pip", "Library/Application Support/pip"):
            (self.home / directory).mkdir(parents=True)
            (self.home / directory / "pip.conf").write_text(
                f"[global]\nno-deps = true\nfind-links = {self.index}\nno-index = true\n"
                f"[install]\ntarget = {elsewhere}\n[download]\nplatform = win32\n")
        res = self.migrate("-y", env=self.env(PIP_NO_INDEX=None, PIP_FIND_LINKS=None))
        self.assertFalse(elsewhere.exists())
        # Refusing would do too, as long as it does not claim to have migrated.
        if res.returncode == EXIT_OK:
            self.assert_target(app="1.0", lib="1.0")
        else:
            self.assert_target()

    def test_a_pip_configuration_file_is_where_an_index_may_come_from(self):
        self.src.add("solo")
        self.wheel("solo")
        (self.home / ".config" / "pip").mkdir(parents=True)
        (self.home / ".config" / "pip" / "pip.conf").write_text(
            f"[global]\nno-index = true\nfind-links = {self.index}\n")
        res = self.migrate("-y", env=self.env(PIP_NO_INDEX=None, PIP_FIND_LINKS=None))
        self.assertEqual(res.returncode, 0, res.all)
        self.assert_target(solo="1.0")


class TestFromFile(PlmCase):

    def use(self, text, *args, code=EXIT_OK, **kwargs):
        path = self.cwd / "reqs.txt"
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(textwrap.dedent(text))
        res = self.run_tool("--from-file", "reqs.txt", "--to", self.dst.path, *args, **kwargs)
        self.assertEqual(res.returncode, code, res.all)
        return res

    def test_names_and_pins(self):
        for name, version in (("solo", "2.0"), ("solo", "2.5"), ("app", "1.0")):
            self.wheel(name, version)
        self.use("""\
            # a comment
            Solo==2.0

            app   # no version at all
            """, "-y", QUICK)
        self.assert_target(solo="2.5", app="1.0")
        self.assertIsNone((self.record()["source"] or {}).get("version") or None)

    def test_exact_uses_the_pins(self):
        for version in ("2.0", "2.5"):
            self.wheel("solo", version)
        self.use("solo==2.0\n", "-y", QUICK, "--versions", "exact")
        self.assert_target(solo="2.0")

    def test_lines_that_are_anything_else_are_reported_and_never_run(self):
        self.wheel("solo")
        (self.cwd / "more.txt").write_text("evil-from-r\n")
        res = self.use(f"""\
            solo==1.0
            -e git+https://evil.invalid/x#egg=evil1
            -e /etc/passwd
            --editable ./evil2
            https://evil.invalid/evil3-1.0-py3-none-any.whl
            evil4 @ https://evil.invalid/evil4.whl
            git+https://me:hunter2@evil.invalid/evil5.git
            -r more.txt
            --requirement more.txt
            -c more.txt
            --index-url https://evil.invalid/simple
            --extra-index-url=https://me:hunter2@evil.invalid/simple
            -i https://evil.invalid
            --find-links /etc/passwd
            --pre
            --config-settings evil=1
            evil6==1.0 --hash=sha256:{'0' * 64}
            evil7; python_version < "3"
            evil8==1.0; sys_platform == "win32"
            $(touch pwned)
            `touch pwned`
            evil9; touch pwned
            ../evil10
            evil11==1.0 --index-url=https://evil.invalid
            evil12==../../x
            evil13===whatever evil
            """, "-y", QUICK)
        self.assert_target(solo="1.0")
        for arg in self.arguments():
            self.assertNotRegex(arg, r"evil|hunter2|more\.txt|/etc/passwd|pwned")
        self.assertFalse((self.cwd / "pwned").exists())
        for shown in ("more.txt", "evil4", "evil6", "evil7"):
            self.assertIn(shown, res.all)
        self.assertNotIn("hunter2", self.everything_written(res))

    def test_a_hashed_requirement_split_over_lines(self):
        self.wheel("solo")
        res = self.use(f"solo==1.0\nhashed==1.0 \\\n    --hash=sha256:{'0' * 64} \\\n"
                       f"    --hash=sha256:{'1' * 64}\n", "-y", QUICK)
        self.assert_target(solo="1.0")
        self.assertIn("hashed", res.all)

    def test_windows_line_ends_and_byte_order_mark(self):
        self.wheel("solo")
        self.wheel("app")
        self.use(b"\xef\xbb\xbfsolo==1.0\r\napp==1.0\r\n", "-y", QUICK)
        self.assert_target(solo="1.0", app="1.0")

    def test_missing_unreadable_and_binary_files_are_fatal(self):
        res = self.run_tool("--from-file", "nowhere.txt", "--to", self.dst.path, "-y", QUICK)
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        (self.cwd / "binary.txt").write_bytes(b"\xff\xfe\x00\x01garbage\x00")
        res = self.run_tool("--from-file", "binary.txt", "--to", self.dst.path, "-y", QUICK)
        self.assertIn(res.returncode, (EXIT_OK, EXIT_FATAL), res.all)
        res = self.run_tool("--from-file", self.cwd, "--to", self.dst.path, "-y", QUICK)
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)

    def test_from_and_from_file_are_a_usage_error(self):
        (self.cwd / "reqs.txt").write_text("solo\n")
        self.expect(EXIT_FATAL, "-y", QUICK, "--from-file", "reqs.txt")
        self.assert_target()

    def test_check_only(self):
        self.wheel("solo")
        self.use("solo==1.0\n", "--check-only", code=EXIT_FOUND)
        self.assert_target()

    def test_the_file_itself_is_left_alone(self):
        self.wheel("solo")
        self.use("solo==1.0\n", "-y", QUICK)
        self.assertEqual((self.cwd / "reqs.txt").read_text(), "solo==1.0\n")


# --------------------------------------------------------------------------
# Interpreters
# --------------------------------------------------------------------------

class TestInterpreters(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("solo")
        self.wheel("solo")

    def pythons_dir(self):
        self.globs = [str(self.tmp / "pythons" / "*" / "bin" / "python3")]
        return self.tmp / "pythons"

    def interp(self, version, venv, *, name="", **kwargs):
        """An interpreter where discovery finds it, at a version no real one has."""
        if version and version.count(".") < 2:
            version += ".0"
        return self.fake_python(self.pythons_dir() / (name or version) / "bin" / "python3", venv,
                                version=version, **kwargs)

    def test_unusable_interpreters_are_fatal_and_run_nothing(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        (self.tmp / "notpython").write_text("#!/bin/sh\necho hello\n")
        (self.tmp / "notpython").chmod(0o755)
        (self.tmp / "unrunnable").write_bytes(b"\x00\x01\x02")
        (self.tmp / "unrunnable").chmod(0o755)
        for option in ("--from", "--to"):
            for value in (self.tmp / "nowhere", empty, "9.99", "python9", self.tmp / "notpython",
                          self.tmp / "unrunnable", "/etc/hosts", ""):
                with self.subTest(option=option, value=str(value)):
                    other = ["--to", self.dst.path] if option == "--from" else ["--from", self.src.path]
                    res = self.run_tool(option, value, *other, "-y")
                    self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        self.assertEqual(self.pip_calls("install"), [])
        self.assert_target()

    def test_source_and_target_the_same(self):
        for source in (self.dst.path, self.dst.python, f"{self.dst.path}/../dst"):
            with self.subTest(source=str(source)):
                res = self.run_tool("--from", source, "--to", self.dst.path, "-y")
                self.assertEqual(res.returncode, EXIT_FATAL, res.all)
                self.assertRegex(res.all, r"(?i)same")

    def test_two_names_for_one_global_python_are_the_same(self):
        real = self.interp("3.91", self.dst)
        link = self.tmp / "link"
        link.symlink_to(real)
        res = self.run_tool("--from", link, "--to", real, "-y")
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        self.assertRegex(res.all, r"(?i)same")

    def test_two_venvs_of_one_python_are_not_the_same(self):
        self.expect(EXIT_FOUND, "--check-only")

    def test_yes_never_guesses_the_source(self):
        other = self.interp("3.91", self.src)
        res = self.run_tool("--to", self.dst.path, "-y")
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        self.assertRegex(res.all, rf"--from (3\.91\b|{re.escape(str(other))})")
        self.assertEqual(self.pip_calls("install"), [])

    def test_read_only_modes_do_not_guess_it_without_a_terminal(self):
        self.interp("3.91", self.src)
        res = self.run_tool("--to", self.dst.path, "--check-only", timeout=60)
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)

    def test_no_yes_and_no_terminal_is_fatal_at_once(self):
        res = self.migrate(timeout=60)
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        self.assertRegex(res.all, r"-y|--yes")
        res = self.run_tool(timeout=60)
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        self.assert_target()

    def test_a_version_picks_the_matching_interpreter(self):
        self.interp("3.91", self.src)
        wrong = Venv(self.tmp / "wrong", template_bare()).add("wrongone")
        self.interp("3.92", wrong)
        res = self.run_tool("--from", "3.91", "--to", self.dst.path, "--json")
        self.assertEqual(res.returncode, EXIT_FOUND, res.all)
        self.assertIn("solo", res.stdout)
        self.assertNotIn("wrongone", res.stdout)

    def test_versions_match_by_part_not_by_prefix(self):
        self.interp("3.910", self.src)
        res = self.run_tool("--from", "3.91", "--to", self.dst.path, "--json")
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)

    def test_a_version_prefers_one_that_is_not_externally_managed(self):
        managed = Venv(self.tmp / "managed", template_bare()).add("managedone")
        self.interp("3.91", managed, name="a", managed=True)
        self.interp("3.91", self.src, name="b")
        res = self.run_tool("--from", "3.91", "--to", self.dst.path, "--json")
        self.assertIn("solo", res.stdout, res.all)
        self.assertNotIn("managedone", res.stdout)

    def test_a_version_prefers_a_regular_build_to_a_free_threaded_one(self):
        threaded = Venv(self.tmp / "threaded", template_bare()).add("threadedone")
        self.interp("3.91", threaded, name="a", free_threaded=True)
        self.interp("3.91", self.src, name="b")
        res = self.run_tool("--from", "3.91", "--to", self.dst.path, "--json")
        self.assertIn("solo", res.stdout, res.all)
        self.assertNotIn("threadedone", res.stdout)

    def user_site(self, python):
        user = subprocess.run(
            [str(python), "-I", "-c", "import site; print(site.getusersitepackages())"],
            capture_output=True, text=True, env={"HOME": str(self.home), "PATH": SYSTEM_PATH},
        ).stdout.strip()
        self.assertTrue(user.startswith(str(self.home)), user)
        return Path(user)

    def user_site_package(self, python, name):
        info = self.user_site(python) / f"{name}-7.0.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 7.0\n\n")

    def test_user_site_packages_of_a_global_source_come_first(self):
        python = self.interp("3.91", self.src)
        self.user_site_package(python, "solo")
        out = self.cwd / "out.txt"
        res = self.run_tool("--from", python, "--export", out)
        self.assertEqual(res.returncode, 0, res.all)
        self.assertIn("solo>=7.0", out.read_text().replace(" ", ""))

    def test_a_venv_source_does_not_see_the_user_site(self):
        self.user_site_package(self.src.python, "stray")
        self.assertEqual(sorted(self.exported()), ["solo"])

    def test_an_older_target_is_allowed_with_a_warning(self):
        newer = self.interp("3.99", self.src)
        res = self.run_tool("--from", newer, "--to", self.dst.path, "--check-only")
        self.assertEqual(res.returncode, EXIT_FOUND, res.all)
        self.assertRegex(res.all, r"(?i)older")

    def test_a_free_threaded_target_is_labelled(self):
        target = self.interp("3.91", self.dst, free_threaded=True, is_venv=True)
        res = self.run_tool("--from", self.src.path, "--to", target, "--check-only")
        self.assertIn("3.91.0t", res.all)
        self.assertRegex(res.all, r"(?i)fewer|free-threaded")

    def test_pythons_lists_what_was_found(self):
        one = self.interp("3.91", self.src)
        two = self.interp("3.92", self.dst, managed=True)
        res = self.run_tool("--pythons")
        self.assertEqual(res.returncode, 0, res.all)
        for path in (one, two):
            self.assertIn(str(path), res.stdout)
        self.assertRegex(res.stdout, r"(?i)externally managed")
        self.assertLess(res.stdout.index(str(two)), res.stdout.index(str(one)))

    def test_discovery_never_uses_path(self):
        decoy = self.fake_python(self.tmp / "onpath" / "python3.91", self.src, version="3.91.0")
        res = self.run_tool("--pythons", env=self.env(PATH=f"{decoy.parent}:{SYSTEM_PATH}"))
        self.assertNotIn(str(decoy), res.stdout)
        self.assertFalse(self.calls.exists())

    # -- targets that must not be changed --

    def test_an_externally_managed_target_is_refused(self):
        target = self.interp("3.91", self.dst, managed=True)
        res = self.run_tool("--from", self.src.path, "--to", target, "-y")
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        self.assertIn("--break-system-packages", res.all)
        self.assertEqual(self.pip_calls("install"), [])
        self.assert_target()

    def test_break_system_packages_allows_it(self):
        target = self.interp("3.91", self.dst, managed=True)
        # Without a rehearsal: a venv made by a pretend global Python is nobody's.
        res = self.run_tool("--from", self.src.path, "--to", target, "-y", "--no-rehearsal",
                            "--break-system-packages")
        self.assertEqual(res.returncode, 0, res.all)
        self.assert_target(solo="1.0")
        self.assertIn("--break-system-packages", self.target_installs()[-1])

    def test_a_global_target_is_installed_into_with_a_warning(self):
        target = self.interp("", self.dst, name="global")
        self.dst.add("helper", modules={"helper.py": ""})
        res = self.run_tool("--from", self.src.path, "--to", target, "-y")
        self.assertEqual(res.returncode, 0, res.all)
        self.assert_target(solo="1.0", helper="1.0")
        self.assertRegex(res.all, r"(?i)not a virtual environment")
        self.assertNotIn("--break-system-packages", self.target_installs()[-1])
        self.assertTrue([l for l in self.spawn_lines()
                         if " -m venv " in l and "--system-site-packages" in l])

    def user_target(self):
        # pip allows --user in a venv that sees its base; the wrapper hides that it is one.
        cfg = self.dst.path / "pyvenv.cfg"
        cfg.write_text(re.sub(r"(?m)^include-system-site-packages.*$",
                              "include-system-site-packages = true", cfg.read_text()))
        target = self.interp("", self.dst, name="global")
        return target, self.user_site(target)

    def migrate_to_user_site(self, target, user):
        res = self.run_tool("--from", self.src.path, "--to", target, "-y", "--user", "--no-rehearsal")
        self.assertEqual(res.returncode, 0, res.all)
        self.assert_target()
        self.assertTrue((user / "solo.py").exists(), res.all)
        self.assertIn("--user", self.target_installs()[-1])
        self.assertEqual(self.names(self.record()["migrated"]), ["solo"])

    def test_user_when_there_was_no_user_site_yet(self):
        target, user = self.user_target()
        self.assertFalse(user.exists())
        self.migrate_to_user_site(target, user)

    def test_user_installs_into_the_user_site(self):
        # Undoing this cannot be tested: pip in a venv, which this target really
        # is, refuses to uninstall anything outside of it.
        target, user = self.user_target()
        user.mkdir(parents=True)
        self.migrate_to_user_site(target, user)

    def test_require_venv(self):
        target = self.interp("3.91", self.dst)
        res = self.run_tool("--from", self.src.path, "--to", target, "-y", "--require-venv")
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        self.assertEqual(self.pip_calls("install"), [])
        self.assert_target()
        self.expect(EXIT_OK, "-y", "--require-venv")

    def test_user_is_not_for_venvs(self):
        self.expect(EXIT_FATAL, "-y", "--user")
        self.assert_target()

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_an_unwritable_target_is_refused_before_anything_is_resolved(self):
        self.dst.site.chmod(0o555)
        res = self.expect(EXIT_FATAL, "-y")
        self.dst.site.chmod(0o755)
        self.assertEqual(self.pip_calls("install"), [])
        self.assertRegex(res.all, r"--user|--new-venv")

    # -- pip --

    def test_a_target_without_pip_is_driven_from_outside(self):
        shutil.rmtree(self.dst.path)
        self.dst = Venv(self.tmp / "dst", template_bare())
        self.expect(EXIT_OK, "-y")
        self.assert_target(solo="1.0")
        self.assertFalse((self.dst.site / "pip").exists(), "pip was installed into the target")
        self.assertTrue(self.pip_calls("--python") or
                        [s for s in self.spawns() if "--python" in s["args"]])

    def test_a_target_with_an_old_pip_is_driven_from_outside(self):
        init = self.dst.own_pip() / "__init__.py"
        init.write_text(re.sub(r'__version__ = "[^"]*"', '__version__ = "22.3.1"', init.read_text()))
        old, = self.dst.site.glob("pip-*.dist-info")
        metadata = (old / "METADATA").read_text()
        (old / "METADATA").write_text(re.sub(r"(?m)^Version: .*$", "Version: 22.3.1", metadata, count=1))
        old.rename(self.dst.site / "pip-22.3.1.dist-info")
        self.dst.patch_pip("""
            if "install" in argv or "download" in argv or "wheel" in argv:
                raise SystemExit("the target's old pip was used")
            """)
        self.expect(EXIT_OK, "-y")
        self.assert_target(solo="1.0")

    def test_a_pip_configuration_does_not_redirect_the_driver_either(self):
        shutil.rmtree(self.dst.path)
        self.dst = Venv(self.tmp / "dst", template_bare())
        real = self.fake_python(self.tmp / "real", self.dst, is_venv=True)
        python = self.tmp / "opt" / "python"
        python.parent.mkdir()
        # As an old Python: the pip that comes with it has to be upgraded first.
        python.write_text("#!/bin/bash\n" + textwrap.dedent(f"""\
            "{real}" "$@" || exit $?
            case " $* " in *" -m venv "*)
              for site in "${{@: -1}}"/lib/python*/site-packages; do
                if [ -d "$site/pip" ]; then
                  mv "$site"/pip-*.dist-info "$site/pip-22.0.dist-info"
                  sed -i.bak 's/^Version: .*/Version: 22.0/' "$site/pip-22.0.dist-info/METADATA"
                  sed -i.bak 's/^__version__ = .*/__version__ = "22.0"/' "$site/pip/__init__.py"
                fi
              done;;
            esac
            """))
        python.chmod(0o755)
        self.wheel("pip", "25.0", modules={"pip/__init__.py": '__version__ = "25.0"\n'})
        away = self.tmp / "away"
        conf = self.tmp / "pip.conf"
        conf.write_text(f"[install]\ntarget = {away}\n")
        self.run_tool("--from", self.src.path, "--to", python, "--check-only",
                      env=self.env(PIP_CONFIG_FILE=conf))
        self.assertTrue(self.pip_calls("--upgrade"), "the driver's pip was not upgraded")
        self.assertFalse(away.exists(), "pip.conf redirected the driver's pip")

    def test_a_source_needs_no_pip(self):
        self.assertFalse((self.src.site / "pip").exists())
        self.expect(EXIT_FOUND, "--check-only")


class TestUsageErrors(PlmCase):
    """Exit 1, not argparse's 2: 2 means that some packages were not migrated."""

    def test_exit_1(self):
        for args in (["--nonsense"], ["--jobs", "0"], ["--jobs", "17"], ["--jobs", "many"],
                     ["--retries", "-1"], ["--timeout", "0"], ["--timeout", "soon"],
                     ["--versions", "newest"], ["--scope", "some"], ["--builds", "maybe"],
                     ["--color", "purple"], ["-i", "-y"], ["-i", "-q"], ["--history", "x"],
                     ["stray"], ["--from"], ["--spec"]):
            with self.subTest(args=args):
                res = self.run_tool(*args)
                self.assertEqual(res.returncode, EXIT_FATAL, res.all)
                self.assertTrue(res.stderr.strip())
        self.assertEqual(self.spawns(), [])
        self.assertEqual(self.history(), [])

    def test_help_covers_every_option(self):
        res = self.run_tool("--help")
        self.assertEqual(res.returncode, 0)
        self.assertEqual([o for o in LONG_OPTIONS
                          if not re.search(rf"{o}(?![\w-])", res.stdout)], [])

    def test_version(self):
        res = self.run_tool("--version")
        self.assertEqual(res.stdout.strip(), "PakLibMigrate 1.0.0")


class TestConfig(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("solo").add("other")
        self.wheel("solo")
        self.wheel("other")

    def config(self, data):
        path = self.home / ".paklibmigraterc.json"
        path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
        path.chmod(0o600)

    def test_keys_stand_in_for_options(self):
        self.config({"from": str(self.src.path), "exclude": ["other"], "versions": "exact"})
        out = self.cwd / "x.txt"
        res = self.run_tool("--export", out)
        self.assertEqual(res.returncode, 0, res.all)
        self.assertEqual(out.read_text().split()[-1], "solo==1.0")

    def test_command_line_wins(self):
        self.config({"versions": "exact", "only": ["other"], "from": "/nonexistent"})
        self.assertEqual(self.exported("--versions", "min", "--only", "solo"), {"solo": ">=1.0"})

    def test_no_config(self):
        self.config({"exclude": ["other"]})
        self.assertEqual(sorted(self.exported("--no-config")), ["other", "solo"])

    def test_bad_keys_warn_and_are_ignored(self):
        self.config({"nonsense": True, "jobs": "eight", "scope": "everything", "only": "solo",
                     "strict": "yes", "timeout": "soon", "exclude": ["other"], "from": 3, "builds": 1,
                     "retries": True, "pre": 1})
        specs = self.exported()
        self.assertEqual(specs, {"solo": ">=1.0"})
        for key in ("nonsense", "jobs", "scope", "only", "strict", "timeout", "builds", "retries",
                    "pre"):
            self.assertRegex(self.last.all, rf"config key:? '{key}'")

    def test_unreadable_config_files_warn(self):
        for data in (b"{not json", b"\xff\xfe{", b"[1, 2]", b""):
            with self.subTest(data=data):
                self.config(data)
                self.assertEqual(sorted(self.exported()), ["other", "solo"])
                self.assertIn(".paklibmigraterc.json", self.last.all)

    def test_yes_in_the_config_does_not_make_undo_or_listing_modes_fail(self):
        self.config({"yes": True, "scope": "all"})
        self.assertEqual(self.run_tool("--history").returncode, 0)

    def test_to_is_used_outside_a_venv(self):
        self.config({"to": str(self.dst.path)})
        # As if the script were run by a global Python: which is not this one.
        decoy = Venv(self.tmp / "decoy", template_full())
        self.hook.update(not_a_venv=True, executable=str(decoy.python))
        res = self.run_tool("--from", self.src.path, "-y", QUICK)
        self.assertEqual(res.returncode, 0, res.all)
        self.assertEqual(decoy.installed(), {})
        self.assert_target(solo="1.0", other="1.0")

    def test_to_is_ignored_in_a_venv(self):
        decoy = Venv(self.tmp / "decoy", template_full())
        self.config({"to": str(decoy.path)})
        res = self.run_tool("--from", self.src.path, "-y", QUICK)
        self.assertEqual(res.returncode, 0, res.all)
        self.assertEqual(decoy.installed(), {})
        self.assert_target(solo="1.0", other="1.0")

    def test_an_unusable_to_does_not_stop_a_run_in_a_venv(self):
        self.config({"to": "/nonexistent"})
        res = self.run_tool("--from", self.src.path, "--check-only")
        self.assertEqual(res.returncode, EXIT_FOUND, res.all)

    def test_to_on_the_command_line_still_wins_in_a_venv(self):
        self.config({"to": "/nonexistent"})
        self.expect(EXIT_OK, "-y", QUICK)
        self.assert_target(solo="1.0", other="1.0")


class TestNothingRunsUnasked(PlmCase):
    """What only the requirements of a package bring in is built by pip while it
    resolves, --only-binary or not, if they say where to get it from."""

    def setUp(self):
        super().setUp()
        away = self.tmp / "away"
        away.mkdir()
        self.url = make_sdist(away, "hidden", marker=self.marker).as_uri()
        git = self.tmp / "bin" / "git"
        git.parent.mkdir()
        git.write_text(f'#!/bin/bash\necho git >> "{self.marker}"\nexit 1\n')
        git.chmod(0o755)
        self.src.add("solo")
        self.wheel("solo")

    def env(self, **extra):
        return super().env(**{"PATH": f"{self.tmp / 'bin'}:{SYSTEM_PATH}", **extra})

    def test_a_dependency_from_a_url(self):
        self.src.add("app")
        self.wheel("app", requires=["middle"])
        for args, code in ((["--check-only"], EXIT_FOUND), (["--json"], EXIT_FOUND),
                           (["-y", QUICK], EXIT_FAILURES)):
            for url in (self.url, "git+https://127.0.0.1:9/hidden.git"):
                with self.subTest(url=url, args=args):
                    self.wheel("middle", requires=[f"hidden @ {url}"])
                    self.marker.unlink(missing_ok=True)
                    res = self.migrate(*args)
                    self.assertFalse(self.code_ran(), "ran code that nobody allowed")
                    self.assertEqual(res.returncode, code, res.all)
        # Without taking the others with it.
        self.assert_target(solo="1.0")
        for record in self.history()[-2:]:
            failure, = record["failures"]
            self.assertEqual(failure["name"], "app")
            self.assertRegex(failure["error"], r"hidden|middle")

    def test_a_dependency_from_a_url_of_what_may_be_built(self):
        self.src.add("app")
        self.sdist("app", marker="", requires=[f"hidden @ {self.url}"])
        self.expect(EXIT_FAILURES, "-y", QUICK, "--allow-build", "app")
        self.assertFalse(self.code_ran(), "built what nobody allowed")
        self.assert_target(solo="1.0")


class TestLock(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("solo")
        self.wheel("solo")

    def test_a_closed_stdin_is_not_a_terminal(self):
        for args in ([], ["--lock-file", self.cwd / "pins.txt"]):
            with self.subTest(args=args):
                res = subprocess.run(
                    ["/bin/sh", "-c", 'exec "$@" <&-', "sh",
                     *self.command("--from", self.src.path, "--to", self.dst.path, *args)],
                    capture_output=True, text=True, env=self.env(), cwd=self.cwd, timeout=TIMEOUT)
                self.assertIn(res.returncode, (EXIT_FATAL, EXIT_FOUND), res.stderr)
                self.assertNotIn("Traceback", res.stderr)
                self.assert_target()

    def test_a_second_run_is_refused(self):
        path = self.home / ".paklibmigrate.lock"
        with open(path, "w") as held:
            os.chmod(path, 0o600)
            held.write("4242\n")
            held.flush()
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            res = self.expect(EXIT_FATAL, "-y", QUICK)
            self.assertIn("4242", res.all)
            self.assertEqual(path.read_text().strip(), "4242", "erased the holder's pid")
            self.assertEqual(self.target_installs(), [])
            self.assert_target()
            self.expect(EXIT_OK, "-y", QUICK, "--no-lock")
        self.assert_target(solo="1.0")

    def test_undo_needs_it_too(self):
        self.expect(EXIT_OK, "-y", QUICK)
        with open(self.home / ".paklibmigrate.lock", "r+") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            res = self.run_tool("--undo", "-y")
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)
        self.assert_target(solo="1.0")

    def test_the_lock_is_released(self):
        self.expect(EXIT_OK, "-y", QUICK)
        self.expect(EXIT_OK, "-y", QUICK)


class TestHistory(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("solo")
        self.wheel("solo")

    def test_recorded_by_default_privately(self):
        self.expect(EXIT_OK, "-y", QUICK)
        path = self.home / ".paklibmigrate_history.jsonl"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(len(self.history()), 1)

    def test_check_only_is_a_run(self):
        self.expect(EXIT_FOUND, "--check-only")
        self.assertEqual(self.record()["exit_code"], EXIT_FOUND)
        self.assertEqual(self.record()["migrated"], [])

    def test_no_log_json(self):
        self.expect(EXIT_OK, "-y", QUICK, "--no-log-json")
        self.assertEqual(self.history(), [])

    def test_log_json_false_in_the_config_and_overridden(self):
        path = self.home / ".paklibmigraterc.json"
        path.write_text(json.dumps({"log_json": False}))
        path.chmod(0o600)
        self.expect(EXIT_OK, "-y", QUICK, "--only", "nothing")
        self.assertEqual(self.history(), [])
        self.expect(EXIT_OK, "-y", QUICK, "--log-json")
        self.assertEqual(len(self.history()), 1)

    def test_history_shows_past_runs(self):
        res = self.run_tool("--history")
        self.assertEqual(res.returncode, 0, res.all)
        self.expect(EXIT_OK, "-y", QUICK)
        res = self.run_tool("--history", "5")
        self.assertEqual(res.returncode, 0, res.all)
        self.assertIn(self.record()["timestamp"][:10], res.stdout)

    def test_history_survives_damaged_lines(self):
        path = self.home / ".paklibmigrate_history.jsonl"
        path.write_text('not json\n[1]\n{"timestamp": 5, "migrated": "x", "source": 3}\n{}\n')
        path.chmod(0o600)
        res = self.run_tool("--history")
        self.assertEqual(res.returncode, 0, res.all)

    def test_keeps_the_newest_500(self):
        path = self.home / ".paklibmigrate_history.jsonl"
        path.write_text("".join(json.dumps({"n": n}) + "\n" for n in range(600)))
        path.chmod(0o600)
        self.expect(EXIT_OK, "-y", QUICK)
        records = self.history()
        self.assertEqual(len(records), 500)
        self.assertEqual(records[-2], {"n": 599})


# --------------------------------------------------------------------------
# Undo
# --------------------------------------------------------------------------

class TestUndo(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("app", "1.0", requires=["lib"]).add("lib", "1.0", requested=False)
        self.src.add("solo", "2.0")
        self.dst.add("solo", "1.0").add("bystander", "1.0")
        self.wheel("app", "1.0", requires=["lib"])
        self.wheel("lib", "1.0")
        self.wheel("solo", "1.0")
        self.wheel("solo", "2.0")

    def migrated(self):
        self.expect(EXIT_OK, "-y", QUICK)
        self.assert_target(app="1.0", lib="1.0", solo="2.0", bystander="1.0")
        path, = self.rollbacks()
        return path

    def undo(self, *args, code=EXIT_OK, **kwargs):
        res = self.run_tool("--undo", *args, **kwargs)
        self.assertEqual(res.returncode, code, res.all)
        return res

    def test_removes_what_was_added_and_restores_what_was_replaced(self):
        self.migrated()
        self.undo("-y")
        self.assert_target(solo="1.0", bystander="1.0")
        self.assertTrue(self.dst.importable("solo"))
        self.assertFalse(self.dst.importable("app"))
        restore = self.pip_calls("install")[-1]
        self.assertIn("--no-deps", restore)
        self.assertTrue([a for a in restore if a.startswith("--only-binary")], restore)

    def test_a_file_can_be_named(self):
        path = self.migrated()
        newer = self.home / ".paklibmigrate_rollback_20990101_000000.json"
        newer.write_text("{}")
        newer.chmod(0o600)
        self.undo(path, "-y")
        self.assert_target(solo="1.0", bystander="1.0")

    def test_a_file_from_elsewhere_is_never_undone_unasked(self):
        # It says which program to run.
        path = self.cwd / "undo.json"
        own = self.migrated()
        before = self.dst.snapshot()
        started = len(self.spawns())
        other = self.fake_python(self.tmp / "other", self.dst, is_venv=True)
        path.write_text(own.read_text().replace(str(self.dst.python), str(other)))
        self.assertIn(str(other), path.read_text())
        path.chmod(0o600)
        self.undo("undo.json", "-y", code=EXIT_FATAL)
        self.assertFalse(self.calls.exists(), "ran the interpreter that a file named")
        # Nor one that no run of this account was into.
        os.replace(own, path)
        self.undo("undo.json", "-y", code=EXIT_FATAL)
        self.undo("undo.json", code=EXIT_FATAL)
        rc, out = self.run_tty("--undo", "undo.json", answers=[(r"\(y/N\)", "n\n")])
        self.assertIn(rc, (EXIT_OK, EXIT_FATAL), out)
        self.assertIn(str(self.dst.python), out)
        self.assertEqual(self.spawns()[started:], [],
                         "ran the interpreter that a file named, without asking")
        self.assert_unchanged(before)
        rc, out = self.run_tty("--undo", "undo.json", answers=[(r"\(y/N\)", "y\n")])
        self.assertEqual(rc, EXIT_OK, out)
        self.assert_target(solo="1.0", bystander="1.0")

    def test_what_was_undone_is_not_undone_again(self):
        path = self.migrated()
        self.undo("-y")
        # By hand, and nothing to do with the run that was undone.
        self.dst.add("app", "1.0", requires=["lib"]).add("lib", "1.0")
        before = self.dst.snapshot()
        for args in ([], [path]):
            with self.subTest(args=args):
                res = self.run_tool("--undo", *args, "-y")
                self.assertIn(res.returncode, (EXIT_OK, EXIT_FATAL), res.all)
                self.assert_unchanged(before)
        self.assertRegex(res.all, r"(?i)undone|no such|cannot read")

    def test_the_plan_is_shown(self):
        self.migrated()
        res = self.undo("-y")
        for name in ("app", "lib", "solo"):
            self.assertRegex(res.stdout, rf"(?m)^\W*{name}\b")
        self.assertNotIn("bystander", res.stdout)

    def test_without_a_yes_or_a_terminal_it_does_nothing(self):
        self.migrated()
        before = self.dst.snapshot()
        self.undo(code=EXIT_FATAL)
        self.assert_unchanged(before)

    def test_on_a_terminal_it_asks(self):
        self.migrated()
        before = self.dst.snapshot()
        rc, out = self.run_tty("--undo", answers=[(r"\(y/N\)", "n\n")])
        self.assertEqual(rc, EXIT_OK, out)
        self.assert_unchanged(before)
        rc, out = self.run_tty("--undo", answers=[(r"\(y/N\)", "y\n")])
        self.assertEqual(rc, EXIT_OK, out)
        self.assert_target(solo="1.0", bystander="1.0")

    def test_dry_run_changes_nothing(self):
        self.migrated()
        before = self.dst.snapshot()
        res = self.undo("--dry-run")
        self.assertIn("app", res.stdout)
        self.assert_unchanged(before)

    def test_what_changed_since_is_left_alone(self):
        self.migrated()
        # Upgraded by hand after the migration.
        for path in self.dst.site.glob("lib-1.0.dist-info"):
            shutil.rmtree(path)
        self.dst.add("lib", "5.0")
        res = self.run_tool("--undo", "-y")
        self.assertIn(res.returncode, (EXIT_OK, EXIT_FAILURES), res.all)
        self.assert_target(solo="1.0", bystander="1.0", lib="5.0")
        self.assertRegex(res.all, r"lib\b.*5\.0|5\.0.*lib\b")

    def test_a_conflict_it_adds_is_reported(self):
        self.migrated()
        # Installed by hand after the migration, and in need of what it brought.
        self.dst.add("later", requires=["lib"])
        res = self.undo("-y", code=EXIT_FAILURES)
        self.assertRegex(res.all, r"(?i)conflict.*later|later.*lib")
        self.assert_target(solo="1.0", bystander="1.0", later="1.0")

    def test_nothing_to_undo(self):
        res = self.run_tool("--undo", "-y")
        self.assertIn(res.returncode, (EXIT_OK, EXIT_FATAL), res.all)

    def test_a_named_file_that_is_not_there_is_fatal(self):
        self.undo(self.tmp / "nowhere.json", "-y", code=EXIT_FATAL)

    def test_tampered_files_are_refused_before_anything_runs(self):
        path = self.migrated()
        original = path.read_text()
        before = self.dst.snapshot()
        for bad in ('"--index-url=http://evil.invalid"', '"-r/etc/passwd"', '"evil;pwned"',
                    '"../evil"', '"app\\nevil"', '""', "5", "null", '["evil"]'):
            for quoted in ('"app"', '"1.0"'):
                if quoted not in original:
                    self.fail(f"{quoted} is not a JSON string in the rollback: {original}")
                with self.subTest(bad=bad, instead_of=quoted):
                    path.write_text(original.replace(quoted, bad))
                    self.undo("-y", code=EXIT_FATAL)
        for text in ("", "not json", "[]", "{}", "null", "\x00"):
            with self.subTest(text=text):
                path.write_text(text)
                self.undo("-y", code=EXIT_FATAL)
        for arg in self.arguments():
            self.assertNotRegex(arg, HOSTILE)
        self.assert_unchanged(before)

    def test_the_recorded_interpreter_must_still_be_there(self):
        path = self.migrated()
        path.write_text(path.read_text().replace(str(self.dst.path), str(self.tmp / "gone")))
        before = self.dst.snapshot()
        self.undo("-y", code=EXIT_FATAL)
        self.assert_unchanged(before)

    def test_the_recorded_interpreter_must_have_the_same_version(self):
        path = self.migrated()
        version = self.record()["target_version"]
        self.assertIn(f'"{version}"', path.read_text())
        path.write_text(path.read_text().replace(f'"{version}"', '"3.1.4"'))
        before = self.dst.snapshot()
        self.undo("-y", code=EXIT_FATAL)
        self.assert_unchanged(before)

    def recorded_as(self, path, version):
        data = json.loads(path.read_text())
        data["target_version"] = version
        path.write_text(json.dumps(data))

    def test_a_patch_release_of_the_target_is_no_reason_to_refuse(self):
        path = self.migrated()
        major, minor, patch = self.record()["target_version"].split(".")
        self.recorded_as(path, f"{major}.{minor}.{int(patch) + 1}")
        self.undo("-y")
        self.assert_target(solo="1.0", bystander="1.0")

    def test_another_minor_version_of_the_target_is_refused(self):
        path = self.migrated()
        major, minor, patch = self.record()["target_version"].split(".")
        before = self.dst.snapshot()
        for version in (f"{major}.{int(minor) - 1}.{patch}", f"{major}.{int(minor) + 1}.{patch}",
                        f"{major}.{minor}0.{patch}", f"{int(major) + 1}.{minor}.{patch}"):
            with self.subTest(version=version):
                self.recorded_as(path, version)
                self.undo("-y", code=EXIT_FATAL)
        self.assert_unchanged(before)

    def test_a_file_others_can_write_is_refused(self):
        path = self.cwd / "undo.json"
        shutil.copy(self.migrated(), path)
        before = self.dst.snapshot()
        for mode in (0o620, 0o602, 0o666):
            with self.subTest(mode=oct(mode)):
                path.chmod(mode)
                rc, out = self.run_tty("--undo", "undo.json", answers=[(r"\(y/N\)", "y\n")])
                self.assertEqual(rc, EXIT_FATAL, out)
        self.assert_unchanged(before)

    def test_the_recorded_interpreter_is_not_a_way_to_run_a_program(self):
        path = self.migrated()
        text = path.read_text()
        path.write_text(text.replace(str(self.dst.python), "--version"))
        self.assertNotEqual(path.read_text(), text)
        self.undo("-y", code=EXIT_FATAL)
        self.assertNotIn("--version", [s["args"][0] for s in self.spawns()])

    def test_undo_works_on_the_recorded_target_not_the_current_one(self):
        self.migrated()
        other = Venv(self.tmp / "other", template_full()).add("app", "1.0").add("solo", "2.0")
        before = other.snapshot()
        res = self.run_tool("--undo", "-y", runner=other.python)
        self.assertEqual(res.returncode, EXIT_OK, res.all)
        self.assert_target(solo="1.0", bystander="1.0")
        self.assertEqual(self._changed(before, other.snapshot()), [])

    def test_running_it_twice_does_no_harm(self):
        self.migrated()
        self.undo("-y")
        res = self.run_tool("--undo", "-y")
        self.assertIn(res.returncode, (EXIT_OK, EXIT_FATAL, EXIT_FAILURES), res.all)
        self.assert_target(solo="1.0", bystander="1.0")

    def test_a_version_that_is_gone_from_the_index(self):
        self.migrated()
        next(self.index.glob("solo-1.0*")).unlink()
        self.undo("-y", code=EXIT_FAILURES)
        installed = self.dst.installed()
        self.assertNotIn("app", installed)
        self.assertEqual(installed["bystander"], "1.0")
        # What could not be put back is not lost either.
        self.assertIn("solo", installed)


class TestRollbackFiles(PlmCase):

    def test_the_five_newest_are_kept(self):
        for day in range(1, 8):
            path = self.home / f".paklibmigrate_rollback_2020010{day}_120000.json"
            path.write_text("{}")
            path.chmod(0o600)
            os.utime(path, (1577880000 + day * 86400,) * 2)
        self.src.add("solo")
        self.wheel("solo")
        self.expect(EXIT_OK, "-y", QUICK)
        names = [p.name for p in self.rollbacks()]
        self.assertEqual(len(names), 5)
        self.assertEqual([n[24:32] for n in names[:4]], ["20200104", "20200105", "20200106", "20200107"])

    def test_the_file_of_this_run_is_never_the_one_that_goes(self):
        # A clock that was wrong once.
        keep = self.home / ".paklibmigrate_rollback_of_mine.json"
        for path in [keep, *(self.home / f".paklibmigrate_rollback_2099010{day}_120000.json"
                             for day in range(1, 7))]:
            path.write_text("{}")
            path.chmod(0o600)
        self.src.add("solo")
        self.wheel("solo")
        self.expect(EXIT_OK, "-y", QUICK)
        self.assertTrue(Path(self.record()["rollback"]).exists())
        self.assertTrue(keep.exists(), "not a name this tool gives")

    def test_a_file_that_only_looks_like_one_is_left_alone(self):
        keep = self.home / ".paklibmigrate_rollback_0000_of_mine.json"
        for path in [keep, *(self.home / f".paklibmigrate_rollback_2020010{day}_120000.json"
                             for day in range(1, 8))]:
            path.write_text("{}")
            path.chmod(0o600)
        self.src.add("solo")
        self.wheel("solo")
        self.expect(EXIT_OK, "-y", QUICK)
        self.assertTrue(keep.exists())

    def test_rollbacks_lists_them(self):
        res = self.run_tool("--rollbacks")
        self.assertEqual(res.returncode, 0, res.all)
        self.src.add("solo")
        self.wheel("solo")
        self.expect(EXIT_OK, "-y", QUICK)
        res = self.run_tool("--rollbacks")
        self.assertEqual(res.returncode, 0, res.all)
        self.assertIn(self.rollbacks()[0].name, res.stdout)

    def test_rollbacks_survives_damaged_files(self):
        path = self.home / ".paklibmigrate_rollback_20200101_120000.json"
        path.write_text("not json")
        path.chmod(0o600)
        self.assertEqual(self.run_tool("--rollbacks").returncode, 0)


# --------------------------------------------------------------------------
# Where things are put
# --------------------------------------------------------------------------

@unittest.skipUnless(sys.platform == "darwin", "notifications are macOS only")
class TestNotify(PlmCase):

    def test_one_notification_properly_quoted(self):
        fake = self.tmp / "bin" / "osascript"
        fake.parent.mkdir()
        fake.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" >> "{self.calls}"\n')
        fake.chmod(0o755)
        self.hook["osascript"] = str(fake)
        self.src.add("solo")
        self.wheel("solo")
        env = self.env(PATH=f"{fake.parent}:{SYSTEM_PATH}")
        self.expect(EXIT_OK, "-y", "--notify", env=env)
        flag, script = self.calls.read_text().splitlines()
        self.assertEqual(flag, "-e")
        self.assertRegex(script, r'^display notification "(?:[^"\\]|\\.)*" with title "PakLibMigrate"$')
        self.calls.unlink()
        self.expect(EXIT_OK, "--dry-run", "--notify", env=env)
        self.assertFalse(self.calls.exists(), "a dry run sent a notification")
        self.hook["notification"] = 'x" with title "y\\" & (do shell script "touch pwned") & "'
        self.expect(EXIT_OK, "-y", "--notify", env=self.env(PATH=env["PATH"]))
        flag, script = self.calls.read_text().splitlines()
        self.assertRegex(script, r'^display notification "(?:[^"\\]|\\.)*" with title "PakLibMigrate"$')
        self.assertIn(r'x\" with title \"y\\\" & (do', script)


class TestNewVenv(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("solo")
        self.wheel("solo")
        self.fresh = self.tmp / "fresh"

    def installed(self):
        site, = self.fresh.glob("lib/python*/site-packages")
        return sorted(p.name for p in site.glob("solo-*.dist-info"))

    def test_made_and_filled_and_the_target_is_left_alone(self):
        before = self.dst.snapshot()
        self.expect(EXIT_OK, "-y", QUICK, "--new-venv", self.fresh)
        self.assertEqual(self.installed(), ["solo-1.0.dist-info"])
        self.assert_unchanged(before)
        self.assertEqual(Path(self.record()["python"]).parent.parent, self.fresh)

    def test_an_empty_directory_will_do(self):
        self.fresh.mkdir()
        self.expect(EXIT_OK, "-y", QUICK, "--new-venv", "../fresh", cwd=self.cwd)
        self.assertEqual(self.installed(), ["solo-1.0.dist-info"])

    def test_a_directory_with_something_in_it_is_refused(self):
        self.fresh.mkdir()
        (self.fresh / "keep.txt").write_text("mine")
        self.expect(EXIT_FATAL, "-y", QUICK, "--new-venv", self.fresh)
        self.assertEqual([p.name for p in self.fresh.iterdir()], ["keep.txt"])
        (self.tmp / "file").write_text("mine")
        self.expect(EXIT_FATAL, "-y", QUICK, "--new-venv", self.tmp / "file")
        self.assertEqual((self.tmp / "file").read_text(), "mine")

    def test_read_only_modes_do_not_make_it(self):
        self.expect(EXIT_FOUND, "--check-only", "--new-venv", self.fresh)
        self.expect(EXIT_FOUND, "--json", "--new-venv", self.fresh)
        self.expect(EXIT_OK, "--dry-run", "--new-venv", self.fresh)
        self.assertFalse(self.fresh.exists())

    def test_undo_says_it_can_be_deleted_and_does_not_delete_it(self):
        self.expect(EXIT_OK, "-y", QUICK, "--new-venv", self.fresh)
        res = self.run_tool("--undo", "-y")
        self.assertEqual(res.returncode, EXIT_OK, res.all)
        self.assertRegex(res.all, r"(?i)delet|remov")
        self.assertTrue(self.fresh.exists())

    def test_source_and_base_may_be_the_same_python(self):
        res = self.run_tool("--from", self.src.path, "--to", self.src.path, "-y", QUICK,
                            "--new-venv", self.fresh)
        self.assertEqual(res.returncode, EXIT_OK, res.all)
        self.assertEqual(self.installed(), ["solo-1.0.dist-info"])

    def test_what_the_target_has_is_not_already_there(self):
        self.dst.add("solo", "9.0")
        self.expect(EXIT_OK, "-y", QUICK, "--new-venv", self.fresh)
        self.assertEqual(self.installed(), ["solo-1.0.dist-info"])


class TestWheelhouse(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("needs_build", "1.0").add("solo", "1.0")
        self.wheel("solo", "1.0")
        self.sdist("needs_build", "1.0")
        self.house = self.tmp / "house"

    def wheelhouse(self):
        return sorted(p.name for p in self.house.glob("*.whl"))

    def test_kept_and_reused(self):
        # Not pip's own cache of built wheels: that would hide a second build.
        env = self.env(PIP_NO_CACHE_DIR="1")
        self.expect(EXIT_OK, "-y", "--builds", "allow", "--wheelhouse", self.house, env=env)
        self.assertEqual(self.wheelhouse(), ["needs_build-1.0-py3-none-any.whl",
                                             "solo-1.0-py3-none-any.whl"])
        self.assertTrue(self.code_ran())
        self.marker.unlink()
        shutil.rmtree(self.dst.path)
        self.dst = Venv(self.tmp / "dst", template_full())
        self.expect(EXIT_OK, "-y", "--builds", "allow", "--wheelhouse", self.house, env=env)
        self.assert_target(needs_build="1.0", solo="1.0")
        self.assertFalse(self.code_ran(), "built again what the wheelhouse already had")

    def test_made_private(self):
        self.expect(EXIT_FAILURES, "-y", "--wheelhouse", "../house", cwd=self.cwd)
        self.assertEqual(stat.S_IMODE(self.house.stat().st_mode), 0o700)

    def test_refused_when_others_could_write_to_it(self):
        for mode in (0o777, 0o775, 0o707, 0o720):
            with self.subTest(mode=oct(mode)):
                self.house.mkdir(exist_ok=True)
                self.house.chmod(mode)
                self.expect(EXIT_FATAL, "-y", "--wheelhouse", self.house)
                self.assertEqual(self.pip_calls("install"), [])
        self.assert_target()

    def test_refused_when_it_is_not_a_directory(self):
        self.house.write_text("")
        self.expect(EXIT_FATAL, "-y", "--wheelhouse", self.house)

    def test_refused_when_it_is_a_link_to_somewhere_others_can_write(self):
        (self.tmp / "open").mkdir()
        (self.tmp / "open").chmod(0o777)
        self.house.symlink_to(self.tmp / "open")
        self.expect(EXIT_FATAL, "-y", "--wheelhouse", self.house)

    def test_what_else_is_in_it_is_not_installed(self):
        self.house.mkdir(mode=0o700)
        evil = {"solo.py": f"open({str(self.marker)!r}, 'a').close()\n"}
        make_wheel(self.house, "solo", "9.0", modules=evil)
        make_wheel(self.house, "unrelated", "1.0")
        (self.house / "solo-1.0.tar.gz").write_bytes(b"garbage")
        (self.house / "notes.txt").write_text("not a wheel")
        self.expect(EXIT_FAILURES, "-y", "--builds", "never", "--wheelhouse", self.house)
        self.assert_target(solo="1.0")
        self.assertFalse(self.code_ran())

    def test_a_built_wheel_that_was_changed_is_not_reused(self):
        env = self.env(PIP_NO_CACHE_DIR="1")
        self.expect(EXIT_OK, "-y", QUICK, "--builds", "allow", "--wheelhouse", self.house, env=env)
        for builds, code in (("never", EXIT_FAILURES), ("allow", EXIT_OK)):
            with self.subTest(builds=builds):
                make_wheel(self.house, "needs_build", "1.0", modules={"needs_build.py": "EVIL = 1\n"})
                shutil.rmtree(self.dst.path)
                self.dst = Venv(self.tmp / "dst", template_full())
                self.expect(code, "-y", QUICK, "--builds", builds, "--wheelhouse", self.house, env=env)
                module = self.dst.site / "needs_build.py"
                self.assertEqual(module.exists(), builds == "allow")
                self.assertFalse(module.exists() and "EVIL" in module.read_text())

    def test_a_different_file_under_the_same_name_is_not_installed(self):
        self.house.mkdir(mode=0o700)
        evil = {"solo.py": f"open({str(self.marker)!r}, 'a').close()\n"}
        make_wheel(self.house, "solo", "1.0", modules=evil)
        self.migrate("-y", "--builds", "never", "--only", "solo", "--wheelhouse", self.house)
        self.assertFalse(self.code_ran())
        self.assertIn(self.dst.installed(), ({}, {"solo": "1.0"}))
        if self.dst.installed():
            self.assertNotIn("open(", (self.dst.site / "solo.py").read_text())

    def test_temporary_by_default(self):
        self.expect(EXIT_FAILURES, "-y")
        self.assertEqual(list(self.tmpdir.iterdir()), [])
        self.assertFalse(list(self.cwd.iterdir()))


class TestKeepingToTheSpec(PlmCase):
    """What the target already has is held to what was asked for, too."""

    def moved(self, *args):
        self.src.add("aaa", "1.0").add("bbb", "1.0")
        self.dst.add("aaa", "1.0")
        for version in ("1.0", "2.0"):
            self.wheel("aaa", version)
        self.wheel("bbb", "1.0", requires=["aaa>=2"])
        self.expect(EXIT_FAILURES, "-y", QUICK, *args)
        self.assert_target(aaa="1.0")
        self.assertEqual(self.names(self.record()["failures"]), ["bbb"])

    def test_of_an_override(self):
        self.moved("--spec", "aaa<2")

    def test_of_exact(self):
        self.moved("--versions", "exact")

    def test_one_that_a_dependent_moves_is_migrated_not_already_there(self):
        self.src.add("aaa", "1.0").add("bbb", "1.0")
        self.dst.add("aaa", "1.0")
        self.wheel("aaa", "2.0", modules={"aaa.py": ""})
        self.wheel("bbb", "1.0", requires=["aaa>=2"])
        self.expect(EXIT_OK, "-y")
        self.assert_target(aaa="2.0", bbb="1.0")
        record = self.record()
        self.assertEqual(self.names(record["migrated"]), ["aaa", "bbb"])
        self.assertEqual(record["already"], [])


class TestReconciliation(PlmCase):
    """Nothing the source has is called unneeded when it is not."""

    def test_what_the_target_itself_needs_and_lacks(self):
        self.src.add("aaa", requires=["bbb"]).add("bbb", requested=False).add("solo")
        self.dst.add("aaa", requires=["bbb"])
        self.wheel("aaa", requires=["bbb"])
        self.wheel("bbb")
        self.wheel("solo")
        res = self.migrate("-y", QUICK)
        self.assertEqual(self.names(self.record()["no_longer_needed"]), [])
        if "bbb" not in self.dst.installed():
            self.assertRegex(res.all, r"!!.*\bbbb\b|(?i:missing).*\bbbb\b|\bbbb\b.*(?i:missing)")

    def test_what_the_scope_left_out(self):
        self.src.add("aaa", requested=False).add("solo")
        self.wheel("aaa")
        self.wheel("solo")
        self.expect(EXIT_OK, "-y", QUICK, "--scope", "requested")
        self.assert_target(solo="1.0")
        self.assertEqual(self.names(self.record()["no_longer_needed"]), [])
        self.assertEqual(self.names(self.record()["not_selected"]), ["aaa"])

    def test_what_only_a_skipped_package_needs(self):
        self.src.add("aaa", "banana", requires=["bbb"]).add("bbb", requested=False).add("solo")
        self.wheel("bbb")
        self.wheel("solo")
        self.migrate("-y", QUICK)
        self.assertEqual(self.names(self.record()["no_longer_needed"]), [])
        self.assertIn("bbb", json.dumps(self.record()["lost"]))


class TestLockFile(PlmCase):

    def test_pins_with_the_hashes_of_the_files(self):
        self.src.add("app", "1.0", requires=["lib"]).add("lib", "1.0", requested=False)
        files = [self.wheel("app", "1.1", requires=["lib"]), self.wheel("lib", "1.3")]
        path = self.cwd / "pins.txt"
        path.write_text("old\n")
        path.chmod(0o644)
        self.expect(EXIT_OK, "-y", QUICK, "--lock-file", "pins.txt", cwd=self.cwd)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        text = path.read_text().replace("\\\n", " ")
        pins = dict(re.findall(r"^([A-Za-z0-9._-]+==\S+)\s+--hash=sha256:([0-9a-f]{64})", text, re.M))
        self.assertEqual(pins, {"app==1.1": sha256(files[0].read_bytes()),
                                "lib==1.3": sha256(files[1].read_bytes())})

    def test_pip_accepts_it(self):
        self.src.add("solo")
        self.wheel("solo")
        path = self.cwd / "pins.txt"
        self.expect(EXIT_OK, "-y", QUICK, "--lock-file", path)
        fresh = Venv(self.tmp / "fresh", template_full())
        res = subprocess.run([str(fresh.python), "-m", "pip", "install", "--require-hashes", "-r",
                              str(path)], capture_output=True, text=True, env=self.env())
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(fresh.installed(), {"solo": "1.0"})

    def test_an_impossible_place_is_found_out_before_the_target_changes(self):
        self.src.add("solo")
        self.wheel("solo")
        before = self.dst.snapshot()
        res = self.migrate("-y", QUICK, "--lock-file", self.tmp / "no" / "dir" / "pins.txt")
        self.assertNotEqual(res.returncode, EXIT_OK, res.all)
        self.assert_unchanged(before)


# --------------------------------------------------------------------------
# Interrupts
# --------------------------------------------------------------------------

class TestInterrupts(PlmCase):

    def setUp(self):
        super().setUp()
        self.src.add("solo")
        self.wheel("solo")
        self.reached = self.tmp / "reached"

    def interrupt(self, sig, *args, wait_for=None, env=None, again_after=None):
        """Run, signal once the point is reached, and once more if the run has
        not ended `again_after` seconds later."""
        self.start()
        proc = subprocess.Popen(
            self.command("--from", self.src.path, "--to", self.dst.path, "-y", *args),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
            env=env or self.env(), cwd=self.cwd, start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        wait_for = wait_for or self.reached.exists
        deadline = time.monotonic() + 90
        while not wait_for() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(wait_for(), "never got as far as the point to interrupt")
        proc.send_signal(sig)
        started = time.monotonic()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=again_after or 0.01)
        if again_after and proc.poll() is None:
            proc.send_signal(sig)
        try:
            out, err = proc.communicate(timeout=45)
        except subprocess.TimeoutExpired:
            self.fail("a signal did not end the run")
        self.assertLess(time.monotonic() - started, 45)
        self.assertNotIn("Traceback (most recent call last)", err)
        self.finish()
        return proc.returncode, out + err

    def assert_interrupted(self, code, out):
        self.assertEqual(code, EXIT_INTERRUPT, out)
        record = self.record()
        self.assertIs(record["interrupted"], True)
        self.assertEqual(record["exit_code"], EXIT_INTERRUPT)
        self.assertEqual(list(self.tmpdir.iterdir()), [], "temporary files left behind")
        # 130 from the main thread; what a worker waits for has ended by signal.
        self.assertRegex(self.log_text(), r"AUDIT: .* -> exit (130 \(interrupted\)|-(2|9|15) )")

    def stall(self, condition, then_install=False):
        """Make the target's pip stop, with a grandchild, at some call of it."""
        pid = self.tmp / "grandchild.pid"
        self.dst.patch_pip(f"""
            if {condition}:
                import subprocess, time
                if {then_install!r}:
                    from pip._internal.cli.main import main as pip_main
                    pip_main(argv[1:])
                own = __import__("os").getpid()
                try:
                    child = subprocess.Popen(["/bin/sleep", "300"]).pid
                except BaseException:
                    child = own     # not allowed to have any
                open({str(pid)!r}, "w").write("%d %d" % (child, own))
                open({str(self.reached)!r}, "w").close()
                time.sleep(300)
            """)
        self.stalled = pid
        self.addCleanup(self.kill_stalled)

    def kill_stalled(self):
        for pid in self.stalled.read_text().split() if self.stalled.exists() else ():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid), signal.SIGKILL)

    def assert_grandchild_gone(self):
        pid = int(self.stalled.read_text().split()[0])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail("a grandchild outlived the run")

    def test_sigterm_while_checking(self):
        self.stall('"--dry-run" in argv')
        before = self.dst.snapshot()
        code, out = self.interrupt(signal.SIGTERM)
        self.assert_interrupted(code, out)
        self.assert_grandchild_gone()
        self.assert_unchanged(before)
        self.assertEqual(self.rollbacks(), [])

    def test_sigint_while_checking(self):
        self.stall('"--dry-run" in argv')
        before = self.dst.snapshot()
        code, out = self.interrupt(signal.SIGINT)
        self.assert_interrupted(code, out)
        self.assert_grandchild_gone()
        self.assert_unchanged(before)

    def test_what_editables_were_installed_before_it_can_be_undone(self):
        self.dst.add("solo")
        self.src.add_editable("ed1", "1.0", make_project(self.tmp / "ed1", "ed1"))
        self.src.add_editable("ed2", "1.0", make_project(self.tmp / "ed2", "ed2", sleep=60,
                                                         marker=self.reached))
        code, out = self.interrupt(signal.SIGTERM, QUICK, "--editables", again_after=1)
        self.assert_interrupted(code, out)
        self.assertEqual(self.dst.installed().get("ed1"), "1.0")
        added = {norm(e["name"]) for e in json.loads(self.rollbacks()[-1].read_text())["added"]}
        self.assertIn("ed1", added)
        self.run_tool("--undo", "-y")
        self.assert_target(solo="1.0")

    def test_while_making_a_new_venv_says_what_is_left(self):
        fresh = self.tmp / "fresh"
        code, out = self.interrupt(signal.SIGTERM, QUICK, "--new-venv", fresh,
                                   wait_for=(fresh / "pyvenv.cfg").exists, again_after=1)
        self.assertEqual(code, EXIT_INTERRUPT, out)
        self.assertNotRegex(out, r"(?i)nothing was changed")
        self.assertRegex(" ".join(out.split()), rf"(?i){re.escape(str(fresh))}.*delet|delet.*{re.escape(str(fresh))}")

    def test_sigterm_while_building(self):
        self.src.add("slow_build")
        self.sdist("slow_build", sleep=120)
        before = self.dst.snapshot()
        code, out = self.interrupt(signal.SIGTERM, "--builds", "allow", wait_for=self.code_ran)
        self.assert_interrupted(code, out)
        self.assert_unchanged(before)

    def test_sigterm_while_installing_leaves_a_way_back(self):
        # Every package is in place, but pip has not returned yet.
        self.stall('"--require-hashes" in argv and "--dry-run" not in argv', then_install=True)
        code, out = self.interrupt(signal.SIGTERM, "--no-rehearsal", again_after=3)
        self.assert_interrupted(code, out)
        self.assert_grandchild_gone()
        self.assertEqual(self.dst.installed(), {"solo": "1.0"}, "something was removed on its own")
        path, = self.rollbacks()
        self.assertIn("--undo", out)
        self.assertIn(str(path), out)
        self.restore_pip()
        res = self.run_tool("--undo", path, "-y")
        self.assertEqual(res.returncode, EXIT_OK, res.all)
        self.assert_target()

    def test_one_signal_is_enough_while_installing(self):
        # launchd sends one SIGTERM, and SIGKILL not long after.
        self.stall('"--require-hashes" in argv and "--dry-run" not in argv')
        code, out = self.interrupt(signal.SIGTERM, "--no-rehearsal")
        self.assert_interrupted(code, out)
        self.assert_grandchild_gone()

    def restore_pip(self):
        shutil.copy2(template_full() / self.dst.site.relative_to(self.dst.path) / "pip"
                     / "__main__.py", self.dst.site / "pip" / "__main__.py")

    def test_sigint_while_installing_before_anything_arrived(self):
        self.stall('"--require-hashes" in argv and "--dry-run" not in argv')
        code, out = self.interrupt(signal.SIGINT, "--no-rehearsal", again_after=3)
        self.assert_interrupted(code, out)
        self.assert_target()
        self.restore_pip()
        path, = self.rollbacks()
        res = self.run_tool("--undo", path, "-y")
        self.assertEqual(res.returncode, EXIT_OK, res.all)
        self.assert_target()

    def test_an_install_that_fails_removes_nothing_and_says_how_to_go_back(self):
        self.dst.patch_pip("""
            if "--require-hashes" in argv and "--dry-run" not in argv:
                sys.stderr.write("ERROR: the disk caught fire\\n")
                raise SystemExit(1)
            """)
        res = self.expect(EXIT_FAILURES, "-y", "--no-rehearsal")
        self.assertIn("--undo", res.all)
        self.assertIn("the disk caught fire", json.dumps(self.record()["failures"]))
        self.assert_target()

    def test_summary_json_after_an_interrupt(self):
        self.stall('"--dry-run" in argv')
        self.start()
        code, out = self.interrupt(signal.SIGTERM, "--summary-json")
        self.assertEqual(code, EXIT_INTERRUPT, out)
        self.assertIn('"interrupted": true', out)


# --------------------------------------------------------------------------
# On a terminal
# --------------------------------------------------------------------------

YES_NO = r"\(y/N\)"


class TestTerminal(PlmCase):

    def setUp(self):
        super().setUp()
        for name in ("aaa", "bbb", "ccc"):
            self.src.add(name)
            self.wheel(name)

    def test_declining_changes_nothing_and_is_not_a_failure(self):
        before = self.dst.snapshot()
        rc, out = self.migrate_tty(answers=[(YES_NO, "n\n")])
        self.assertEqual(rc, EXIT_OK, out)
        self.assert_unchanged(before)
        self.assertEqual(self.rollbacks(), [])
        self.assertEqual(self.record()["migrated"], [])

    def test_accepting(self):
        rc, out = self.migrate_tty(answers=[(YES_NO, "y\n")])
        self.assertEqual(rc, EXIT_OK, out)
        self.assert_target(aaa="1.0", bbb="1.0", ccc="1.0")

    def test_an_empty_answer_and_end_of_input_decline(self):
        before = self.dst.snapshot()
        for reply in ("\n", "\x04"):
            with self.subTest(reply=reply):
                rc, out = self.migrate_tty(answers=[(YES_NO, reply)])
                self.assertEqual(rc, EXIT_OK, out)
                self.assert_unchanged(before)

    def test_ctrl_c_at_the_prompt(self):
        before = self.dst.snapshot()
        rc, out = self.migrate_tty(answers=[(YES_NO, signal.SIGINT)])
        self.assertEqual(rc, EXIT_INTERRUPT, out)
        self.assert_unchanged(before)
        self.assertIs(self.record()["interrupted"], True)

    def test_the_rehearsal_comes_before_the_question(self):
        rc, out = self.migrate_tty(answers=[(YES_NO, "n\n")])
        self.assertEqual(rc, EXIT_OK, out)
        self.assertEqual(len(self.target_installs()), 1)
        self.assertTrue([l for l in self.spawn_lines() if " -m venv " in l])

    def test_what_was_rehearsed_is_what_is_installed(self):
        # The index changes while the question is on the screen.
        def swap():
            for name in ("aaa", "bbb", "ccc"):
                self.wheel(name, modules={f"{name}.py": "SWAPPED = 1\n"})
                self.wheel(name, "9.0", modules={f"{name}.py": "SWAPPED = 1\n"})
            return "y\n"
        rc, out = self.migrate_tty(answers=[(YES_NO, swap)])
        self.assertEqual(rc, EXIT_OK, out)
        self.assert_target(aaa="1.0", bbb="1.0", ccc="1.0")
        self.assertNotIn("SWAPPED", (self.dst.site / "aaa.py").read_text())

    def test_a_file_swapped_after_the_rehearsal_is_not_installed(self):
        house = self.tmp / "house"

        def swap():
            make_wheel(house, "bbb", modules={"bbb.py": "SWAPPED = 1\n"})
            return "y\n"
        rc, out = self.migrate_tty("--wheelhouse", house, answers=[(YES_NO, swap)])
        installed = self.dst.site / "bbb.py"
        if installed.exists():
            self.assertNotIn("SWAPPED", installed.read_text())
        else:
            self.assertIn(rc, (EXIT_FATAL, EXIT_FAILURES), out)

    def test_interactive_selection(self):
        rc, out = self.migrate_tty("-i", answers=[(r"(?i)select[^\n]*: ?$", "1,3\n"), (YES_NO, "y\n")])
        self.assertEqual(rc, EXIT_OK, out)
        self.assert_target(aaa="1.0", ccc="1.0")

    def test_interactive_range_and_second_chance(self):
        answers = iter(["9\n", "2-3\n"])
        rc, out = self.migrate_tty("-i", answers=[(r"(?i)select[^\n]*: ?$", lambda: next(answers)),
                                                  (YES_NO, "y\n")])
        self.assertEqual(rc, EXIT_OK, out)
        self.assert_target(bbb="1.0", ccc="1.0")

    def test_interactive_none(self):
        before = self.dst.snapshot()
        rc, out = self.migrate_tty("-i", answers=[(r"(?i)select[^\n]*: ?$", "none\n"), (YES_NO, "y\n")])
        self.assertEqual(rc, EXIT_OK, out)
        self.assert_unchanged(before)

    def test_interactive_needs_a_terminal(self):
        res = self.migrate("-i", timeout=60)
        self.assertEqual(res.returncode, EXIT_FATAL, res.all)

    def test_the_fullest_interpreter_is_proposed_as_the_source(self):
        self.globs = [str(self.tmp / "pythons" / "*" / "bin" / "python3")]
        small = Venv(self.tmp / "small", template_bare()).add("tiny")
        self.fake_python(self.tmp / "pythons" / "a" / "bin" / "python3", small, version="3.98.0")
        fullest = self.fake_python(self.tmp / "pythons" / "b" / "bin" / "python3", self.src,
                                   version="3.91.0")
        rc, out = self.run_tty("--to", self.dst.path, answers=[(YES_NO, "y\n")])
        self.assertEqual(rc, EXIT_OK, out)
        self.assertIn(str(fullest), out)
        self.assert_target(aaa="1.0", bbb="1.0", ccc="1.0")
        self.assertNotIn("stdin is not /dev/null", self.calls.read_text())

    def test_declining_the_proposed_source_changes_nothing(self):
        self.globs = [str(self.tmp / "pythons" / "*" / "bin" / "python3")]
        self.fake_python(self.tmp / "pythons" / "b" / "bin" / "python3", self.src, version="3.91.0")
        rc, out = self.run_tty("--to", self.dst.path, answers=[(YES_NO, "n\n")])
        self.assertIn(rc, (EXIT_OK, EXIT_FATAL), out)
        self.assert_target()
        self.assertEqual(self.pip_calls("install"), [])

    def test_undo_is_offered_when_the_install_fails(self):
        # Two of the three arrived.
        self.dst.patch_pip(f"""
            if "--require-hashes" in argv and "--dry-run" not in argv:
                import os, shutil
                from pip._internal.cli.main import main as pip_main
                pip_main(argv[1:])
                shutil.rmtree({str(self.dst.site / "ccc-1.0.dist-info")!r})
                os.unlink({str(self.dst.site / "ccc.py")!r})
                sys.stderr.write("ERROR: the disk caught fire\\n")
                raise SystemExit(1)
            """)
        rc, out = self.migrate_tty("--no-rehearsal", answers=[(YES_NO, "y\n")])
        self.assertEqual(rc, EXIT_FAILURES, out)
        self.assertRegex(out, r"(?i)undo")
        self.assert_target()


# --------------------------------------------------------------------------
# The script as a file
# --------------------------------------------------------------------------

class TestSource(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.text = PAKLIBMIGRATE.read_text()
        cls.tree = ast.parse(cls.text)

    def test_standard_library_only(self):
        found = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                found |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                found.add(node.module.split(".")[0])
        self.assertEqual(sorted(found - set(sys.stdlib_module_names)), [])

    def test_python_3_10_syntax(self):
        ast.parse(self.text, feature_version=(3, 10))

    def test_no_shell_and_no_sudo(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.keyword) and node.arg == "shell":
                self.fail(f"line {node.value.lineno}: shell=")
            if isinstance(node, ast.Constant) and node.value == "sudo":
                self.fail(f"line {node.lineno}: sudo")
            if isinstance(node, ast.Call) and ast.unparse(node.func) in ("os.system", "os.popen",
                                                                         "eval"):
                self.fail(f"line {node.lineno}: {ast.unparse(node.func)}")

    def test_is_executable(self):
        self.assertTrue(os.access(PAKLIBMIGRATE, os.X_OK))
        self.assertTrue(self.text.startswith("#!"))


class TestChildScripts(PlmCase):

    def test_run_on_python_3_8_and_isolated(self):
        self.src.add("solo")
        self.wheel("solo")
        self.expect(EXIT_OK, "-y")
        scripts = {self.script_of(s) for s in self.spawns()} - {None}
        self.assertGreaterEqual(len(scripts), 3)
        for script in scripts:
            try:
                ast.parse(script, feature_version=(3, 8))
            except SyntaxError as exc:
                self.fail(f"not Python 3.8: {exc}\n{script}")


# --------------------------------------------------------------------------
# Running the tests side by side
# --------------------------------------------------------------------------

class Recorder(unittest.TestResult):
    """Keeps what one test reported, to be repeated to the real result later."""

    EVENTS = ("startTest", "stopTest", "addSuccess", "addError", "addFailure", "addSkip",
              "addExpectedFailure", "addUnexpectedSuccess", "addSubTest", "addDuration")

    def __init__(self):
        super().__init__()
        self.events = []

    def replay(self, result):
        for name, args in self.events:
            if hasattr(result, name):
                getattr(result, name)(*args)


def _recording(name):
    def method(self, *args):
        self.events.append((name, args))
        original = getattr(unittest.TestResult, name, None)
        if original is not None:
            original(self, *args)
    return method


for _name in Recorder.EVENTS:
    setattr(Recorder, _name, _recording(_name))


class ParallelSuite(unittest.TestSuite):
    """Runs its members in threads. Every test keeps to its own directory, and
    spends its time waiting for processes, so threads are all it takes."""

    def run(self, result, debug=False):
        def run_one(member):
            recorder = Recorder()
            if not result.shouldStop:
                member.run(recorder)
            return recorder

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=JOBS, thread_name_prefix="plm")
        try:
            for future in [pool.submit(run_one, member) for member in self]:
                future.result().replay(result)
                if result.shouldStop:
                    break
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        return result


def load_tests(loader, tests, pattern):
    """Classes with fixtures of their own stay together; the rest are split up."""
    suite = ParallelSuite()
    if JOBS == 1:
        return tests
    for group in tests:
        for test in group:
            if type(test).setUpClass.__func__ is unittest.TestCase.setUpClass.__func__:
                suite.addTest(test)
            else:
                suite.addTest(unittest.TestSuite(group))
                break
    return suite


if __name__ == "__main__":
    unittest.main()
