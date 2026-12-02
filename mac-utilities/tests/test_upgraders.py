#!/usr/bin/env python3
"""
Black-box tests for brewmaster.py and PakMan.py.

Each test runs the real script in a subprocess against a throwaway $HOME and a
fake `brew`, `uv`, `pip` or Python, so nothing on the machine is queried or
upgraded.

    python3 -m unittest discover -s mac-utilities/tests -v
"""

from __future__ import annotations

import ast
import json
import os
import pty
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BREWMASTER = ROOT / "brewmaster.py"
PAKMAN = ROOT / "PakMan.py"
SYSTEM_PATH = "/usr/bin:/bin"


def formula(name, old="1.0", new="2.0", **extra):
    return {"name": name, "installed_versions": [old], "current_version": new, **extra}


def cask(name, old="1.0", new="2.0"):
    return {"name": name, "installed_versions": old, "current_version": new}


def jsonl(path):
    """The records in a JSONL file, or [] when there is no file."""
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Sandbox(unittest.TestCase):
    """A temporary $HOME plus a bin directory for fake executables."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="upgraders_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.bin = self.tmp / "bin"
        self.home.mkdir()
        self.bin.mkdir()
        self.calls = self.tmp / "calls.log"

    def script(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + textwrap.dedent(body))
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return path

    def env(self, **extra):
        env = {"HOME": str(self.home), "PATH": f"{self.bin}:{SYSTEM_PATH}",
               "CALLS": str(self.calls), "TERM": "dumb", "LANG": "en_US.UTF-8"}
        env.update(extra)
        return env

    def called(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def log_text(self, name):
        return (self.home / name).read_text()


class BrewCase(Sandbox):

    def fake_brew(self, formulae=(), casks=(), pinned=(), upgrade="", fetch="", extra=""):
        """A brew that answers queries from canned data. `upgrade` and `fetch`
        are shell snippets run for those subcommands."""
        data = self.tmp / "outdated.json"
        data.write_text(json.dumps({"formulae": list(formulae), "casks": list(casks)}))
        self.script("brew", f"""\
            echo "$*" >> "$CALLS"
            case "$1" in
              --repository|--prefix) echo "{self.tmp}";;
              outdated) cat "{data}";;
              list) printf '%s\\n' {' '.join(pinned) if pinned else "''"};;
              upgrade) {upgrade or ':'};;
              fetch) {fetch or ':'};;
              cleanup) :;;
              update) :;;
              {extra}
            esac
            """)

    def brew(self, *args, env=None, **kwargs):
        return subprocess.run(
            [sys.executable, str(BREWMASTER), "--ascii", "--no-update", *args],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env=env or self.env(), timeout=60, **kwargs,
        )


class TestBrewSelection(BrewCase):

    def test_pinned_formula_does_not_hide_same_named_cask(self):
        self.fake_brew(formulae=[formula("docker")], casks=[cask("docker")], pinned=["docker"])
        res = self.brew("-y", "--no-prefetch", "--no-cleanup")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        upgrades = [c for c in self.called() if c.startswith("upgrade")]
        self.assertEqual(upgrades, ["upgrade --cask --greedy docker"])

    def test_formula_upgrade_is_explicit_about_kind(self):
        self.fake_brew(formulae=[formula("docker")], casks=[cask("docker")])
        res = self.brew("-y", "--no-prefetch", "--no-cleanup")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("upgrade --formula docker", self.called())
        self.assertIn("upgrade --cask --greedy docker", self.called())

    def test_same_named_formula_and_cask_are_both_prefetched(self):
        self.fake_brew(formulae=[formula("docker")], casks=[cask("docker")])
        self.brew("-y", "--no-cleanup")
        self.assertIn("fetch --formula docker", self.called())
        self.assertIn("fetch --cask docker", self.called())

    def test_tapped_formula_is_matched_by_short_name(self):
        self.fake_brew(formulae=[formula("acme/tap/foo"), formula("acme/tap/bar")],
                       pinned=["bar"])
        res = self.brew("-y", "--no-prefetch", "--no-cleanup", "--skip", "foo")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual([c for c in self.called() if c.startswith("upgrade")], [])

    def test_pinned_field_in_outdated_json_is_honoured_without_list_pinned(self):
        self.fake_brew(formulae=[formula("foo", pinned=True)])
        self.brew("-y", "--no-prefetch", "--no-cleanup")
        self.assertEqual([c for c in self.called() if c.startswith("upgrade")], [])

    def test_option_like_package_name_never_reaches_brew(self):
        self.fake_brew(formulae=[formula("--force"), formula("evil\n"), formula("good")])
        res = self.brew("-y", "--no-prefetch", "--no-cleanup")
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        upgrades = [c for c in self.called() if c.startswith("upgrade")]
        self.assertEqual(upgrades, ["upgrade --formula good"])

    def test_cli_only_overrides_config_skip(self):
        (self.home / ".brewmasterrc.json").write_text(json.dumps({"skip": ["foo"]}))
        self.fake_brew(formulae=[formula("foo")])
        self.brew("-y", "--no-prefetch", "--no-cleanup", "--only", "foo")
        self.assertIn("upgrade --formula foo", self.called())

    def test_bad_color_in_config_is_rejected_not_silently_ignored(self):
        (self.home / ".brewmasterrc.json").write_text(json.dumps({"color": "purple"}))
        self.fake_brew()
        res = self.brew("--check-only")
        self.assertIn("color", res.stdout + res.stderr)
        self.assertEqual(res.returncode, 0)

    def test_non_utf8_config_warns_instead_of_crashing(self):
        (self.home / ".brewmasterrc.json").write_bytes(b"\xff\xfe{")
        self.fake_brew()
        res = self.brew("--check-only")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("Traceback", res.stderr)


class TestBrewCheckOnly(BrewCase):

    def test_exit_3_and_json_list_outdated(self):
        self.fake_brew(formulae=[formula("foo")], casks=[cask("bar")])
        res = self.brew("--check-only", "--json")
        self.assertEqual(res.returncode, 3, res.stderr)
        record = json.loads(res.stdout)
        self.assertEqual([p["name"] for p in record["outdated"]], ["foo", "bar"])
        self.assertEqual(record["exit_code"], 3)
        self.assertEqual(record["upgraded"], [])

    def test_does_not_take_a_backup(self):
        self.fake_brew(formulae=[formula("foo")])
        res = self.brew("--check-only", "--backup")
        self.assertEqual(res.returncode, 3)
        self.assertFalse([c for c in self.called() if c.startswith("bundle")])
        self.assertEqual(list(self.home.glob(".brewmaster_backup_*")), [])

    def test_backup_is_not_rotated_when_nothing_is_outdated(self):
        self.fake_brew()
        self.brew("-y", "--backup")
        self.assertFalse([c for c in self.called() if c.startswith("bundle")])

    def test_quiet_still_reports_a_fatal_query_failure(self):
        self.script("brew", """\
            case "$1" in
              outdated) echo "Error: boom" >&2; exit 1;;
              --repository|--prefix) echo /tmp;;
            esac
            """)
        res = self.brew("--check-only", "-q")
        self.assertEqual(res.returncode, 1)
        self.assertIn("boom", res.stdout + res.stderr)


class TestBrewFailures(BrewCase):

    def test_reported_error_is_the_error_not_a_leading_warning(self):
        self.fake_brew(formulae=[formula("foo")], upgrade="""
            echo "Warning: something unrelated" >&2
            echo "Error: the real reason" >&2
            exit 1""")
        res = self.brew("-y", "--no-prefetch", "--no-cleanup", "--retries", "1", "--json")
        self.assertEqual(res.returncode, 2)
        self.assertIn("the real reason", res.stderr)

    def test_verbose_keeps_failure_reason_and_stdout_stays_parseable(self):
        self.fake_brew(formulae=[formula("foo")], upgrade="""
            echo "==> raw brew chatter"
            echo "Error: no available formula foo" >&2
            exit 1""")
        res = self.brew("-y", "-v", "--no-prefetch", "--no-cleanup", "--retries", "3", "--json")
        self.assertEqual(res.returncode, 2)
        record = json.loads(res.stdout)
        self.assertIn("no available formula", record["failures"][0]["error"])
        self.assertIn("raw brew chatter", res.stderr)
        # Recognised as permanent, so it was not retried.
        self.assertEqual(len([c for c in self.called() if c.startswith("upgrade")]), 1)

    def test_non_utf8_output_does_not_crash_the_run(self):
        self.fake_brew(formulae=[formula("foo")], upgrade=r"""printf 'caf\xe9\n'; exit 0""")
        res = self.brew("-y", "--no-prefetch", "--no-cleanup")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("Traceback", res.stderr)

    def test_long_error_survives_a_non_tty(self):
        reason = "x" * 300 + "END"
        self.fake_brew(formulae=[formula("foo")],
                       upgrade=f'echo "Error: {reason}" >&2; exit 1')
        res = self.brew("-y", "--no-prefetch", "--no-cleanup", "--retries", "1")
        self.assertIn("END", res.stdout)

    def test_timeout_kills_grandchildren(self):
        marker = self.tmp / "survivor"
        self.fake_brew(formulae=[formula("foo")], upgrade=f"""
            (sleep 3; touch "{marker}") &
            wait""")
        res = self.brew("-y", "--no-prefetch", "--no-cleanup", "--retries", "1", "--timeout", "1")
        self.assertEqual(res.returncode, 2)
        self.assertIn("timed out", res.stdout)
        time.sleep(3.5)
        self.assertFalse(marker.exists(), "a timed-out upgrade left a live grandchild")

    def test_background_daemon_holding_the_pipe_does_not_hang_the_run(self):
        self.fake_brew(formulae=[formula("foo")], upgrade="sleep 40 & exit 0")
        started = time.monotonic()
        res = self.brew("-y", "--no-prefetch", "--no-cleanup")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(time.monotonic() - started, 20)


class TestBrewDryRun(BrewCase):

    def test_does_not_claim_upgrades_in_the_log_or_record(self):
        self.fake_brew(formulae=[formula("foo")])
        res = self.brew("--dry-run", "--json", "--no-cleanup")
        self.assertEqual(res.returncode, 0, res.stderr)
        record = json.loads(res.stdout)
        self.assertTrue(record["dry_run"])
        self.assertNotIn("Upgraded formula", self.log_text(".brewmaster.log"))
        self.assertFalse([c for c in self.called() if c.startswith("upgrade")])


class TestBrewDiscovery(BrewCase):

    def test_symlinked_brew_in_a_known_location_is_not_flagged(self):
        # Intel installs: /usr/local/bin/brew -> ../Homebrew/bin/brew
        self.fake_brew()
        res = self.brew("--check-only")
        self.assertIn("Unusual brew location", res.stdout)  # the control: a fake path warns
        code = (
            "import sys, importlib.util as u;"
            f"s = u.spec_from_file_location('bm', {str(BREWMASTER)!r});"
            "m = u.module_from_spec(s); sys.modules['bm'] = m; s.loader.exec_module(m);"
            f"real = {str(self.bin / 'brew')!r};"
            f"link = {str(self.tmp / 'link_brew')!r};"
            "import os; os.symlink(real, link);"
            "m.KNOWN_BREW_PATHS = (link,);"
            "m.shutil.which = lambda n: link;"
            "print(m.resolve_brew(m.UI()))"
        )
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             env=self.env()).stdout
        self.assertIn("''", out, out)

    def test_known_location_is_used_when_brew_is_not_on_path(self):
        # cron and launchd start with a PATH that has no Homebrew directory.
        real = self.fake_brew() or self.bin / "brew"
        code = (
            "import sys, importlib.util as u;"
            f"s = u.spec_from_file_location('bm', {str(BREWMASTER)!r});"
            "m = u.module_from_spec(s); sys.modules['bm'] = m; s.loader.exec_module(m);"
            f"m.KNOWN_BREW_PATHS = ({str(real)!r},);"
            "print(m.resolve_brew(m.UI()))"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             env=self.env(PATH=SYSTEM_PATH))
        self.assertIn(str(real), res.stdout, res.stdout + res.stderr)


class TestBrewSignals(BrewCase):

    def _interrupt(self, sig, *args, upgrade="", fetch=""):
        pid_file = self.tmp / "child.pid"
        self.fake_brew(formulae=[formula("foo")],
                       upgrade=upgrade or f'echo $$ > "{pid_file}"; sleep 60 & wait',
                       fetch=fetch)
        proc = subprocess.Popen(
            [sys.executable, str(BREWMASTER), "--ascii", "--no-update", "-y", *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            stdin=subprocess.DEVNULL, env=self.env(),
        )
        deadline = time.monotonic() + 15
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(pid_file.exists(), "fake brew never started")
        child = int(pid_file.read_text().strip())
        proc.send_signal(sig)
        started = time.monotonic()
        out, err = proc.communicate(timeout=30)
        return proc.returncode, time.monotonic() - started, child, out, err

    def _assert_gone(self, pid):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail(f"child {pid} outlived the run")

    def test_sigterm_exits_130_and_stops_the_child(self):
        rc, took, child, _, err = self._interrupt(signal.SIGTERM, "--no-prefetch")
        self.assertEqual(rc, 130, err)
        self.assertLess(took, 15)
        self._assert_gone(child)

    def test_sigint_exits_130_and_stops_the_child(self):
        rc, _, child, _, err = self._interrupt(signal.SIGINT, "--no-prefetch")
        self.assertEqual(rc, 130, err)
        self._assert_gone(child)

    def test_sigterm_does_not_wait_for_inflight_prefetch(self):
        rc, took, child, _, err = self._interrupt(
            signal.SIGTERM,
            upgrade=":",
            fetch=f'echo $$ > "{self.tmp / "child.pid"}"; sleep 60 & wait',
        )
        self.assertEqual(rc, 130, err)
        self.assertLess(took, 15, "exit blocked on a running prefetch")
        self._assert_gone(child)

    def test_interrupt_is_audited(self):
        self._interrupt(signal.SIGTERM, "--no-prefetch")
        self.assertRegex(self.log_text(".brewmaster.log"),
                         r"AUDIT: .*upgrade --formula foo -> exit 130 \(interrupted\)")


class TestBrewLockAndFiles(BrewCase):

    def test_refused_run_does_not_erase_the_holders_pid(self):
        self.fake_brew(formulae=[formula("foo")], upgrade="sleep 4")
        first = subprocess.Popen(
            [sys.executable, str(BREWMASTER), "--ascii", "--no-update", "-y",
             "--no-prefetch", "--no-cleanup"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, env=self.env(),
        )
        self.addCleanup(first.wait)
        lock = self.home / ".brewmaster.lock"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if lock.exists() and lock.read_text().strip():
                break
            time.sleep(0.05)
        res = self.brew("-y")
        self.assertEqual(res.returncode, 1)
        self.assertEqual(lock.read_text().strip(), str(first.pid))
        self.assertIn(str(first.pid), res.stdout + res.stderr)

    def test_private_files_are_0600(self):
        self.fake_brew(formulae=[formula("foo")], extra='bundle) echo \'brew "foo"\';;')
        res = self.brew("-y", "--backup", "--log-json", "--no-prefetch", "--no-cleanup")
        self.assertEqual(res.returncode, 0, res.stderr)
        paths = [self.home / ".brewmaster.log", self.home / ".brewmaster_history.jsonl",
                 self.home / ".brewmaster.lock", *self.home.glob(".brewmaster_backup_*")]
        self.assertEqual(len(paths), 4)
        for path in paths:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)

    def test_history_survives_corrupt_records(self):
        (self.home / ".brewmaster_history.jsonl").write_bytes(
            b'\xff\xfe\n{"exit_code": "bad", "elapsed_secs": "x", "upgraded": 3}\n')
        self.fake_brew()
        res = self.brew("--history")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("Traceback", res.stderr)

    def test_closed_stdout_does_not_abort_the_upgrade_or_hide_the_exit_code(self):
        self.fake_brew(formulae=[formula(f"p{i}") for i in range(5)])
        cmd = (f'"{sys.executable}" "{BREWMASTER}" --ascii --no-update --check-only | true; '
               'echo "rc=${PIPESTATUS[0]}"')
        res = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=self.env())
        self.assertIn("rc=3", res.stdout, res.stderr)


class TestBrewHistoryDefault(BrewCase):
    """History is recorded unless --no-log-json or "log_json": false says not
    to; --dry-run never records."""

    def setUp(self):
        super().setUp()
        self.history = self.home / ".brewmaster_history.jsonl"
        self.config = self.home / ".brewmasterrc.json"

    def test_plain_run_records_one_private_entry_with_its_exit_code(self):
        self.fake_brew(formulae=[formula("foo")])
        res = self.brew("--check-only")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        records = jsonl(self.history)
        self.assertEqual(len(records), 1, "a run without --log-json recorded no history")
        self.assertEqual(stat.S_IMODE(self.history.stat().st_mode), 0o600)
        self.assertEqual(records[0]["exit_code"], res.returncode)

    def test_no_log_json_records_nothing(self):
        self.fake_brew(formulae=[formula("foo")])
        res = self.brew("--check-only", "--no-log-json")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertFalse(self.history.exists())

    def test_config_log_json_false_records_nothing(self):
        self.config.write_text(json.dumps({"log_json": False}))
        self.fake_brew(formulae=[formula("foo")])
        res = self.brew("--check-only")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertFalse(self.history.exists())

    def test_cli_log_json_overrides_config_false(self):
        self.config.write_text(json.dumps({"log_json": False}))
        self.fake_brew(formulae=[formula("foo")])
        res = self.brew("--check-only", "--log-json")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertEqual(len(jsonl(self.history)), 1)

    def test_dry_run_never_records(self):
        self.fake_brew(formulae=[formula("foo")])
        for extra in ([], ["--log-json"]):
            res = self.brew("--dry-run", "--no-cleanup", *extra)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(self.history.exists())

    def test_runs_append_rather_than_overwrite(self):
        self.fake_brew()
        self.brew("-y", "--no-prefetch", "--no-cleanup")
        self.fake_brew(formulae=[formula("foo")])
        self.brew("--check-only")
        self.assertEqual([r["exit_code"] for r in jsonl(self.history)], [0, 3])

    def test_empty_history_no_longer_says_to_add_log_json(self):
        self.fake_brew()
        res = self.brew("--history")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("add --log-json", res.stdout + res.stderr)
        self.assertIn("--no-log-json", res.stdout + res.stderr)
        self.assertFalse(self.history.exists(), "--history recorded itself as a run")

    def test_help_documents_no_log_json(self):
        res = self.brew("--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--no-log-json", res.stdout)


# The interpreter the suite runs on is the one PakMan takes itself to be running on.
CURRENT = "Python %d.%d" % sys.version_info[:2]

# Runs a probe's `-I -c SCRIPT` for real, after dressing this interpreter up as
# the one described in a JSON file. What a probe prints is never guessed at.
PROBE_STAGE = """\
import collections, importlib.metadata, importlib.util, json, os, platform, site, sys, sysconfig
with open(sys.argv[1]) as fh:
    fake = json.load(fh)
