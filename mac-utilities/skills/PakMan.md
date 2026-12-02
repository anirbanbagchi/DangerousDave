# PakMan

A graphical, fast, careful Python package updater built on pip: boxed tables
and a live progress bar, batch upgrades with per-package fallback, rollback
snapshots, new-versus-pre-existing dependency conflict detection, an instance
lock, and a full audit log.

## Usage

```bash
python3 PakMan.py [OPTIONS]
```

PakMan works on one interpreter per run: by default the one that runs it, or the
one named with `--python`. Each Python version has its own packages, so "up to
date" refers to that interpreter only. A virtualenv is not required. To update
one, pass its directory (`--python path/to/venv`) or run PakMan with its Python
(`path/to/venv/bin/python PakMan.py`). See
[Choosing the Interpreter](#choosing-the-interpreter).

## Options

### Selection

| Flag | Default | Description |
| --- | --- | --- |
| `-y`, `--yes` | `false` | Auto-approve all upgrades without prompting |
| `-i`, `--interactive` | `false` | Pick packages from the numbered table (mutually exclusive with `-y`) |
| `--exclude PKG [PKG ...]` | — | Skip packages; case-insensitive globs (e.g. `--exclude 'boto*'`) |
| `--only PKG [PKG ...]` | — | Upgrade only these packages; case-insensitive globs |
| `--python TARGET` | the interpreter running PakMan | Work on another interpreter: a path, a virtualenv directory, or a version such as `3.14` |

### Behaviour

| Flag | Default | Description |
| --- | --- | --- |
| `--check-only` | `false` | List outdated packages and exit (exit 3 if any found); read-only, so no lock and no `--upgrade-pip` |
| `--dry-run` | `false` | Print commands that would run without executing them |
| `--upgrade-pip` | `false` | Upgrade pip itself first (a failure here no longer aborts the run) |
| `--pre` | `false` | Include pre-release versions when finding and installing upgrades (the outdated check uses pip, since `uv pip list` cannot) |
| `--only-binary` | `false` | Refuse source distributions (no sdist build code executes) |
| `--require-venv` | `false` | Refuse to run unless the target interpreter is a virtual environment |
| `--audit` | `false` | Run `pip-audit` after upgrading (skipped if not installed) |
| `--no-rollback` | `false` | Skip writing the rollback snapshot file |
| `--no-batch` | `false` | Skip the batch attempt; go straight to per-package upgrades |
| `--no-lock` | `false` | Allow concurrent PakMan runs (skips the instance lock) |
| `--no-config` | `false` | Ignore `~/.pakmanrc.json` |
| `--export FILE` | — | Run `pip freeze` after upgrading and save to FILE |
| `--notify` | `false` | Send a macOS notification when the run finishes |

### Performance

| Flag | Default | Description |
| --- | --- | --- |
| `--uv` | `false` | Use uv for the installs too, not just the outdated check (pip is used where uv cannot see every package) |
| `--no-uv` | `false` | Don't use uv at all, even if installed |
| `--jobs N` | `6` | Parallel wheel-prefetch workers (1–16) |
| `--no-prefetch` | `false` | Don't pre-download wheels in parallel |
| `--retries N` | `2` | Attempts per package before it is marked failed (min: 1) |
| `--timeout SECS` | `600` | Timeout per package (batch gets timeout × package count) |

### Output

| Flag | Default | Description |
| --- | --- | --- |
| `--color {auto,always,never}` | `auto` | Colorise output |
| `--ascii` | `false` | ASCII-only output — no box drawing or emoji |
| `-q`, `--quiet` | `false` | Print only warnings and errors (including any failed step) |
| `-v`, `--verbose` | `false` | Echo raw pip output instead of progress indicators; failure reasons are still captured |
| `--json` | `false` | Output the **outdated package list** as JSON and exit, after `--only`/`--exclude` |
| `--summary-json` | `false` | Print a machine-readable **run summary** to stdout when the run ends |
| `--log-json` | `true` | Append a JSON record per run to `~/.pakman_history.jsonl` (on by default) |
| `--no-log-json` | `false` | Do not record this run in the history file |
| `--history [N]` | `15` | Show the last N recorded runs and exit |
| `--rollbacks` | `false` | List the rollback snapshots on disk and exit |
| `--pythons` | `false` | List the interpreters found on this machine, with their package counts, and exit |
| `--version` | — | Print the version and exit |

`--json` and `--summary-json` are different things: the first dumps what is
outdated and exits without upgrading, the second reports what a completed run
did. Both move the human-readable UI to stderr so stdout stays parseable.
`--json` alone exits `0`; add `--check-only` to get exit `3` when something is
outdated.

## Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Success — nothing to do, or all upgrades succeeded |
| `1` | Fatal error (non-TTY without `-y`, `--require-venv` outside a venv, a `--python` target that is missing or not a working Python, lock held, unreadable outdated list) |
| `2` | Run completed but one or more packages failed |
| `3` | `--check-only` found outdated packages |
| `130` | Interrupted with Ctrl-C or SIGTERM |

A run that introduces new dependency conflicts still exits `0` — no package
*failed*. The conflicts are reported in the summary, the log, and the JSON
record. The same goes for a package the resolver held back.

## Examples

```bash
# Standard interactive upgrade
python3 PakMan.py

# Pick exactly which packages to upgrade from the numbered table
python3 PakMan.py -i

# Auto-approve, skip all boto packages, notify on completion
python3 PakMan.py -y --exclude 'boto*' --notify

# Much faster: let uv do the installs as well as the outdated check
python3 PakMan.py -y --uv

# Preview outdated packages only (exit 3 if any found)
python3 PakMan.py --check-only

# See which Pythons are installed and how many packages each has
python3 PakMan.py --pythons

# Update the packages of another Python version
python3 PakMan.py --python 3.14

# Update a specific virtualenv (either form)
python3 PakMan.py --python ~/projects/api/.venv -y
~/projects/api/.venv/bin/python PakMan.py -y

# Dry run — see exactly what would run, nothing executed
python3 PakMan.py --dry-run

# Refuse to touch anything outside a venv, and refuse source builds
python3 PakMan.py --require-venv --only-binary -y

# Upgrade, then audit for known vulnerabilities and export a freeze
python3 PakMan.py -y --audit --export requirements.lock

# Cron-friendly: quiet, auto-approve (each run is recorded in the JSON history)
python3 PakMan.py -y -q

# Feed the outdated list to another tool
python3 PakMan.py --json | jq -r '.[].name'

# Feed the run result to another tool
python3 PakMan.py -y --summary-json | jq '.new_conflicts'

# Review recent runs and available rollbacks
python3 PakMan.py --history 30
python3 PakMan.py --rollbacks
```

## Features

### Graphical Terminal Output

Outdated packages are rendered as a box-drawn, column-aligned table:

```text
╭───┬───────────┬─────────┬────────┬───────╮
│ # │ Package   │ Current │ Latest │ Type  │
├───┼───────────┼─────────┼────────┼───────┤
│ 1 │ idna      │ 3.3     │ 3.19   │ wheel │
│ 2 │ packaging │ 23.0    │ 26.3   │ sdist │
╰───┴───────────┴─────────┴────────┴───────╯
```

`sdist` is highlighted because a source distribution *builds on install* —
arbitrary code from the package runs on your machine. `--only-binary` refuses
them outright.

During the per-package phase a live progress bar sits at the bottom of the
terminal with a spinner, counts, and elapsed time, while finished packages
scroll above it:

```text
  ✔ flake8                       6.0.0 → 7.3.0 (1.3s)
  ✖ six                          ERROR: No matching distribution found
  ⠹ ████████████░░░░░░░░░░░░░░░░  2/6 0m 21s  packaging
```

The run ends in a summary panel with counts, the installer used, the rollback
file, and elapsed time.

Column arithmetic is done in terminal *columns*, not characters: emoji and CJK
text are double-width, and combining marks, variation selectors and joiners take
no space at all. Borders line up whatever a package name contains, and
truncation never splits a double-width character in half.

Everything degrades on its own. A non-TTY, `NO_COLOR`, `TERM=dumb`, or a
non-UTF-8 stream drops colors, the live line, or the box-drawing characters
independently — the content is never lost, and output that is not going to a
terminal is not clipped to a width. A reader that closes the pipe early
(`| head`) neither aborts the run nor changes its exit code. `--color` and
`--ascii` force the
decision, `--quiet` prints only warnings and errors, and `--verbose` streams
raw pip output instead of the progress display.

### New vs. Pre-existing Dependency Conflicts

A `pip check` baseline is taken *before* the upgrades — concurrently with the
outdated query, so it costs nothing — and compared against a `pip check` after
them. The run then reports only the conflicts **it introduced**, points at the
rollback file that undoes them, and separately notes any pre-existing conflicts
it resolved:

```text
  ✖ 1 new dependency conflict(s) introduced by this run
  ⚠ flake8 6.0.0 has requirement pycodestyle<2.11.0,>=2.10.0, but you have pycodestyle 2.14.0.
  undo with: ~/projects/api/.venv/bin/python -m pip install -r ~/.pakman_rollback_20260912_102004.txt
```

A conflict that was already there before you started is not reported as though
you caused it. If the check itself cannot run, the run says so rather than
reporting a healthy environment, and the JSON record sets
`dependencies_verified` to `false`.

### Held-Back Packages

pip exits `0` when the resolver keeps a package where it is, because of another
package's requirements or a constraints file. After installing, PakMan compares
installed versions against the starting ones, so those packages are listed as
**held back** (`held_back` in the JSON record) and not counted as upgraded.

### Editable Installs

Editable installs are left out of the outdated list entirely (`--exclude-editable`).
`install --upgrade` would otherwise replace a working copy with whatever PyPI
has under that name.

### Batch Upgrade with Per-Package Fallback

Everything is first attempted in a single resolver run — dramatically faster
than N runs, and the only way the resolver can satisfy packages that constrain
each other. If the batch fails, PakMan falls back to upgrading each package
individually so a single bad package cannot block the rest, and the failure is
attributed to the package that actually caused it. The exception is an error
about the environment itself (externally managed, read-only filesystem): nothing
can install there, so every package is reported as failed without N more attempts.

### uv

When `uv` is on `PATH` it is used for the outdated check by default (it is far
faster than `pip list --outdated`). `--uv` additionally routes the *installs*
through `uv pip install`, which is typically several times faster than pip.
`--no-uv` disables it entirely.

uv reads only the interpreter's own `site-packages`. Outside a virtualenv it
misses packages that pip sees: those in the user site (`pip install --user`) and
the system packages of Apple's `/usr/bin/python3`. So outside a virtualenv PakMan
first compares uv's package list with pip's. If pip lists a package that uv does
not, or either list cannot be read, pip is used for both the outdated check and
the installs. A note says how many packages uv cannot see; with `--uv` it is a
warning. The comparison is skipped inside a virtualenv, with `--no-uv`, and where
there is no pip.

A venv created by uv has no pip. PakMan detects that and uses uv for everything:
the outdated check, installs, the dependency check, and `--export`. With neither
pip nor uv it exits 1 and says so.

### Pipelined Parallel Prefetch

On the per-package path, wheels are downloaded on a thread pool (`--jobs`,
default 6) *while* installs run, not merely before them. Downloads are
submitted in install order and the install loop waits only on the future for
the package it is about to install, so the download of package N+1 overlaps the
installation of package N. Skipped automatically under `--uv` (uv resolves and
downloads in parallel already, and does not read pip's cache).

### Single-Instance Lock

An `flock` on `~/.pakman.lock` refuses to start a second run while one is in
progress. Two pip processes writing the same `site-packages` is the classic way
to end up with a half-installed distribution and no way to tell which run did
it. `--no-lock` overrides; `--dry-run`, `--check-only` and `--json` never take
the lock, because they only read. If the lock file
cannot be created at all, the run continues with a warning rather than
refusing.

### Per-Package Retries, Timeouts, and Backoff

Each package gets up to `--retries N` attempts with exponential backoff (1s,
2s, 4s…), and a `--timeout` (default 600s) per attempt. Errors that will fail
identically every time — "No matching distribution found", an
externally-managed environment, a read-only filesystem — are not retried at all.

### Choosing the Interpreter

Each Python version has its own set of packages, and so does each virtualenv.
PakMan checks one interpreter per run, so "up to date" describes that one and no
other; the panel names its version. After a newer Python is installed, `python3`
usually means that one, which starts almost empty, while your packages stay with
the older version. Not being in a virtualenv is not the cause of that, and a
virtualenv is not required.

`--python TARGET` picks the interpreter. `TARGET` is one of:

- a path to an interpreter: `--python /usr/bin/python3`
- a virtualenv directory, for its `bin/python`: `--python ~/projects/api/.venv`
- a version of two or three numbers (`3.14` or `3.14.2`), looked up among the
  discovered interpreters and compared number by number, so `3.1` never matches
  3.14. If several match, one that is not externally managed is preferred.

Anything that is not a version is treated as a path: a bare name such as
`python3.14` is not searched for on `PATH`.

Everything then applies to the target: the pip, uv and `pip-audit` commands, the
rollback snapshot and its undo command, the virtualenv and PEP 668 checks, and
the `python` field of the JSON record. Symlinks in the path are not resolved,
because a virtualenv's Python is a symlink to its base interpreter. A target that
is missing, not executable, or not a working Python exits 1.

`--pythons` lists the interpreters PakMan can find, newest first, with version,
package count (user-site packages included), status (`current`, `externally
managed`, `no pip`) and path. `current` is the interpreter PakMan would work on;
it gets its own row if discovery does not find it. `--pythons` is read-only: it
takes no lock, asks nothing, and is not recorded in the history. It always prints
a table, even with `--json`.

Discovery looks only in fixed install locations: python.org framework builds,
`/opt/homebrew/bin`, `/usr/local/bin`, pyenv and uv. It never searches `PATH`,
whose entries can be hijacked. Anything elsewhere, such as a virtualenv or Apple's
`/usr/bin/python3`, has to be given as a path.

When `--python` is not set, on the command line or in the config file, and the
interpreter is not a virtualenv, PakMan also looks for another Python that holds
more packages, is not externally managed, and can be updated with pip or uv:

- If nothing is outdated (and `--only`/`--exclude` hid nothing), a warning names
  the Python that was checked and its package count, then each other Python with
  the `--python` option that selects it. On a terminal, PakMan then asks
  `Check Python 3.14 (120 packages) instead? (y/N)`. Yes checks that one, with the
  usual confirmation before any upgrade; anything else ends the run as normal.
- If something is outdated, a single note follows the table, with no question.

The question is not asked with `-y`, `-q` (which prints only the warning),
`--check-only`, `--dry-run` or `--summary-json`, and `--json` skips the search
altogether. PakMan never upgrades an interpreter you did not choose: `-y` never
switches.

PakMan upgrades packages where they are. To copy them to another Python, use
[PakLibMigrate](PakLibMigrate.md).

### Environment Awareness

When the target interpreter is not a virtualenv, a warning names it;
`--require-venv` turns that into a refusal (exit 1). PEP 668
externally-managed interpreters (Homebrew and system Pythons) are detected and
called out by name, because pip will refuse to install into them.

### Rollback Snapshots

Before upgrading, current versions are pinned to
`~/.pakman_rollback_YYYYMMDD_HHMMSS.txt` (mode 0600), keeping the 5 newest.
Undo any run with `<python> -m pip install -r <file>`, where `<python>` is the
interpreter that was upgraded (`uv pip install --python <python> -r <file>` if it
has no pip). The run prints the exact command, and the `python` field of its JSON
record names the interpreter. `--rollbacks` lists what is available, ending with
the same `<python> -m pip` command. `--no-rollback` skips the snapshot.

### Vulnerability Audit and Freeze Export

`--audit` runs `pip-audit` after upgrading, detecting its absence by looking
for the module rather than by matching an error string. `--export FILE` writes
a `pip freeze` of the resulting environment.

### Security Hardening

- Package names are validated against PEP 508 naming rules before reaching any
  subprocess.
- Other interpreters are looked for only in fixed install locations, never on
  `PATH`, and are probed with `python -I`, so a file planted in the current
  directory is never imported.
- The log, history, lock, and rollback files are all created mode `0600`.
- Notification text is escaped before reaching `osascript`.
- Subprocesses get no inherited stdin and no controlling terminal, and
  `PIP_NO_INPUT=1` is set, so pip never stops to ask a question there is nothing
  to answer with.
- Each subprocess leads its own process group. A timeout or interrupt sends
  SIGTERM to the whole group and SIGKILL after 5 seconds, so no build process
  survives to keep writing to `site-packages`.

### Audit Log and JSON History

*Every* subprocess call — not only upgrades — writes an `AUDIT:` line with the
exact shell-quoted command, its exit code, and its duration to `~/.pakman.log`.
The log rotates at 2 MB, keeping 3 generations, all at mode 0600.

By default each run also appends one structured record (interpreter, outdated,
upgraded, held back, failures, excluded, conflicts, new conflicts, rollback path, installer, elapsed,
exit code) to `~/.pakman_history.jsonl` (mode 0600), trimmed to the newest 500 runs.
Every run that gets past the outdated check adds one, `--check-only` included;
`--dry-run`, `--json` and `--pythons` never do. Turn recording off for one run
with `--no-log-json`, or for every run with `"log_json": false` in the config
file; `--log-json` on the command line turns it back on over that setting.
`--history` renders those records as a table. `dry_run` is `true` in the
`--summary-json` record when nothing was executed, in which case `upgraded` is
empty.

### Config File

`~/.pakmanrc.json` supplies defaults for any of `exclude`, `only`, `python`,
`pre`, `only_binary`, `require_venv`, `audit`, `no_uv`, `uv`, `no_rollback`,
`no_batch`, `no_prefetch`, `notify`, `jobs`, `retries`, `timeout`, `log_json`,
`color`, `ascii`, and `export`. Command-line flags override it, so `--no-uv`
beats a configured `uv`, `--python` beats a configured `python`, and `--only foo`
beats `foo` in the configured `exclude` list; unknown or mistyped keys warn and
are ignored; `--no-config` skips the file entirely.

`python` is a string and takes the same values as `--python` (`"python": "3.14"`).
It is ignored, with a note, when PakMan is run with a virtualenv's Python, because
that virtualenv was chosen on purpose; `--python` on the command line still wins.

```json
{
  "exclude": ["boto*", "awscli"],
  "uv": true,
  "notify": true
}
```

### Clean Interrupts and Cron Safety

Ctrl-C, SIGTERM or SIGHUP mid-upgrade stops every running subprocess, prints
"N upgraded, N failed, N not attempted", cancels pending downloads, and exits
130. A signal the tool was started with ignored (`nohup`) stays ignored. In a non-TTY session (cron, launchd)
without `-y`, the tool exits 1 immediately instead of hanging on the prompt.

### macOS Notifications

`--notify` sends a native notification on completion via `osascript`, reporting
upgrades, failures, or new conflicts. Silently skipped off macOS.

## Files

| Path | Purpose |
| --- | --- |
| `~/.pakman.log` | Timestamped run log with per-command AUDIT lines (mode 0600, rotates at 2 MB × 3) |
| `~/.pakman_history.jsonl` | One JSON record per run, on by default; off with `--no-log-json` or `"log_json": false` (mode 0600, newest 500 kept) |
| `~/.pakman.lock` | Single-instance `flock` held for the duration of a run |
| `~/.pakmanrc.json` | Optional defaults for command-line flags |
| `~/.pakman_rollback_*.txt` | Version snapshots (5 newest kept); restore with `<python> -m pip install -r <file>` |

## Requirements

- Python 3.10+ to run PakMan, standard library only
- pip available as `python -m pip` in the target interpreter, or `uv` on `PATH` for an environment without pip
- macOS for `--notify` (`osascript`); the lock requires a POSIX `flock`
- Optional: [`uv`](https://github.com/astral-sh/uv) for the fast outdated check and `--uv` installs
- Optional: `pip-audit` for `--audit`