script = sys.argv[2]
sys.argv = ["-c"]
sys.path.append(fake["site"])
if fake["version"]:
    info = collections.namedtuple("version_info", "major minor micro releaselevel serial")
    sys.version_info = info(*map(int, fake["version"].split(".")), "final", 0)
    sys.version = fake["version"] + sys.version[sys.version.index(" "):]
sys.base_prefix = sys.base_exec_prefix = fake["prefix"]
sys.prefix = sys.exec_prefix = fake["prefix"] + ("/venv" if fake["venv"] else "")
real_path = sysconfig.get_path
sysconfig.get_path = lambda name, *a, **k: (
    fake["stdlib"] if name in ("stdlib", "platstdlib") else real_path(name, *a, **k))
site.getusersitepackages = lambda: fake["user_site"]
site.USER_SITE = fake["user_site"]
exec(compile(script, "<string>", "exec"), {"__name__": "__main__"})
"""


class PakCase(Sandbox):
    """PakMan shells out to sys.executable, so pointing that at a shell script
    answering `-m pip ...` lets tests script pip's behaviour. The real PakMan.py
    still runs, on the real interpreter, with sys.executable overridden.

    `self.globs` is the only place PakMan may look for other interpreters; it
    starts empty, so the Pythons on this machine are never found or run."""

    def setUp(self):
        super().setUp()
        self.globs = []
        self.probes = self.tmp / "probes.log"
        self.probe_script = self.tmp / "probe_script.py"
        self.stage = self.tmp / "probe_stage.py"
        self.stage.write_text(PROBE_STAGE)
        self.history = self.home / ".pakman_history.jsonl"
        self.config = self.home / ".pakmanrc.json"

    def dists(self, directory, packages):
        """Fill a site-packages directory with `packages`: names, or how many."""
        names = [f"dist{i}" for i in range(packages)] if isinstance(packages, int) else packages
        directory.mkdir(parents=True, exist_ok=True)
        for name in names:
            info = directory / f"{name}-1.0.dist-info"
            info.mkdir(exist_ok=True)
            (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n")

    def fake_python(self, path, *, outdated=(), install="", check="", listing=None,
                    version="", packages=0, user_packages=(), pip=True, pip_audit=False,
                    managed=False, venv=False, named=True):
        """An interpreter at `path`: pip answers from canned data, probes run on
        a made-up version, prefix and site-packages. `named` logs the path it
        was called by along with its arguments."""
        state = self.tmp / "state" / str(path.relative_to(self.tmp)).replace("/", "_")
        site, stdlib, user_site = state / "site", state / "stdlib", state / "user"
        for directory in (path.parent, site, stdlib):
            directory.mkdir(parents=True, exist_ok=True)
        self.dists(site, packages)
        if user_packages:
            self.dists(user_site, user_packages)
        for module, wanted in (("pip", pip), ("pip_audit", pip_audit)):
            if wanted:
                (site / module).mkdir(exist_ok=True)
                (site / module / "__init__.py").touch()
        if managed:
            (stdlib / "EXTERNALLY-MANAGED").write_text("[externally-managed]\n")
        (state / "fake.json").write_text(json.dumps({
            "version": version, "venv": venv, "prefix": str(state), "site": str(site),
            "stdlib": str(stdlib), "user_site": str(user_site)}))
        (state / "outdated.json").write_text(json.dumps(list(outdated)))
        (state / "listing.json").write_text(
            listing if isinstance(listing, str) else json.dumps(list(listing or ())))
        log = 'echo "$0 $*" >> "$CALLS"; shift 2' if named else 'shift 2; echo "$*" >> "$CALLS"'
        path.write_text("#!/bin/bash\n" + textwrap.dedent(f"""\
            if [ "$1" = -I ]; then
              echo "$0" >> "{self.probes}"
              printf '%s' "$3" > "{self.probe_script}"
              exec "{sys.executable}" -I -S "{self.stage}" "{state}/fake.json" "$3"
            fi
            [ "$2" = pip_audit ] && {{ echo "$0 $*" >> "$CALLS"; exit 0; }}
            {log}  # -m pip
            case "$1" in
              list)
                case "$*" in
                  *--outdated*) cat "{state}/outdated.json";;
                  *) cat "{state}/listing.json";;
                esac;;
              install) {install or ':'};;
              check) {check or ':'};;
              download) :;;
              freeze) echo "foo==2.0";;
            esac
            """))
        path.chmod(0o755)
        self.site = site
        return path

    def fake_pip(self, outdated=(), **kwargs):
        """The interpreter PakMan is running on."""
        self.pip_script = self.fake_python(self.bin / "fakepython", outdated=outdated,
                                           named=False, **kwargs)
        self.pip_site = self.site

    def interp(self, version, packages=0, *, name="", **kwargs):
        """Another interpreter, where discovery will find it. Returns its path.
        Use versions no real Python has, so none can match the suite's own."""
        root = self.tmp / "pythons"
        self.globs = [str(root / "*" / "bin" / "python3")]
        return str(self.fake_python(root / (name or version) / "bin" / "python3",
                                    version=version if version.count(".") == 2 else f"{version}.0",
                                    packages=packages, **kwargs))

    def fake_uv(self, outdated=(), listing=(), *, list_rc=0):
        data, names = self.tmp / "uv_outdated.json", self.tmp / "uv_listing.json"
        data.write_text(json.dumps(list(outdated)))
        names.write_text(listing if isinstance(listing, str) else json.dumps(list(listing)))
        self.script("uv", f"""\
            echo "uv $*" >> "$CALLS"
            case "$2 $*" in
              list*--outdated*) cat "{data}";;
              list*) cat "{names}"; exit {list_rc};;
            esac
            """)

    def boot(self, args, *, has_pip=True, venv=False, patch=""):
        """The command that runs PakMan. Whether it is in a venv never depends
        on how the suite itself was started."""
        # A file, not -c: PakMan must not import from the working directory.
        path = self.tmp / "boot" / "boot.py"
        path.parent.mkdir(exist_ok=True)
        path.write_text("\n".join([
            "import sys, importlib.util as u",
            "sys.dont_write_bytecode = True",
            f"sys.executable = {str(self.pip_script)!r}",
            f"sys.prefix = sys.exec_prefix = sys.base_prefix + {'/venv' if venv else ''!r}",
            f"sys.path.append({str(self.pip_site)!r})",
            f"sys.argv = ['PakMan.py'] + {[str(a) for a in args]!r}",
            "real = u.find_spec",
            f"u.find_spec = lambda n, *a: (object() if {has_pip!r} else None) if n == 'pip' else real(n, *a)",
            f"s = u.spec_from_file_location('pakman', {str(PAKMAN)!r})",
            "m = sys.modules['pakman'] = u.module_from_spec(s)",
            "s.loader.exec_module(m)",
            f"m.INTERPRETER_GLOBS = {self.globs!r}",
            patch,
            "sys.exit(m.main())",
        ]))
        # -S: the suite's own site-packages are not part of any test.
        return [sys.executable, "-S", str(path)]

    def pak(self, *args, env=None, cwd=None, **boot):
        return subprocess.run(
            self.boot(args, **boot),
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env=env or self.env(), cwd=cwd, timeout=60,
        )

    def pak_tty(self, *args, replies=(), stdout=None, **boot):
        """Run on a terminal, typing each reply (or sending it, if it is a
        signal) once its prompt has appeared. Returns (exit code, output)."""
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        proc = subprocess.Popen(
            self.boot(args, **boot), stdin=slave, stdout=stdout or slave, stderr=slave,
            env=self.env(COLUMNS="120"), start_new_session=True,
        )
        os.close(slave)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        replies, text, seen = list(replies), "", 0
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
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
            if replies and replies[0][0] in text[seen:]:
                seen = len(text)
                reply = replies.pop(0)[1]
                if isinstance(reply, signal.Signals):
                    proc.send_signal(reply)
                else:
                    os.write(master, reply.encode())
        try:
            proc.wait(timeout=max(1.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            self.fail(f"still waiting for an answer:\n{text}")
        return proc.returncode, re.sub(r"\x1b\[[0-9;]*[A-Za-z]|\r", "", text)

    def probed(self):
        return self.probes.read_text().splitlines() if self.probes.exists() else []

    def forget(self):
        """Start the call and probe logs again."""
        for path in (self.calls, self.probes):
            path.unlink(missing_ok=True)

    def installs(self):
        return [c for c in self.called() if " install " in f" {c} "]


def pip_pkg(name, old="1.0", new="2.0", filetype="wheel"):
    return {"name": name, "version": old, "latest_version": new, "latest_filetype": filetype}


class TestPakResults(PakCase):

    def test_exit_ok_with_all_packages_upgraded(self):
        self.fake_pip([pip_pkg("foo")], listing=[{"name": "foo", "version": "2.0"}])
        res = self.pak("-y", "--no-uv", "--ascii", "--summary-json", "--no-rollback")
        self.assertEqual(res.returncode, 0, res.stderr)
        record = json.loads(res.stdout)
        self.assertEqual(record["upgraded"], ["foo"])
        self.assertEqual(record["held_back"], [])

    def test_resolver_holding_a_package_back_is_not_reported_as_upgraded(self):
        self.fake_pip([pip_pkg("foo"), pip_pkg("Bar_Baz")],
                      listing=[{"name": "foo", "version": "1.0"},
                               {"name": "bar-baz", "version": "2.0"}])
        res = self.pak("-y", "--no-uv", "--ascii", "--summary-json", "--no-rollback")
        self.assertEqual(res.returncode, 0, res.stderr)
        record = json.loads(res.stdout)
        self.assertEqual(record["upgraded"], ["Bar_Baz"])
        self.assertEqual(record["held_back"], ["foo"])
        self.assertNotIn("Upgraded (batch): foo", self.log_text(".pakman.log"))

    def test_environment_wide_failure_stops_after_the_batch(self):
        self.fake_pip([pip_pkg("a"), pip_pkg("b"), pip_pkg("c")], install="""
            echo "error: externally-managed-environment" >&2; exit 1""")
        res = self.pak("-y", "--no-uv", "--ascii", "--summary-json", "--no-rollback")
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertEqual(len(json.loads(res.stdout)["failures"]), 3)
        self.assertEqual(len([c for c in self.called() if c.startswith("install")]), 1)
        self.assertFalse([c for c in self.called() if c.startswith("download")])

    def test_batch_failure_still_isolates_per_package(self):
        self.fake_pip([pip_pkg("good"), pip_pkg("bad")],
                      listing=[{"name": "good", "version": "2.0"}],
                      install="""
            case "$*" in
              *bad*) echo "ERROR: No matching distribution found" >&2; exit 1;;
            esac""")
        res = self.pak("-y", "--no-uv", "--ascii", "--summary-json", "--no-rollback",
                       "--no-prefetch")
        self.assertEqual(res.returncode, 2, res.stderr)
        record = json.loads(res.stdout)
        self.assertEqual(record["upgraded"], ["good"])
        self.assertEqual([f["name"] for f in record["failures"]], ["bad"])


class TestPakChecks(PakCase):

    def test_failed_pip_check_is_not_reported_as_healthy(self):
        self.fake_pip([pip_pkg("foo")], check="echo 'No module named x' >&2; exit 1",
                      listing=[{"name": "foo", "version": "2.0"}])
        res = self.pak("-y", "--no-uv", "--ascii", "--no-rollback")
        self.assertNotIn("No broken dependencies", res.stdout)
        self.assertIn("Could not verify", res.stdout)

    def test_only_new_conflicts_are_blamed_on_the_run(self):
        state = self.tmp / "installed"
        self.fake_pip([pip_pkg("foo")],
                      install=f'touch "{state}"',
                      check=f"""
            echo "old has requirement x, but you have y."
            [ -e "{state}" ] && echo "new has requirement a, but you have b."
            exit 1""",
                      listing=[{"name": "foo", "version": "2.0"}])
        res = self.pak("-y", "--no-uv", "--ascii", "--summary-json", "--no-rollback")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["new_conflicts"],
                         ["new has requirement a, but you have b."])


class TestPakReadOnlyModes(PakCase):

    def test_check_only_does_not_upgrade_pip(self):
        self.fake_pip([pip_pkg("foo")])
        res = self.pak("--check-only", "--upgrade-pip", "--no-uv", "--ascii")
        self.assertEqual(res.returncode, 3, res.stderr)
        self.assertFalse([c for c in self.called() if c.startswith("install")])

    def test_json_with_check_only_keeps_exit_3(self):
        self.fake_pip([pip_pkg("foo")])
        res = self.pak("--json", "--check-only", "--no-uv", "--ascii")
        self.assertEqual(res.returncode, 3, res.stderr)
        self.assertEqual(json.loads(res.stdout)[0]["name"], "foo")

    def test_json_alone_stays_exit_0(self):
        self.fake_pip([pip_pkg("foo")])
        res = self.pak("--json", "--no-uv", "--ascii")
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_json_honours_filters(self):
        self.fake_pip([pip_pkg("foo"), pip_pkg("bar")])
        res = self.pak("--json", "--no-uv", "--ascii", "--exclude", "foo")
        self.assertEqual([p["name"] for p in json.loads(res.stdout)], ["bar"])

    def test_check_only_summary_json_lists_outdated(self):
        self.fake_pip([pip_pkg("foo")])
        res = self.pak("--check-only", "--summary-json", "--no-uv", "--ascii")
        self.assertEqual(res.returncode, 3, res.stderr)
        self.assertEqual(json.loads(res.stdout)["outdated"][0]["name"], "foo")

    def test_read_only_runs_do_not_need_the_lock(self):
        self.fake_pip([pip_pkg("foo")])
        import fcntl
        with open(self.home / ".pakman.lock", "w") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            res = self.pak("--check-only", "--no-uv", "--ascii")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)

    def test_dry_run_claims_nothing(self):
        self.fake_pip([pip_pkg("foo")])
        res = self.pak("--dry-run", "--no-uv", "--ascii", "--summary-json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(json.loads(res.stdout)["dry_run"])
        self.assertNotIn("Upgraded (batch)", self.log_text(".pakman.log"))
        self.assertFalse([c for c in self.called() if c.startswith("install")])


class TestPakOutdatedQuery(PakCase):

    def test_editable_installs_are_left_alone(self):
        self.fake_pip()
        self.pak("--check-only", "--no-uv", "--ascii")
        listing = [c for c in self.called() if c.startswith("list --outdated")][0]
        self.assertIn("--exclude-editable", listing)

    def test_pre_reaches_the_outdated_query(self):
        self.fake_pip()
        self.pak("--check-only", "--no-uv", "--ascii", "--pre")
        listing = [c for c in self.called() if c.startswith("list --outdated")][0]
        self.assertIn("--pre", listing)

    def _fake_uv(self, outdated):
        data = self.tmp / "uv.json"
        data.write_text(json.dumps(outdated))
        self.script("uv", f"""\
            echo "uv $*" >> "$CALLS"
            case "$2" in
              list)
                case "$*" in
                  *--outdated*) cat "{data}";;
                  *) cat "{data}";;
                esac;;
              check) echo "Using Python 3 environment at: x" >&2
                     echo "Checked 1 package in 1ms" >&2
                     echo "Found 1 incompatibility" >&2
                     echo 'The package `a` requires `b<2`, but `2.0` is installed' >&2
                     exit 1;;
              install) :;;
            esac
            """)

    def test_uv_query_excludes_editables(self):
        self.fake_pip()
        self._fake_uv([])
        self.pak("--check-only", "--ascii")
        self.assertIn("--exclude-editable", [c for c in self.called() if c.startswith("uv")][0])

    def test_pre_skips_uv_because_its_list_cannot_see_prereleases(self):
        self.fake_pip()
        self._fake_uv([])
        self.pak("--check-only", "--ascii", "--pre")
        self.assertFalse([c for c in self.called() if c.startswith("uv pip list")])

    def test_venv_without_pip_uses_uv_throughout(self):
        self.fake_pip()
        self._fake_uv([pip_pkg("a")])
        res = self.pak("-y", "--ascii", "--no-rollback", "--summary-json", has_pip=False)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual([c for c in self.called() if not c.startswith("uv")], [])
        record = json.loads(res.stdout)
        self.assertEqual(record["installer"], "uv")
        self.assertEqual(record["conflicts"],
                         ['The package `a` requires `b<2`, but `2.0` is installed'])

    def test_no_pip_and_no_uv_is_a_clear_fatal(self):
        self.fake_pip()
        res = self.pak("--check-only", "--ascii", "--no-uv", has_pip=False)
        self.assertEqual(res.returncode, 1)
        self.assertRegex(res.stdout + res.stderr, r"(?i)neither pip")


class TestPakConfig(PakCase):

    def test_cli_no_uv_overrides_config_uv(self):
        (self.home / ".pakmanrc.json").write_text(json.dumps({"uv": True}))
        self.fake_pip()
        res = self.pak("--check-only", "--no-uv", "--ascii")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_cli_only_overrides_config_exclude(self):
        (self.home / ".pakmanrc.json").write_text(json.dumps({"exclude": ["foo"]}))
        self.fake_pip([pip_pkg("foo")])
        res = self.pak("--check-only", "--no-uv", "--ascii", "--only", "foo")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)

    def test_overlap_given_on_the_command_line_is_still_an_error(self):
        self.fake_pip()
        res = self.pak("--check-only", "--no-uv", "--only", "foo", "--exclude", "foo")
        self.assertEqual(res.returncode, 2)
        self.assertIn("both --only and --exclude", res.stderr)


class TestPakFailureText(PakCase):

    def test_verbose_preserves_failure_reason_and_json(self):
        self.fake_pip([pip_pkg("foo")], install="""
            echo "Collecting foo"
            echo "ERROR: No matching distribution found for foo" >&2
            exit 1""")
        res = self.pak("-y", "-v", "--no-uv", "--ascii", "--no-batch", "--no-prefetch",
                       "--no-rollback", "--summary-json", "--retries", "3")
        self.assertEqual(res.returncode, 2)
        record = json.loads(res.stdout)
        self.assertIn("No matching distribution", record["failures"][0]["error"])
        self.assertEqual(len([c for c in self.called() if c.startswith("install")]), 1)

    def test_quiet_shows_warnings(self):
        self.fake_pip([pip_pkg("foo")], check="echo 'x has requirement y, but you have z.'; exit 1",
                      listing=[{"name": "foo", "version": "1.0"}])
        res = self.pak("-y", "-q", "--no-uv", "--ascii", "--no-rollback")
        self.assertIn("foo stayed at its current version", res.stdout)
        self.assertIn("pre-existing conflict", res.stdout)


class TestPakFiles(PakCase):

    def test_rollback_is_0600_and_pins_old_versions(self):
        self.fake_pip([pip_pkg("foo")], listing=[{"name": "foo", "version": "2.0"}])
        res = self.pak("-y", "--no-uv", "--ascii")
        self.assertEqual(res.returncode, 0, res.stderr)
        files = list(self.home.glob(".pakman_rollback_*.txt"))
        self.assertEqual(len(files), 1)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        self.assertEqual(files[0].read_text(), "foo==1.0\n")

    def test_every_subprocess_is_audited(self):
        self.fake_pip([pip_pkg("foo")], listing=[{"name": "foo", "version": "2.0"}])
        self.pak("-y", "--no-uv", "--ascii", "--no-rollback")
        log = self.log_text(".pakman.log")
        audited = re.findall(r"AUDIT: \S+ -m pip (\w+)", log)
        self.assertEqual(sorted(audited), sorted(c.split()[0] for c in self.called()))


class TestPakHistoryDefault(PakCase):
    """History is recorded unless --no-log-json or "log_json": false says not
    to; --dry-run never records."""

    def setUp(self):
        super().setUp()
        self.history = self.home / ".pakman_history.jsonl"
        self.config = self.home / ".pakmanrc.json"

    def test_plain_run_records_one_private_entry_with_its_exit_code(self):
        self.fake_pip([pip_pkg("foo")])
        res = self.pak("--check-only", "--no-uv", "--ascii")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        records = jsonl(self.history)
        self.assertEqual(len(records), 1, "a run without --log-json recorded no history")
        self.assertEqual(stat.S_IMODE(self.history.stat().st_mode), 0o600)
        self.assertEqual(records[0]["exit_code"], res.returncode)

    def test_no_log_json_records_nothing(self):
        self.fake_pip([pip_pkg("foo")])
        res = self.pak("--check-only", "--no-uv", "--ascii", "--no-log-json")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertFalse(self.history.exists())

    def test_config_log_json_false_records_nothing(self):
        self.config.write_text(json.dumps({"log_json": False}))
        self.fake_pip([pip_pkg("foo")])
        res = self.pak("--check-only", "--no-uv", "--ascii")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertFalse(self.history.exists())

    def test_cli_log_json_overrides_config_false(self):
        self.config.write_text(json.dumps({"log_json": False}))
        self.fake_pip([pip_pkg("foo")])
        res = self.pak("--check-only", "--no-uv", "--ascii", "--log-json")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertEqual(len(jsonl(self.history)), 1)

    def test_dry_run_never_records(self):
        self.fake_pip([pip_pkg("foo")])
        for extra in ([], ["--log-json"]):
            res = self.pak("--dry-run", "--no-uv", "--ascii", *extra)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(self.history.exists())

    def test_runs_append_rather_than_overwrite(self):
        self.fake_pip()
        self.pak("-y", "--no-uv", "--ascii", "--no-rollback")
        self.fake_pip([pip_pkg("foo")])
        self.pak("--check-only", "--no-uv", "--ascii")
        self.assertEqual([r["exit_code"] for r in jsonl(self.history)], [0, 3])

    def test_empty_history_no_longer_says_to_add_log_json(self):
        self.fake_pip()
        res = self.pak("--history", "--ascii")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("add --log-json", res.stdout + res.stderr)
        self.assertIn("--no-log-json", res.stdout + res.stderr)
        self.assertFalse(self.history.exists(), "--history recorded itself as a run")

    def test_help_documents_no_log_json(self):
        self.fake_pip()
        res = self.pak("--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--no-log-json", res.stdout)


class TestPakUserSite(PakCase):
    """uv reads only the interpreter's own site-packages, so outside a venv it
    is trusted only when it lists everything pip does."""

    COMPARE = "list --format=json --exclude-editable"

    def hidden(self, **kwargs):
        """pip sees a user-site package that uv does not, and it is outdated."""
        self.fake_pip([pip_pkg("hidden")], listing=[{"name": "seen", "version": "1.0"},
                                                    {"name": "hidden", "version": "1.0"}],
                      **kwargs)
        self.fake_uv([], [{"name": "seen", "version": "1.0"}])

    def test_packages_uv_cannot_see_are_found_through_pip(self):
        self.hidden()
        res = self.pak("--check-only", "--ascii")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertIn("(via pip)", res.stdout)
        self.assertRegex(res.stdout, r"uv cannot see 1 package")
        self.assertEqual([p["name"] for p in jsonl(self.history)[0]["outdated"]], ["hidden"])
        self.assertEqual(jsonl(self.history)[0]["installer"], "pip")
        self.assertFalse([c for c in self.called() if c.startswith("uv") and "--outdated" in c])

    def test_it_is_a_note_by_default_and_a_warning_with_uv(self):
        self.hidden()
        res = self.pak("--check-only", "--ascii", "-q")  # -q hides notes, not warnings
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertNotIn("uv cannot see", res.stdout + res.stderr)
        res = self.pak("--check-only", "--ascii", "-q", "--uv")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertRegex(res.stdout, r"uv cannot see 1 package")

    def test_installs_use_pip_even_with_uv_requested(self):
        self.hidden()
        res = self.pak("-y", "--uv", "--ascii", "--no-rollback", "--summary-json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(self.installs(), ["install --upgrade hidden"])
        self.assertEqual(json.loads(res.stdout)["installer"], "pip")

    def test_uv_is_still_used_when_both_list_the_same_packages(self):
        self.fake_pip(listing=[{"name": "Foo_Bar", "version": "1.0"}])
        self.fake_uv([pip_pkg("foo-bar")], [{"name": "foo-bar", "version": "1.0"}])
        res = self.pak("-y", "--uv", "--ascii", "--no-rollback", "--summary-json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(self.COMPARE, self.called())
        self.assertIn("(via uv)", res.stderr)
        self.assertNotIn("uv cannot see", res.stderr)
        self.assertEqual([c.split()[:3] for c in self.installs()], [["uv", "pip", "install"]])
        self.assertEqual(json.loads(res.stdout)["installer"], "uv")

    def test_packages_only_uv_lists_are_no_reason_to_distrust_it(self):
        self.fake_pip(listing=[{"name": "foo", "version": "1.0"}])
        self.fake_uv([pip_pkg("foo")], [{"name": "foo", "version": "1.0"},
                                        {"name": "extra", "version": "1.0"}])
        res = self.pak("--check-only", "--ascii")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertIn(self.COMPARE, self.called())
        self.assertIn("(via uv)", res.stdout)

    def test_unreadable_uv_listing_falls_back_to_pip(self):
        for listing, rc in (("[]", 1), ("not json", 0), ('{"name": "foo"}', 0)):
            with self.subTest(listing=listing, rc=rc):
                self.fake_pip([pip_pkg("foo")], listing=[{"name": "foo", "version": "1.0"}])
                self.fake_uv([], listing, list_rc=rc)
                res = self.pak("--check-only", "--ascii")
                self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
                self.assertIn("(via pip)", res.stdout)

    def test_unreadable_pip_listing_falls_back_to_pip(self):
        self.fake_pip([pip_pkg("foo")], listing="not json")
        self.fake_uv([], [{"name": "foo", "version": "1.0"}])
        res = self.pak("--check-only", "--ascii")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertIn("(via pip)", res.stdout)

    def test_nothing_is_compared_where_uv_sees_all_or_is_not_used(self):
        self.hidden()
        self.pak("--check-only", "--ascii")
        self.assertIn(self.COMPARE, self.called())  # the control: outside a venv it is
        for args, boot in (([], {"venv": True}), (["--no-uv"], {}), ([], {"has_pip": False})):
            with self.subTest(args=args, **boot):
                self.forget()
                self.pak("--check-only", "--ascii", *args, **boot)
                self.assertTrue(self.called())
                self.assertEqual([c for c in self.called() if self.COMPARE in c], [])

    def test_the_comparison_is_audited(self):
        self.hidden()
        self.pak("--check-only", "--ascii")
        audited = re.findall(r"AUDIT: \S+ (?:-m )?pip list --format=json --exclude-editable"
                             r".*-> exit 0", self.log_text(".pakman.log"))
        compared = [c for c in self.called() if self.COMPARE in c]
        self.assertEqual(len(compared), 2, self.called())
        self.assertEqual(len(audited), 2)

    def test_json_stdout_stays_pure_when_pip_takes_over(self):
        self.hidden()
        res = self.pak("--json", "--uv", "--ascii")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual([p["name"] for p in json.loads(res.stdout)], ["hidden"])
        self.assertRegex(res.stderr, r"uv cannot see 1 package")


class TestPakPythonOption(PakCase):
    """--python TARGET: everything applies to that interpreter instead."""

    def setUp(self):
        super().setUp()
        self.fake_pip([pip_pkg("wrong")])

    def target(self, *args, **boot):
        """What the run recorded as its interpreter, and what it ran there."""
        res = self.pak("--check-only", "--ascii", "--no-uv", *args, **boot)
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertEqual({c.split()[0] for c in self.called()},
                         {jsonl(self.history)[-1]["python"]})
        return jsonl(self.history)[-1]["python"]

    def test_path_to_an_interpreter(self):
        path = self.interp("3.90", outdated=[pip_pkg("foo")])
        self.globs = []  # a path needs no discovery
        self.assertEqual(self.target("--python", path), path)

    def test_tilde_and_relative_paths_become_absolute(self):
        path = str(self.fake_python(self.home / "py" / "python3", outdated=[pip_pkg("foo")]))
        self.assertEqual(self.target("--python", "~/py/python3"), path)
        self.forget()
        cwd = os.path.realpath(self.home)
        self.assertEqual(self.target("--python", "py/python3", cwd=cwd), f"{cwd}/py/python3")

    def test_venv_directory_is_not_resolved_to_its_base_interpreter(self):
        base = self.fake_python(self.tmp / "base" / "python3", venv=True,
                                outdated=[pip_pkg("foo")])
        venv = self.tmp / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").symlink_to(base)
        for target in (venv, venv / "bin" / "python"):
            with self.subTest(target=target.name):
                self.forget()
                self.assertEqual(self.target("--python", target), f"{venv}/bin/python")

    def test_real_venv(self):
        venv = self.tmp / "realvenv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True,
                       env=self.env(), capture_output=True)
        self.fake_uv([pip_pkg("foo")])
        res = self.pak("--check-only", "--ascii", "--require-venv", "--python", venv)
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertNotIn("Not running in a virtual environment", res.stdout)
        calls = self.called()
        self.assertTrue(calls)
        for call in calls:
            self.assertRegex(call, rf"^uv pip .*--python {re.escape(str(venv))}/bin/python$")

    def test_version_picks_the_matching_interpreter(self):
        self.interp("3.91", outdated=[pip_pkg("foo")])
        path = self.interp("3.90", outdated=[pip_pkg("foo")])
        self.assertEqual(self.target("--python", "3.90"), path)
        self.assertEqual(self.target("--python", "3.90.0"), path)

    def test_full_version_picks_that_patch_release(self):
        path = self.interp("3.90.1", outdated=[pip_pkg("foo")])
        newer = self.interp("3.90.2", outdated=[pip_pkg("foo")])
        self.assertEqual(self.target("--python", "3.90.1"), path)
        self.forget()
        self.assertEqual(self.target("--python", "3.90"), newer)

    def test_version_prefers_one_that_is_not_externally_managed(self):
        self.interp("3.90.2", managed=True, outdated=[pip_pkg("foo")])
        path = self.interp("3.90.1", outdated=[pip_pkg("foo")])
        self.assertEqual(self.target("--python", "3.90"), path)

    def test_version_falls_back_to_an_externally_managed_one(self):
        path = self.interp("3.90", managed=True, outdated=[pip_pkg("foo")])
        self.assertEqual(self.target("--python", "3.90"), path)

    def test_versions_match_by_part_not_by_prefix(self):
        self.interp("3.90", outdated=[pip_pkg("foo")])
        self.interp("3.9", outdated=[pip_pkg("foo")], name="nine")
        self.assertEqual(self.target("--python", "3.9"),
                         str(self.tmp / "pythons" / "nine" / "bin" / "python3"))
        for wanted in ("3.99", "3.90.1", "3"):
            with self.subTest(wanted=wanted):
                self.forget()
                res = self.pak("--check-only", "--ascii", "--no-uv", "--python", wanted)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertEqual(self.called(), [])

    def test_unusable_targets_are_fatal_and_run_nothing(self):
        (self.tmp / "plain").write_text("not executable\n")
        (self.tmp / "empty").mkdir()
        targets = [self.tmp / "missing", self.tmp / "plain", self.tmp / "empty",
                   self.script("garbage", 'echo "I am not Python"'),
                   self.script("broken", "exit 3"), "3.77",
                   "fakepython"]  # on PATH, which is never searched
        for target in targets:
            with self.subTest(target=str(target)):
                res = self.pak("-y", "--ascii", "--no-uv", "--python", target)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn(str(target), res.stdout + res.stderr)
                self.assertNotIn("Traceback", res.stderr)
                self.assertEqual(self.called(), [])

    def test_config_key_and_command_line_override(self):
        configured = self.interp("3.90", outdated=[pip_pkg("foo")])
        chosen = self.interp("3.91", outdated=[pip_pkg("foo")])
        self.config.write_text(json.dumps({"python": configured}))
        self.assertEqual(self.target(), configured)
        self.forget()
        self.assertEqual(self.target("--python", chosen), chosen)

    def test_config_key_must_be_a_string(self):
        self.config.write_text(json.dumps({"python": 3.14}))
        res = self.pak("--check-only", "--ascii", "--no-uv")
        self.assertIn("Ignoring config key 'python': expected str", res.stdout)

    def test_unusable_config_target_is_fatal(self):
        self.config.write_text(json.dumps({"python": str(self.tmp / "missing")}))
        res = self.pak("--check-only", "--ascii", "--no-uv")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertEqual(self.called(), [])

    def test_config_key_is_ignored_inside_a_venv(self):
        # Activating a venv is a choice; a config file must not redirect it.
        configured = self.interp("3.90", outdated=[pip_pkg("foo")])
        self.config.write_text(json.dumps({"python": configured}))
        self.assertEqual(self.target(), configured)  # the control: outside, it applies
        self.forget()
        res = self.pak("-y", "--ascii", "--no-uv", "--no-rollback", venv=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(self.installs(), ["install --upgrade wrong"])
        self.assertEqual([c for c in self.called() if c.startswith("/")], [])
        self.assertEqual(self.probed(), [], "the configured interpreter was run")
        self.assertEqual(jsonl(self.history)[-1]["python"], str(self.pip_script))
        self.assertRegex(res.stdout, r'(?i)(ignor\w+.*\bpython\b|\bpython\b.*ignor)')

    def test_an_unusable_config_target_does_not_stop_a_run_inside_a_venv(self):
        self.config.write_text(json.dumps({"python": str(self.tmp / "missing")}))
        res = self.pak("--check-only", "--ascii", "--no-uv")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)  # the control
        res = self.pak("--check-only", "--ascii", "--no-uv", venv=True)
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)

    def test_command_line_still_wins_inside_a_venv(self):
        configured = self.interp("3.90", outdated=[pip_pkg("foo")])
        chosen = self.interp("3.91", outdated=[pip_pkg("foo")])
        self.assertEqual(self.target("--python", chosen, venv=True), chosen)
        self.forget()
        self.config.write_text(json.dumps({"python": configured}))
        self.assertEqual(self.target("--python", chosen, venv=True), chosen)

    def test_upgrade_undo_hint_record_and_banner_name_the_target(self):
        path = self.interp("3.90", outdated=[pip_pkg("foo")],
                           listing=[{"name": "foo", "version": "2.0"}])
        res = self.pak("-y", "--no-uv", "--ascii", "--summary-json", "--upgrade-pip",
                       "--python", path)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(json.loads(res.stdout)["python"], path)
        self.assertEqual(json.loads(res.stdout)["upgraded"], ["foo"])
        self.assertEqual(self.installs(), [f"{path} -m pip install --upgrade pip",
                                           f"{path} -m pip install --upgrade foo"])
        self.assertEqual({c.split()[0] for c in self.called()}, {path})
        rollback = next(self.home.glob(".pakman_rollback_*.txt"))
        self.assertIn(f"{path} -m pip install -r {rollback}", res.stderr)
        banner = res.stderr.split("Checking")[0]
        self.assertIn(path, banner)

    def test_undo_hint_names_the_interpreter_without_the_option_too(self):
        res = self.pak("-y", "--no-uv", "--ascii")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        rollback = next(self.home.glob(".pakman_rollback_*.txt"))
        self.assertIn(f"{self.pip_script} -m pip install -r {rollback}", res.stdout)
        res = self.pak("--rollbacks", "--ascii")
        self.assertIn("restore one with: <python> -m pip install -r <file>", res.stdout)

    def test_target_without_pip_is_driven_by_uv(self):
        path = self.interp("3.90", pip=False)
        self.fake_uv([pip_pkg("foo")], [{"name": "foo", "version": "2.0"}])
        res = self.pak("-y", "--ascii", "--python", path)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(len(self.installs()), 1, self.called())
        for call in self.called():
            self.assertTrue(call.startswith("uv ") and f"--python {path}" in call, call)
        rollback = next(self.home.glob(".pakman_rollback_*.txt"))
        self.assertIn(f"uv pip install --python {path} -r {rollback}", res.stdout)

    def test_pip_is_looked_for_in_the_target_not_in_pakmans_own_python(self):
        path = self.interp("3.90", outdated=[pip_pkg("foo")])
        self.assertEqual(self.target("--python", path, has_pip=False), path)
        self.forget()
        bare = self.interp("3.91", pip=False)
        res = self.pak("--check-only", "--ascii", "--no-uv", "--python", bare)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn(f"Neither pip nor uv is available for {bare}", res.stdout)
        self.assertEqual(self.called(), [])

    def test_uv_comparison_is_made_on_the_target(self):
        path = self.interp("3.90", outdated=[pip_pkg("hidden")],
                           listing=[{"name": "hidden", "version": "1.0"}])
        venv = self.interp("3.91", venv=True, listing=[{"name": "hidden", "version": "1.0"}])
        self.fake_uv([pip_pkg("foo")])
        res = self.pak("--check-only", "--ascii", "--python", path)
        self.assertIn("(via pip)", res.stdout)
        self.assertIn(f"{path} -m pip {TestPakUserSite.COMPARE}", self.called())
        self.forget()
        res = self.pak("--check-only", "--ascii", "--python", venv)
        self.assertIn("(via uv)", res.stdout)
        self.assertEqual([c for c in self.called() if TestPakUserSite.COMPARE in c], [])

    def test_audit_looks_for_and_runs_the_targets_pip_audit(self):
        with_it = self.interp("3.90", outdated=[pip_pkg("foo")], pip_audit=True)
        without = self.interp("3.91", outdated=[pip_pkg("foo")])
        args = ("-y", "--no-uv", "--ascii", "--no-rollback", "--audit", "--python")
        res = self.pak(*args, with_it)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(f"{with_it} -m pip_audit", self.called())
        self.forget()
        res = self.pak(*args, without)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("pip-audit not installed", res.stdout)
        self.assertEqual([c for c in self.called() if "pip_audit" in c], [])

    def test_require_venv_is_judged_on_the_target(self):
        venv = self.interp("3.91", venv=True, outdated=[pip_pkg("foo")])
        plain = self.interp("3.90", outdated=[pip_pkg("foo")])
        self.assertEqual(self.target("--require-venv", "--python", venv), venv)
        self.forget()
        res = self.pak("--check-only", "--ascii", "--no-uv", "--require-venv",
                       "--python", plain, venv=True)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("--require-venv", res.stdout)
        self.assertEqual(self.called(), [])

    def test_environment_warnings_are_about_the_target(self):
        managed = self.interp("3.90", managed=True, outdated=[pip_pkg("foo")])
        plain = self.interp("3.91", outdated=[pip_pkg("foo")])
        venv = self.interp("3.92", venv=True, outdated=[pip_pkg("foo")])
        args = ("--check-only", "--ascii", "--no-uv", "--python")
        out = self.pak(*args, managed).stdout
        self.assertIn("externally managed (PEP 668)", out)
        self.assertIn(f"interpreter: {managed}", out)
        out = self.pak(*args, plain, venv=True).stdout
        self.assertIn(f"interpreter: {plain}", out)
        self.assertNotIn("externally managed", out)
        out = self.pak(*args, venv).stdout
        self.assertIn(venv, out)
        self.assertNotIn("Not running in a virtual environment", out)

    def test_a_chosen_interpreter_is_never_second_guessed(self):
        chosen = self.interp("3.90", 2)
        self.interp("3.91", 12)
        for how in ("flag", "config"):
            with self.subTest(how=how):
                self.forget()
                args = ["--python", chosen] if how == "flag" else []
                if not args:
                    self.config.write_text(json.dumps({"python": chosen}))
                res = self.pak("--check-only", "--ascii", "--no-uv", *args)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertEqual(set(self.probed()), {chosen})
                self.assertNotIn("only checked", res.stdout)
                self.assertIn("All packages are up to date (Python 3.90)", res.stdout)

    def test_help_documents_it(self):
        res = self.pak("--help")
        self.assertRegex(res.stdout, r"--python\s+\S")
        self.assertIn("--pythons", res.stdout)


class TestPakPythons(PakCase):
    """--pythons lists what discovery found, and changes nothing."""

    def setUp(self):
        super().setUp()
        self.fake_pip()

    def rows(self, *args, **boot):
        """path -> (version, packages, status), in the order shown."""
        res = self.pak("--pythons", "--ascii", *args, **boot)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        rows = {}
        for line in res.stdout.splitlines():
            cells = [cell.strip() for cell in line.strip("| ").split("|")]
            if len(cells) >= 4 and cells[-1].startswith("/"):
                self.assertNotIn(cells[-1], rows)
                rows[cells[-1]] = (cells[-4], cells[-3], cells[-2])
        return rows

    def test_lists_version_packages_status_and_path(self):
        plain = self.interp("3.91", 12)
        managed = self.interp("3.92", 3, managed=True)
        bare = self.interp("3.90", 2, pip=False)
        rows = self.rows()
        self.assertRegex(rows[plain][0], r"3\.91(\.0)?$")
        self.assertEqual(rows[plain][1:], ("12", ""))
        self.assertEqual(rows[managed][1:], ("3", "externally managed"))
        self.assertEqual(rows[bare][1:], ("2", "no pip"))
        self.assertEqual(self.called(), [])

    def test_stale_config_python_still_lists_the_replacements(self):
        path = self.interp("3.91", 12)
        (self.home / ".pakmanrc.json").write_text(json.dumps({"python": "3.99"}))
        self.assertIn(path, self.rows())
        res = self.pak("--check-only", "--ascii")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)

    def test_newest_version_first(self):
        paths = [self.interp(v) for v in ("3.9", "3.100", "3.90")]
        order = [path for path in self.rows() if path in paths]
        self.assertEqual(order, [paths[1], paths[2], paths[0]])

    def test_marks_the_current_interpreter(self):
        other = self.interp("3.90", 12)
        self.globs.append(str(self.pip_script))
        rows = self.rows()
        self.assertEqual(rows[str(self.pip_script)][2], "current")
        self.assertEqual(rows[other][2], "")

    def test_current_interpreter_gets_a_row_when_not_discovered(self):
        self.interp("3.90", 12)
        self.assertEqual(self.rows()[str(self.pip_script)][2], "current")

    def test_current_interpreter_is_recognised_through_a_symlink(self):
        self.interp("3.90", 12)
        link = self.tmp / "pythons" / "link" / "bin" / "python3"
        link.parent.mkdir(parents=True)
        link.symlink_to(self.pip_script)
        current = [path for path, row in self.rows().items() if row[2] == "current"]
        self.assertEqual(current, [str(link)])

    def test_marks_the_target_of_python(self):
        path, other = self.interp("3.90", 12), self.interp("3.91", 3)
        rows = self.rows("--python", path)
        self.assertEqual((rows[path][2], rows[other][2]), ("current", ""))

    def test_a_venv_target_does_not_mark_its_base_interpreter(self):
        base = self.interp("3.90", 12)
        venv = self.tmp / "venv"
        self.fake_python(venv / "bin" / "real", venv=True, version="3.90.0")
        # Same realpath as the base, told apart by the path it is run through.
        wrapper = Path(base).read_text()
        as_venv = (venv / "bin" / "real").read_text().split("\n", 1)[1]
        Path(base).write_text(wrapper.replace(
            "#!/bin/bash\n", f'#!/bin/bash\nif [ "$0" = "{venv}/bin/python" ]; then\n{as_venv}\nexit\nfi\n'))
        (venv / "bin" / "python").symlink_to(base)
        rows = self.rows("--python", venv)
        self.assertEqual(rows[f"{venv}/bin/python"][2], "current")
        self.assertEqual(rows[base][1:], ("12", ""))

    def test_is_read_only(self):
        path = self.interp("3.90", 12, outdated=[pip_pkg("foo")])
        import fcntl
        with open(self.home / ".pakman.lock", "w") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            self.assertIn(path, self.rows())
        self.assertFalse(self.history.exists(), "--pythons recorded itself as a run")
        self.assertEqual(self.called(), [])

    def test_never_prompts(self):
        self.interp("3.90", 12)
        rc, out = self.pak_tty("--pythons", "--ascii", replies=[("y/N", "y\n")])
        self.assertEqual(rc, 0, out)
        self.assertIn("3.90", out)
        self.assertNotIn("y/N", out)

    def test_ignores_json(self):
        self.assertIn(self.interp("3.90", 12), self.rows("--json"))

    def test_discovery_globs_expand_home_and_never_use_path(self):
        path = str(self.fake_python(self.home / ".pyenv" / "versions" / "x" / "bin" / "python3",
                                    version="3.90.0", packages=12))
        hijack = str(self.fake_python(self.bin / "python3.91", version="3.91.0", packages=99))
        self.globs = ["~/.pyenv/versions/*/bin/python3"]
        rows = self.rows()
        self.assertIn(path, rows)
        self.assertNotIn(hijack, rows)
        self.assertNotIn(hijack, self.probed())

    def test_helpers_are_skipped_and_symlinks_listed_once(self):
        root = self.tmp / "brew"
        path = str(self.fake_python(root / "python3.90", version="3.90.0", packages=12))
        for name in ("python3.90-config", "python3.90-intel64", "python3.90-config-x"):
            self.fake_python(root / name, version="3.90.0")
        (self.tmp / "link").mkdir()
        (self.tmp / "link" / "python3.90").symlink_to(path)
        self.globs = [str(root / "python3.[0-9]*"), str(self.tmp / "link" / "python3.[0-9]*")]
        self.assertEqual([p for p in self.rows() if p != str(self.pip_script)], [path])
        self.assertEqual([p for p in self.probed() if p != str(self.pip_script)], [path])

    def test_broken_interpreters_are_left_out(self):
        path = self.interp("3.90", 12)
        for name, body in (("garbage", "echo hello"), ("crash", "exit 1"),
                           ("odd", "echo '[]'"), ("partial", "echo '{}'")):
            directory = self.tmp / "pythons" / name / "bin"
            directory.mkdir(parents=True)
            (directory / "python3").write_text(f"#!/bin/bash\n{body}\n")
            (directory / "python3").chmod(0o755)
        self.assertEqual([p for p in self.rows() if p != str(self.pip_script)], [path])


class TestPakWrongInterpreter(PakCase):
    """Nothing outdated here, but the packages are on another Python: say so,
    and offer it, but never go there unasked."""

    ASK = "instead? (y/N)"

    def setUp(self):
        super().setUp()
        self.fake_pip(packages=2)

    def check(self, *args, **boot):
        res = self.pak("--check-only", "--ascii", "--no-uv", *args, **boot)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return res.stdout

    def suggestions(self, out):
        return [line for line in out.splitlines() if re.search(r"--python\s", line)]

    def assert_untouched(self, path):
        self.assertEqual([c for c in self.called() if c.startswith(path)], [])

    def test_names_what_was_checked_and_the_pythons_with_more_packages(self):
        small, big = self.interp("3.90", 12), self.interp("3.91", 34)
        out = self.check()
        self.assertIn(f"only checked {CURRENT} (2 packages)", out)
        found = self.suggestions(out)
        self.assertEqual(len(found), 2, out)
        for version, count in (("3.90", 12), ("3.91", 34)):
            line = next((x for x in found if f"--python {version}" in x), "")
            self.assertRegex(line, rf"{version}\b.*\b{count} packages", out)
        self.assertLess(out.index("only checked"), out.index("All packages are up to date"))
        self.assertIn(f"All packages are up to date ({CURRENT})", out)
        for path in (small, big):
            self.assert_untouched(path)

    def test_each_suggested_command_selects_what_it_describes(self):
        # Two with one version: naming just the version would reach only one.
        counts = {self.interp(f"3.90.{n}", 10 + n, outdated=[pip_pkg("foo")]): 10 + n
                  for n in (1, 2)}
        reached = {}
        for line in self.suggestions(self.check()):
            target = re.search(r"--python\s+(\S+)", line).group(1)
            res = self.pak("--check-only", "--ascii", "--no-uv", "--python", target)
            self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
            reached[jsonl(self.history)[-1]["python"]] = int(
                re.search(r"(\d+) packages", line).group(1))
        self.assertEqual(reached, counts)

    def test_the_warning_survives_quiet(self):
        self.interp("3.90", 12)
        self.assertIn("only checked", self.check("-q"))

    def test_unsuitable_interpreters_are_not_suggested(self):
        self.interp("3.90", 12)
        self.interp("3.91", 99, managed=True)
        self.interp("3.92", 1)
        self.interp("3.93", 2)
        self.interp("3.94", 99, pip=False)
        found = self.suggestions(self.check())
        self.assertEqual(len(found), 1, found)
        self.assertIn("--python 3.90", found[0])

    def test_no_pip_is_fine_when_uv_can_do_it(self):
        self.interp("3.90", 12, pip=False)
        self.fake_uv()
        res = self.pak("--check-only", "--ascii")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(len(self.suggestions(res.stdout)), 1, res.stdout)

    def test_no_warning_without_a_better_candidate(self):
        self.interp("3.90", 12)
        self.assertIn("only checked", self.check())  # the control
        self.globs = []
        self.interp("3.91", 1)
        self.globs = [str(self.tmp / "pythons" / "3.91" / "bin" / "python3")]
        out = self.check()
        self.assertNotIn("only checked", out)
        self.assertEqual(self.suggestions(out), [])

    def test_the_current_interpreter_is_not_its_own_candidate(self):
        # Reached by another name, and counted there with more packages.
        self.fake_pip(packages=2, user_packages=["a", "b", "c"])
        other = self.interp("3.90", 12)
        link = self.tmp / "pythons" / "link" / "bin" / "python3"
        link.parent.mkdir(parents=True)
        link.symlink_to(self.pip_script)
        self.forget()
        out = self.check()
        self.assertEqual(len(self.suggestions(out)), 1, out)
        self.assertIn(other, self.probed())

    def test_nothing_is_said_when_packages_were_filtered_out(self):
        self.interp("3.90", 12)
        self.assertIn("only checked", self.check())  # the control
        self.fake_pip([pip_pkg("foo")], packages=2)
        out = self.check("--exclude", "foo")
        self.assertIn("Nothing to upgrade", out)
        self.assertNotIn("only checked", out)

    def test_a_venv_is_a_deliberate_choice(self):
        self.interp("3.90", 12)
        self.assertIn("only checked", self.check())  # the control
        self.forget()
        out = self.check(venv=True)
        self.assertNotIn("only checked", out)
        self.assertEqual(self.probed(), [])

    def test_json_is_a_pure_list_and_probes_nothing(self):
        self.interp("3.90", 12)
        self.check()
        self.assertTrue(self.probed())  # the control
        self.forget()
        res = self.pak("--json", "--ascii", "--no-uv")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout), [])
        self.assertEqual(self.probed(), [])

    def test_summary_json_stdout_stays_parseable(self):
        self.interp("3.90", 12)
        res = self.pak("-y", "--summary-json", "--ascii", "--no-uv")
        self.assertEqual(json.loads(res.stdout)["exit_code"], 0)
        self.assertIn("only checked", res.stderr)

    def test_something_outdated_gets_one_note_after_the_table(self):
        self.fake_pip([pip_pkg("foo")], packages=2)
        self.interp("3.90", 12)
        self.interp("3.91", 34)
        res = self.pak("--check-only", "--ascii", "--no-uv")
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        hints = [line for line in res.stdout.splitlines() if "--python" in line]
        self.assertEqual(len(hints), 1, res.stdout)
        self.assertGreater(res.stdout.index(hints[0]), res.stdout.index("| foo "))
        self.assertNotIn("only checked", res.stdout)
        self.assertNotIn("--python", self.pak("--check-only", "--ascii", "--no-uv", "-q").stdout)

    def test_yes_never_switches(self):
        path = self.interp("3.90", 12, outdated=[pip_pkg("elsewhere")])
        for args in ((), ("--uv",)):
            with self.subTest(args=args):
                res = self.pak("-y", "--ascii", *args)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("only checked", res.stdout)
                self.assertEqual(self.installs(), [])
                self.assert_untouched(path)

    def test_yes_upgrades_only_the_interpreter_it_runs_on(self):
        self.fake_pip([pip_pkg("foo")], packages=2)
        path = self.interp("3.90", 12, outdated=[pip_pkg("elsewhere")])
        res = self.pak("-y", "--ascii", "--no-uv", "--no-rollback")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(path, self.probed())
        self.assertEqual(self.installs(), ["install --upgrade foo"])
        self.assert_untouched(path)

    def test_prompt_yes_moves_to_the_fullest_python_and_still_confirms(self):
        self.interp("3.91", 12)
        path = self.interp("3.90", 34, outdated=[pip_pkg("foo")],
                           listing=[{"name": "foo", "version": "2.0"}])
        rc, out = self.pak_tty("--ascii", "--no-uv",
                               replies=[(f"Check Python 3.90 (34 packages) {self.ASK}", "y\n"),
                                        ("Upgrade these 1 package(s)?", "y\n")])
        self.assertIn(self.ASK, out)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count(self.ASK), 1)
        self.assertIn("Upgrade these 1 package(s)?", out)
        self.assertGreaterEqual(out.count("Not running in a virtual environment"), 2, out)
        self.assertEqual(self.installs(), [f"{path} -m pip install --upgrade foo"])
        records = jsonl(self.history)
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]["python"], records[0]["upgraded"], records[0]["exit_code"]),
                         (path, ["foo"], 0))

    def test_prompt_yes_then_no_upgrades_nothing(self):
        path = self.interp("3.90", 12, outdated=[pip_pkg("foo")])
        rc, out = self.pak_tty("--ascii", "--no-uv", replies=[(self.ASK, "y\n"),
                                                             ("Upgrade these", "n\n")])
        self.assertIn("Upgrade these 1 package(s)?", out)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.installs(), [])
        self.assertEqual([r["python"] for r in jsonl(self.history)], [path])

    def test_prompt_yes_does_not_extend_upgrade_pip_to_the_other_python(self):
        # Agreeing to a check there is not agreeing to an install.
        path = self.interp("3.90", 12, outdated=[pip_pkg("foo")])
        rc, out = self.pak_tty("--ascii", "--no-uv", "--upgrade-pip",
                               replies=[(self.ASK, "y\n"), ("Upgrade these", "n\n")])
        self.assertIn("Upgrade these 1 package(s)?", out)
        self.assertEqual(rc, 0, out)
        self.assertEqual([c for c in self.installs() if c.startswith(path)], [])

    def test_prompt_yes_with_nothing_outdated_there_either_ends_the_run(self):
        path = self.interp("3.90", 12)
        self.interp("3.91", 5)
        rc, out = self.pak_tty("--ascii", "--no-uv", replies=[(self.ASK, "y\n")])
        self.assertEqual(out.count(self.ASK), 1, out)
        self.assertEqual(rc, 0, out)
        self.assertIn("All packages are up to date (Python 3.90)", out)
        self.assertEqual([r["python"] for r in jsonl(self.history)], [path])

    def test_prompt_no_or_eof_finishes_as_usual(self):
        path = self.interp("3.90", 12, outdated=[pip_pkg("foo")])
        for reply in ("n\n", "\n", "\x04"):
            with self.subTest(reply=reply):
                self.history.unlink(missing_ok=True)
                rc, out = self.pak_tty("--ascii", "--no-uv", replies=[(self.ASK, reply)])
                self.assertIn(self.ASK, out)
                self.assertEqual(rc, 0, out)
                self.assertIn(f"All packages are up to date ({CURRENT})", out)
                self.assert_untouched(path)
                self.assertEqual([r["python"] for r in jsonl(self.history)],
                                 [str(self.pip_script)])

    def test_interrupting_the_prompt_exits_130(self):
        # SIGTERM takes the Ctrl-C path, and unlike SIGINT it is not ignored
        # when the suite itself was started in the background.
        path = self.interp("3.90", 12, outdated=[pip_pkg("foo")])
        rc, out = self.pak_tty("--ascii", "--no-uv", replies=[(self.ASK, signal.SIGTERM)])
        self.assertIn(self.ASK, out)
        self.assertEqual(rc, 130, out)
        self.assert_untouched(path)
        self.assertEqual([r["exit_code"] for r in jsonl(self.history)], [130])

    def test_flags_that_mean_unattended_are_never_prompted(self):
        path = self.interp("3.90", 12, outdated=[pip_pkg("foo")])
        for flag in ("-y", "-q", "--check-only", "--dry-run", "--summary-json"):
            with self.subTest(flag=flag):
                rc, out = self.pak_tty("--ascii", "--no-uv", flag, replies=[(self.ASK, "y\n")])
                self.assertEqual(rc, 0, out)
                self.assertIn("only checked", out)
                self.assertNotIn(self.ASK, out)
                self.assert_untouched(path)

    def test_no_prompt_unless_both_ends_are_a_terminal(self):
        path = self.interp("3.90", 12, outdated=[pip_pkg("foo")])
        with open(self.tmp / "stdout", "w+") as stdout:
            rc, _ = self.pak_tty("--ascii", "--no-uv", stdout=stdout,
                                 replies=[(self.ASK, "y\n")])
            stdout.seek(0)
            out = stdout.read()
        self.assertEqual(rc, 0, out)
        self.assertIn("only checked", out)
        self.assertNotIn(self.ASK, out)
        self.assert_untouched(path)

    def test_no_prompt_when_something_is_outdated(self):
        self.fake_pip([pip_pkg("foo")], packages=2)
        path = self.interp("3.90", 12, outdated=[pip_pkg("elsewhere")])
        rc, out = self.pak_tty("--ascii", "--no-uv", replies=[("Upgrade these", "n\n")])
        self.assertEqual(rc, 0, out)
        self.assertIn("--python", out)
        self.assertNotIn(self.ASK, out)
        self.assertEqual(self.installs(), [])
        self.assert_untouched(path)


class TestPakProbe(PakCase):
    """Probing runs interpreters nobody chose, so it has to be careful."""

    def setUp(self):
        super().setUp()
        self.fake_pip(packages=2)

    def packages(self, path):
        """The package count --pythons shows for an interpreter."""
        res = self.pak("--pythons", "--ascii")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        line = next((x for x in res.stdout.splitlines() if path in x), "")
        return re.findall(r"\|\s*(\d+)\s*\|", line)

    def test_every_probe_is_audited_on_one_line(self):
        self.interp("3.90", 12)
        self.interp("3.91", 34)
        crash = self.tmp / "pythons" / "crash" / "bin" / "python3"
        crash.parent.mkdir(parents=True)
        crash.write_text(f'#!/bin/bash\necho "$0" >> "{self.probes}"\nexit 9\n')
        crash.chmod(0o755)
        self.pak("--check-only", "--ascii", "--no-uv")
        self.assertIn(str(crash), self.probed())
        audited = re.findall(r"^\[[^\]]+\] AUDIT: (\S+) -I -c .*-> exit (\d+)",
                             self.log_text(".pakman.log"), re.MULTILINE)
        self.assertEqual(sorted(path for path, _ in audited), sorted(self.probed()))
        self.assertEqual({path for path, rc in audited if rc == "9"}, {str(crash)})

    def test_json_py_planted_in_the_working_directory_is_not_run(self):
        # A real interpreter, so leaving out -I would really import the trap.
        venv = self.tmp / "realvenv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True,
                       env=self.env(), capture_output=True)
        trap, sprung = self.tmp / "trap", self.tmp / "sprung"
        trap.mkdir()
        for name in ("json", "site", "sysconfig", "importlib"):
            (trap / f"{name}.py").write_text(f"open({str(sprung)!r}, 'w').close()\n")
        python = str(venv / "bin" / "python")
        subprocess.run([python, "-c", "import json"], cwd=trap, capture_output=True,
                       env=self.env())
        self.assertTrue(sprung.exists())  # the control: the trap works
        sprung.unlink()
        self.globs = [python]
        self.fake_uv()
        for args in (("--pythons",), ("--check-only",), ("--check-only", "--python", python)):
            with self.subTest(args=args):
                res = self.pak(*args, "--ascii", cwd=trap)
                self.assertFalse(sprung.exists(), "a probe imported from the working directory")
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn(f"AUDIT: {python} -I -c", self.log_text(".pakman.log"))

    def test_script_is_valid_python_3_9(self):
        self.interp("3.90", 12)
        self.pak("--pythons", "--ascii")
        self.assertTrue(self.probe_script.exists(), "nothing was probed")
        ast.parse(self.probe_script.read_text(), feature_version=(3, 9))

    def test_packages_are_counted_once_each_including_the_user_site(self):
        path = self.interp("3.90", ["one", "two"], user_packages=["two", "three", "four"])
        self.assertEqual(self.packages(path), ["4"])

    def test_a_venv_does_not_see_the_user_site(self):
        path = self.interp("3.90", ["one", "two"], venv=True, user_packages=["three", "four"])
        self.assertEqual(self.packages(path), ["2"])

    def test_a_hung_interpreter_is_given_fifteen_seconds_and_skipped(self):
        path = self.interp("3.90", 12)
        hung = self.tmp / "pythons" / "hung" / "bin" / "python3"
        hung.parent.mkdir(parents=True)
        hung.write_text(f'#!/bin/bash\necho "$0" >> "{self.probes}"\nsleep 60\n')
        hung.chmod(0o755)
        limits = self.tmp / "limits"
        res = self.pak("--check-only", "--ascii", "--no-uv", patch=textwrap.dedent(f"""\
            real_run = m.run
            def impatient(ctx, cmd, **kwargs):
                if cmd[1] == "-I":
                    with open({str(limits)!r}, "a") as fh:
                        fh.write(f"{{kwargs.get('timeout')}}\\n")
                    kwargs["timeout"] = 2
                return real_run(ctx, cmd, **kwargs)
            m.run = impatient
            """))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(str(hung), self.probed())
        self.assertIn("only checked", res.stdout)
        self.assertIn(path, self.probed())
        self.assertEqual({float(x) for x in limits.read_text().split()}, {15.0})


if __name__ == "__main__":
    unittest.main()
