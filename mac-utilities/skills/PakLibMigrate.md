# PakLibMigrate

Copies the Python packages of one interpreter (the source) to another (the
target), for example from 3.14 to a newly installed 3.15. The source is only
read. The target is changed only after a plan, a rehearsal in a throwaway
virtualenv (`--no-rehearsal` skips it) and a confirmation (`-y` skips it), using the
same files that were rehearsed, and `--undo` reverses a run.

A new Python starts almost empty, and copying `site-packages` across does not
work: compiled packages are built for one Python version. `pip freeze` piped into
`pip install -r` stops at the first package that has no release for the new Python,
pins dependencies that should follow it, and builds source packages (which runs
their code) without asking. PakLibMigrate works out which packages can be installed
on the target and at which version, says why the others cannot, and installs the
rest.

## Usage

```bash
python3 PakLibMigrate.py [OPTIONS]
```

Each run copies from one interpreter to one other. Either can be a global Python or
a virtualenv. Without `--to`, the target is the Python that runs the script.

## Requirements

- Python 3.10+ to run PakLibMigrate, standard library only
- Source: Python 3.8+. It needs no pip
- Target: Python 3.8+. Its own pip is used if it is 23.0 or newer (23.0.1 for an
  externally managed target); otherwise a temporary virtualenv supplies one
- Access to the package index, or a local directory of wheels
- A POSIX `flock` for the lock (so not Windows); macOS for `--notify` (`osascript`)
- Optional: `uv` on `PATH`, used only to make that temporary virtualenv where the
  target's Python cannot

## Quick Start

```bash
# 1. Which Pythons are there, and how many packages has each?
python3 PakLibMigrate.py --pythons

# 2. What can be migrated? Installs, builds and imports nothing (exit 3 if any)
python3 PakLibMigrate.py --from 3.14 --to 3.15 --check-only

# 3. Migrate: plan, rehearsal, confirmation, install, verification
python3 PakLibMigrate.py --from 3.14 --to 3.15

# 4. Reverse it, if something is wrong
python3 PakLibMigrate.py --undo
```

Migrating into a new virtualenv instead leaves the global 3.15 as it is:

```bash
python3 PakLibMigrate.py --from 3.14 --to 3.15 --new-venv ~/envs/work315
```

## How a Run Works

| Stage | What happens | Can change the target |
| --- | --- | --- |
| 1. Interpreters | Source and target are found and described by a short `python -I` script. A target that cannot be installed into is refused here | no |
| 2. Inventory | One `python -I` script on each side reads package metadata: versions, dependencies, editable and URL installs | no |
| 3. Selection | `--scope`, `--only`, `--exclude` and `--include` decide what to migrate | no |
| 4. Compatibility | pip is asked what it would install from wheels, for each package and then for all of them together. Packages that stand in the way are found and set aside, each with a reason | no |
| 5. Plan | A table of the selected and skipped packages: source version, target version, and how it gets there or why it cannot. `--check-only`, `--json` and `--dry-run` stop here | no |
| 6. Builds | Packages with no wheel are built, if the [build policy](#builds-and-code-execution) allows it | no |
| 7. Files | Every file is downloaded, checked against the hash the index gives, and locked by SHA-256. Disk space is checked | no |
| 8. Rehearsal | The locked files are installed offline in a throwaway virtualenv, checked with `pip check`, and imported | no |
| 9. Install | After a confirmation, a rollback file is written and the same files are installed offline with the same pip options. `--editables` come last | **yes** |
| 10. Verification | Installed versions, new dependency conflicts, and what became of every package on the source | no |

Until the confirmation (or stage 9, with `-y`) the run writes only to a temporary
directory (mode 0700, removed at the end), its own log and history, and the files
named by `--wheelhouse` and `--lock-file`. Stopping it before stage 9 leaves the
target as it was. If the target changed while the run was being prepared, the run
stops with exit 1.

A package that fails at any stage is dropped, the rest go on, and the run exits 2.
`--strict` changes nothing instead.

### What the Summary Accounts For

| Outcome | Meaning |
| --- | --- |
| Migrated | Selected, and installed at the planned version |
| Dependencies | Installed because a migrated package needs them |
| Already there | Selected, and the target already has a version that will do |
| Skipped | Left out by rule, with the reason |
| Not selected | Left out by `--only`, `--exclude` or your choice in `-i` |
| Failed | Selected, but could not be migrated, with the reason |
| No longer needed | A dependency on the source that nothing on the target needs |
| Lost | A dependency on the source that only a package that failed or was skipped needs |
| Missing | A package that something on the target needs and the target does not have. Include it with `--include NAME` |

Commands left for you to run are printed, never run: `pip install -e` for editable
projects, the URLs of packages that were installed from one (credentials hidden),
`playwright install`, and `ipykernel install`.

## Options

### Selection

| Flag | Default | Description |
| --- | --- | --- |
| `--from SRC` | asks on a terminal | Interpreter to copy from: a path, a virtualenv directory, or a version such as `3.14` |
| `--from-file FILE` | — | Read `name` and `name==version` lines instead of an interpreter (not with `--from`) |
| `--to DST` | the Python running the script | Interpreter to copy to, in the same forms |
| `--new-venv DIR` | — | Create a virtualenv at DIR from the `--to` Python and migrate into that. DIR must not exist, or be empty |
| `--scope {top,requested,all}` | `top` | Which packages to select. See [Choosing Packages](#choosing-packages) |
| `--only PATTERN [PATTERN ...]` | — | Migrate only these; case-insensitive globs |
| `--exclude PATTERN [PATTERN ...]` | — | Leave these out; case-insensitive globs |
| `--include PATTERN [PATTERN ...]` | — | Put back pip/setuptools/wheel, obsolete backports, and dependencies |
| `-y`, `--yes` | `false` | Migrate without asking |
| `-i`, `--interactive` | `false` | Pick packages from a numbered table (not with `-y`, `-q` or `--json`) |

### Versions

| Flag | Default | Description |
| --- | --- | --- |
| `--versions {min,compatible,exact,latest}` | `min` | See [Version Policies](#version-policies) |
| `--spec SPEC` | — | Specifier for one package, such as `'numpy<3'`, in place of the policy (repeatable) |
| `--constraint FILE` | — | Constraints file for pip's resolver (repeatable) |
| `--pre` | `false` | Allow pre-releases |
| `--allow-downgrade` | `false` | Let packages already on the target be replaced by older versions |

### Builds

| Flag | Default | Description |
| --- | --- | --- |
| `--builds {ask,allow,never}` | `ask` | What to do with packages that have no wheel. See [Builds and Code Execution](#builds-and-code-execution) |
| `--allow-build NAME [NAME ...]` | — | Allow these to be built whatever `--builds` says; case-insensitive globs |
| `--direct-urls` | `false` | Also migrate packages installed from version control or a URL |
| `--editables` | `false` | Also `pip install -e` the editable projects, after everything else |

### Safety

| Flag | Default | Description |
| --- | --- | --- |
| `--no-rehearsal` | `false` | Skip the trial install, its `pip check` and the imports |
| `--no-import-check` | `false` | Rehearse, but import nothing |
| `--strict` | `false` | Change nothing if any selected package cannot be migrated (exit 2) |
| `--require-venv` | `false` | Refuse a target that is not a virtualenv (exit 1) |
| `--break-system-packages` | `false` | Allow an externally managed (PEP 668) target |
| `--user` | `false` | Install into the target's user site (not with a virtualenv target) |
| `--wheelhouse DIR` | temporary | Keep the files in DIR and reuse them |
| `--no-lock` | `false` | Allow concurrent PakLibMigrate runs |
| `--no-config` | `false` | Ignore `~/.paklibmigraterc.json` |
| `--notify` | `false` | Send a macOS notification when a run that can change something ends |

### Modes

| Flag | Default | Description |
| --- | --- | --- |
| `--check-only` | `false` | Show the plan and exit (exit 3 if there is something to migrate) |
| `--json` | `false` | Print the plan as JSON on stdout and exit, with the same exit codes |
| `--dry-run` | `false` | Show the plan and the commands a real run would use |
| `--export FILE` | — | Write the requirements list to FILE and exit. Offline, and needs no target |
| `--lock-file FILE` | — | Also write the resolved versions, with hashes, to FILE |
| `--undo [FILE]` | the newest | Reverse a run. **Changes the target** |
| `--rollbacks` | `false` | List the rollback files and exit |
| `--pythons` | `false` | List the interpreters found and exit |
| `--history [N]` | `15` | Show the last N recorded runs and exit |
| `--version` | — | Print the version and exit |

### Performance

| Flag | Default | Description |
| --- | --- | --- |
| `--jobs N` | `8` | Parallel checks, downloads and imports (1–16) |
| `--retries N` | `2` | Attempts per network step (min: 1). Only network trouble is retried |
| `--timeout SECS` | `600` | Timeout per package. A pip call for a whole set gets this plus 20 seconds per package |

### Output

| Flag | Default | Description |
| --- | --- | --- |
| `--color {auto,always,never}` | `auto` | Colorise output |
| `--ascii` | `false` | ASCII-only output: no box drawing or emoji |
| `-q`, `--quiet` | `false` | Print only warnings, errors and questions |
| `-v`, `--verbose` | `false` | Stream raw pip output instead of progress indicators |
| `--summary-json` | `false` | Print a JSON run summary on stdout when the run ends |
| `--log-json` | `true` | Append a JSON record per run to `~/.paklibmigrate_history.jsonl` (on by default) |
| `--no-log-json` | `false` | Do not record this run in the history file |

`--json` and `--summary-json` move the human-readable output to stderr so stdout
stays parseable. `--check-only`, `--json`, `--dry-run` and `--export` take no lock,
ask for no confirmation and change nothing on either side; the log is still written.
Flag names cannot be abbreviated.

## Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Success, nothing to do, or you said no |
| `1` | Fatal error: usage error, no terminal and no `-y`, source or target that cannot be used, index unreachable, lock held, not enough disk space |
| `2` | Completed, but one or more selected packages were not migrated, or new dependency conflicts remain |
| `3` | `--check-only` or `--json` found something to migrate |
| `130` | Interrupted with Ctrl-C or SIGTERM |

- Exit 3 is an answer, not an error. It wins over 2: `--check-only` exits 3 if
  anything can be migrated or built, 2 if nothing can and something selected has a
  problem, 0 otherwise. Skipped packages do not count.
- `--dry-run` exits 2 if a selected package cannot be migrated, otherwise 0.
- A usage error exits 1. Elsewhere in these utilities argparse exits 2 for that, but
  here 2 means that packages were not migrated.
- `--undo` exits 2 if something could not be undone or a new conflict remains.

## Choosing the Source and Target

`--from` and `--to` take one of:

- a path to an interpreter: `--from /usr/bin/python3`
- a virtualenv directory, for its `bin/python`: `--to ~/projects/api/.venv`
- a version of two or three numbers (`3.14` or `3.14.2`), looked up among the
  discovered interpreters and compared number by number, so `3.1` never matches
  3.14. If several match, a regular build is preferred to a free-threaded one, then
  one that is not externally managed. `3.15t` asks for the free-threaded build

Anything else is treated as a path: a bare name such as `python3.14` is not searched
for on `PATH`. Symlinks are not resolved, because a virtualenv's Python is a symlink
to its base interpreter.

`--pythons` lists the discovered interpreters. Discovery looks only in fixed install
locations: python.org framework builds (free-threaded ones included),
`/opt/homebrew/bin`, `/usr/local/bin`, pyenv and uv. It never searches `PATH`, whose
entries can be hijacked. Anything elsewhere has to be given as a path.

Without `--from`, a run on a terminal proposes the discovered Python with the most
packages (other than the target) and asks. With `-y`, `--json` or no terminal the
source is never guessed: exit 1, with the candidates listed.

The run stops with exit 1 when source and target are the same environment. It also
stops when the target's `site-packages` is not writable or the target is externally
managed, and names the options that help (`--user`, `--new-venv DIR`,
`--break-system-packages`); the read-only modes only warn about that. A target that is
older than the source, free-threaded (`3.15.0t`) or not CPython gets a warning.

`--from-file FILE` reads a freeze or requirements file instead of an interpreter.
Lines of the form `name` or `name==version` are used, all of them whatever `--scope`
says. Anything else (`-e`, URLs, `-r`, other options, hashes, markers, other version
specifiers) is reported as skipped and never executed.

## Choosing Packages

| `--scope` | Selects |
| --- | --- |
| `top` (default) | Packages that nothing else installed on the source needs |
| `requested` | Packages that pip marks as asked for by name |
| `all` | Every package, dependencies included |

With `top` and `requested`, the dependencies follow at whatever versions suit the
target. That is usually what a new Python needs; `all` also carries over dependencies
that the new versions no longer have. Packages that need each other in a circle are
not lost: whatever no top-level package leads to is selected itself.

Skipped, each with its reason in the plan:

- pip, setuptools and wheel, because the target has its own
- obsolete backports of standard library modules, which would shadow the real ones:
  `enum34`, `typing`, `pathlib`, `dataclasses`, `futures`, `asyncio` and similar
- editable installs, unless `--editables`
- packages installed from version control or a URL, unless `--direct-urls`. One whose
  URL holds a password or token, or that came from a local directory, is always skipped
- damaged installs, and names or versions that are not valid

`--include` puts back the first two, and dependencies that the scope leaves out.
`--only numpy` does not select numpy where it is only a dependency: a warning says to
add `--include numpy`.

`--only` and `--exclude` decide what is selected. An excluded package still arrives if
a selected one needs it. `-i` shows the candidates in a numbered table and takes
`1,3,5-7`, `all` or `none`; unlike PakMan's, it is followed by the usual confirmation.

## Version Policies

| `--versions` | For a package at 2.3.1 on the source | Meaning |
| --- | --- | --- |
| `min` (default) | `>=2.3.1` | The newest that fits, never older than on the source |
| `compatible` | `~=2.3.1` | The newest of the same series. A one-part version such as `5` becomes `>=5,<6` |
| `exact` | `==2.3.1` | The same version. Often has no wheel for a new Python, so it has to be built |
| `latest` | no constraint | Whatever pip picks. It may be older than on the source, and the plan says so |

The policy applies to the selected packages. A dependency may arrive older than the
source has it, and the plan lists those.

`--spec 'numpy<3'` replaces the policy for one package; a name that is not selected
gets a warning. `--constraint FILE` limits the versions pip's resolver may choose. Its
lines must be comments or a name with versions (`urllib3<3`, with a marker if you like).
URLs, options and `-r` lines are refused with exit 1, because they could make pip run code
or use another index. A local version label such as `+cu118` is dropped from the
requirement, and the plan says so.

Packages already on the target are left alone if they satisfy the requirement, and stay
within it when another package would move them. `latest` never upgrades them. They
are never replaced by an older version unless `--allow-downgrade` is given, and a
version that another package on the target rules out is not chosen. An editable
install on the target is never replaced.

## Builds and Code Execution

pip can build a package that another one requires by URL, even in a dry run. So while
PakLibMigrate resolves and checks, it runs pip in a Python that refuses to start any other
program (an audit hook), except the `keyring` command line that private indexes may use.
A package that would have to be built for such a URL is dropped, and the rest go on.

Installing a wheel unpacks it. A source package has to be built, and building runs
that package's code on your machine. `--check-only`, `--json`, `--dry-run` and
`--export` build nothing and import nothing: pip is only ever asked for wheels. (Reading
an interpreter starts it, which runs the `.pth` start-up lines of what is already installed
there, as it always does.)

| `--builds` | Packages with no wheel for the target |
| --- | --- |
| `ask` (default) | Listed, and built if you say yes. With `-y` or without a terminal, the same as `never` |
| `allow` | Built |
| `never` | Not migrated (exit 2) |

`--allow-build NAME` allows a package whatever `--builds` says. Packages are built one
at a time (`pip wheel --no-deps --only-binary :all: --no-binary NAME`), so allowing one
does not allow its dependencies, and what the build itself needs comes as wheels. A
build gets `--timeout` seconds. One that fails drops that package, with the first real
error line of its log.

In a real run, package code is run by these:

| What | Off with |
| --- | --- |
| Builds of packages without a wheel | `--builds never` (and `ask`, if you say no) |
| Builds of `--direct-urls` packages, under the same policy | off by default |
| `pip install -e` with `--editables`, which runs the project's build backend | off by default |
| The import check, which imports the selected packages in the rehearsal, and those that fail there once more on the source | `--no-import-check` |
| `.pth` start-up lines that a package installs, whenever the Python that has them starts: in the rehearsal, then on the target | not possible once it is installed |

The rehearsal virtualenv keeps files apart. It is not a sandbox: code that runs there
has your permissions.

`--direct-urls` uses the recorded commit for version control, and the recorded hash
for an archive. `--editables` installs each project from its existing directory, and
the build may write there (an `egg-info` directory, for example). It is installed with
`--no-deps`: what it needs was installed on the source, so it is selected and migrated
like everything else. New dependency conflicts are reported and give exit 2. Editable
projects are not rehearsed.

## Rehearsal and Import Checks

The rehearsal virtualenv is made from the target's Python and also sees what the target
has (system site packages for a global target, a `.pth` file for a virtualenv). The
locked files are installed there with `--no-index --no-deps --require-hashes`, the
options the real install uses.

- `pip check` runs in it. Only conflicts that the target did not have before count, and
  the package that causes one is dropped.
- Each selected package that is to be installed is imported. The module names come from
  its wheel: up to 10 per package, 60 seconds in all, leaving out private modules,
  tests, docs and examples. A package with nothing to import (type stubs) is not checked.
- A module that fails to import there and works on the source is a regression, and the
  package is dropped. If it fails on the source too, that is noted and the package is
  kept; a module the source does not have at all is a regression. With `--from-file` there is no source to compare with, so any failure drops it.

After a drop, the rest is locked again at the same versions and rehearsed again.

An import check is not a test suite. It finds packages that cannot load on the new
Python, not those that behave differently.

## Undo

Before the target changes, the run writes
`~/.paklibmigrate_rollback_YYYYMMDD_HHMMSS.json` (mode 0600, stamped in UTC; the 5 newest are
kept, over all targets). If that cannot be written, nothing is installed.

```bash
python3 PakLibMigrate.py --rollbacks            # list them
python3 PakLibMigrate.py --undo --dry-run       # what would be done
python3 PakLibMigrate.py --undo                 # the newest run
python3 PakLibMigrate.py --undo FILE            # another one
```

Undo uninstalls what the run added and reinstalls the previous versions of what it
changed. It shows the plan and asks first (`-y` skips that), and ends with `pip check`.

- A package that is now at another version than the run installed is left alone, with a
  warning.
- The recorded interpreter must still exist and be the same minor version and build. A
  patch update, such as 3.15.0 to 3.15.1, is fine.
- Previous versions come from the index as wheels, so restoring needs the index. Nothing
  else does. A previous version that was not on the index cannot be restored.
- The rollback file is kept and marked as undone once everything in it is. `--undo` alone
  then takes the newest run that is not undone yet.
- If pip was killed while it was writing a package, files of that package can remain.
- A virtualenv made by `--new-venv` is not deleted. If nothing else is in it, delete it
  yourself.
- A file that others can write to is refused, and every name and version in it is
  validated. A FILE that is not one of your own rollback files, and names an interpreter
  none of them does, needs a yes on a terminal before that interpreter is run.

If the install fails, nothing is removed automatically: a run on a terminal offers the
undo, and others print the `--undo FILE` command. If it is interrupted, pip is left to
finish, because one that is stopped between two packages can leave a package half
installed: for up to two minutes after Ctrl-C, or ten seconds after SIGTERM or SIGHUP. A
second signal stops it at once. The run then says what was installed, prints the undo
command and exits 130. Running the same migration again completes it.

## Wheelhouse, Offline Use and Private Indexes

`--wheelhouse DIR` keeps the downloaded and built wheels and reuses them in later runs.
DIR must belong to you and must not be writable by group or others. A downloaded wheel is
reused only if its hash is the one the index gives, and a built one only if this tool built
it and its hash still matches; it needs no permission to build again. `--direct-urls`
packages are built again each time.

There are no index flags, so no credentials on command lines. Index settings are pip's
own and reach pip unchanged: `pip.conf`, `PIP_INDEX_URL`, `PIP_EXTRA_INDEX_URL`,
`PIP_FIND_LINKS`, `PIP_NO_INDEX`, `PIP_TRUSTED_HOST`, `PIP_CERT`, proxies and keyring.
Offline, from a wheelhouse filled earlier:

```bash
PIP_NO_INDEX=1 PIP_FIND_LINKS=~/wheels \
  python3 PakLibMigrate.py --from 3.14 --to 3.15
```

Settings that would redirect or alter an install (`target`, `prefix`, `user`, `no-deps`,
`pre` and the like) are ignored, from the environment and from `pip.conf`; those found in
`pip.conf` are named in a note. Use the flags instead (`--user`, `--pre`, `--constraint`).

`--export FILE` writes a requirements file with the skipped packages as comments.
`--lock-file FILE` writes `name==version --hash=sha256:...` lines for what is still to be
installed on that target, so not for packages it already has. With neither `-y` nor a
terminal, `--lock-file` implies `--check-only`. Install from it with:

```bash
<python> -m pip install --no-deps --require-hashes -r FILE
```

## New Virtualenvs

`--new-venv DIR` makes a virtualenv from the `--to` Python (or the one running the
script). DIR must not exist or must be empty, and is created after the confirmation;
until then a temporary virtualenv stands in for it. This suits a Homebrew or other
externally managed Python, and a trial: deleting the directory undoes everything, except
what the packages themselves wrote elsewhere.

## Config File

`~/.paklibmigraterc.json` supplies defaults for any of `from`, `to`, `scope`, `only`,
`exclude`, `include`, `versions`, `spec`, `constraint`, `pre`, `allow_downgrade`,
`builds`, `allow_build`, `direct_urls`, `editables`, `no_rehearsal`, `no_import_check`,
`strict`, `require_venv`, `break_system_packages`, `user`, `wheelhouse`, `notify`, `jobs`,
`retries`, `timeout`, `log_json`, `color` and `ascii`.

Command-line flags override it, and a list given there replaces the configured one.
Unknown keys, mistyped values and values that are not a valid choice warn and are ignored.
`to` is ignored, with a note, when PakLibMigrate is run with a virtualenv's Python.
`--no-config` skips the file, which is also how to turn off a configured `true` for one
run.

```json
{
  "versions": "compatible",
  "exclude": ["boto*", "awscli"],
  "wheelhouse": "~/wheels"
}
```

## Files

| Path | Purpose |
| --- | --- |
| `~/.paklibmigrate.log` | Timestamped run log with per-command AUDIT lines (mode 0600, rotates at 2 MB × 3) |
| `~/.paklibmigrate_history.jsonl` | One JSON record per run, on by default (mode 0600, newest 500 kept) |
| `~/.paklibmigrate.lock` | Single-instance `flock` held for the duration of a run |
| `~/.paklibmigraterc.json` | Optional defaults for command-line flags |
| `~/.paklibmigrate_rollback_*.json` | What each run changed (mode 0600, 5 newest kept); reverse with `--undo` |

Files written by `--export` and `--lock-file`, and the wheels in a wheelhouse, are mode
0600 too. These files hold package lists, local paths and project URLs (credentials
hidden).

## Audit Log and History

Every subprocess call writes an `AUDIT:` line with the exact shell-quoted command, its
exit code and its duration to `~/.paklibmigrate.log`, including those that timed out
(exit 124), could not be started (127) or were interrupted (130). `--dry-run` logs the
commands it shows as not executed.

Each run appends one record to `~/.paklibmigrate_history.jsonl`: source, target, scope,
version policy, what was selected, migrated, already there, skipped and failed, conflicts,
import failures, what is no longer needed, the rollback file, elapsed time and exit code.
`--check-only`, `--json`, `--undo`, and runs that stopped or were interrupted are recorded.
`--dry-run`, `--export`, the listing modes, and runs refused before they started (usage
error, no terminal, lock held) are not. `--history` shows the records as a table;
`--no-log-json`, or `"log_json": false` in the config file, turns recording off.

## Scheduling and CI

```bash
# Weekly: has anything new become installable on 3.15? (3 = yes)
python3 PakLibMigrate.py --from 3.14 --to 3.15 --check-only --builds never -q

# Unattended, all or nothing, into a virtualenv
python3 PakLibMigrate.py --from-file freeze.txt --to .venv --require-venv --strict -y

# Why can each package that is left not be migrated?
python3 PakLibMigrate.py --from 3.14 --to 3.15 --json |
  jq -r '.plan[] | select(.how == "problem") | "\(.name): \(.reason)"'
```

Without a terminal and without `-y`, a run that could change something exits 1 at once
instead of waiting for an answer. `-y` never builds (unless `--builds allow` or
`--allow-build`) and never guesses a source. With `--builds ask`,
a package that needs a build counts as something to migrate in `--check-only`; add `-y` or
`--builds never` to see what an unattended run would do. Ctrl-C, SIGTERM and SIGHUP stop
every running subprocess, except a pip that is changing the target (see [Undo](#undo)). A
signal that was ignored at the start (`nohup`) stays ignored.

## Security Notes

- Package names (PEP 508), versions and specifiers (PEP 440) are validated before they
  reach any subprocess, and so are those in pip's reports and in rollback files.
- Every subprocess starts in a new, empty, private directory, with no stdin, in its own
  session, and is stopped as a group. `PYTHONPATH` and similar variables are removed. The
  scripts that read an interpreter run with `python -I -B`, so a planted `json.py` is not
  imported and no `.pyc` files are left behind.
- The install is offline, from local files, with hashes pip checks. The hashes show that
  the installed files are the rehearsed ones and the ones the index described. They do not
  say that a package is trustworthy.
- A package is never installed from a recorded URL that holds credentials, and the
  credentials in URLs are hidden when printed. Notification text is escaped before it reaches `osascript`.
- `sudo` is never used, and the source's `site-packages` is never written to.
- The index sees the names of the packages you migrate, as with any pip install. With a
  private index and a public one, pip takes the highest version from either.

## Limitations

- **Extras are not recorded by pip.** `requests[socks]` is migrated as `requests`. What
  the extra brought in (PySocks) counts as a package that nothing needs, so `top` and
  `all` migrate it and `requested` does not. `--spec 'requests[socks]>=2.32'` asks for it.
- **conda packages** are read from their Python metadata and replaced by wheels from the
  index; packages that are not Python distributions are not seen. Not tested with conda.
- **Only distributions are copied.** Files put into `site-packages` by hand, `.pth` files,
  Jupyter kernels, browsers, models and data downloaded by a package are not.
- **Wheels only, unless you allow builds**, and builds use whatever compilers and headers
  are on the machine.
- **Installs from a local directory** (not editable) cannot be repeated and are skipped.
- **Editable projects** are in the plan with `--editables`, but not in the rehearsal, and
  building one may contact the index. A dependency it gained since it was installed on the
  source is reported by `pip check`, not installed.
- **Every migrated package is marked as requested** by pip, dependencies included, because
  the locked files are named one by one. `--scope requested` from such a target means
  everything.
- **Undo** has the limits listed under [Undo](#undo), and cannot remove what a package
  writes outside `site-packages` when it is imported or built.
- **`--strict` in `--check-only`** does not change the exit code: 3 still means that
  something could be migrated. A warning says that a real run would change nothing, and
  `--json` has `strict_stop`.
- The result fits one target: its Python version, platform and architecture.

## Troubleshooting

| Message | What it means, and what to do |
| --- | --- |
| `needs a source build (allow it with --allow-build NAME)` | The index has no wheel for the target. Wait for one, or allow the build |
| `no version >=X for Python 3.15 (available: ...)` | Only older versions support the target. Try `--spec 'NAME'` or `--versions latest`, which may bring an older one |
| `no version for Python 3.15 (requires Python <3.15)` | The project excludes the target. Look for a newer release, or leave it out |
| `the target has X, which is newer than Y` | Seen with `exact`, `compatible` or `--spec`. Keep it, or use `--allow-downgrade` |
| `conflicts with other selected packages: ...` | No set of versions satisfies both. Loosen one with `--spec`, or `--exclude` it |
| `import NAME failed: ...` | It installs but does not load on the target. `--no-import-check` installs it anyway |
| `the target is externally managed (PEP 668)` | Use `--new-venv DIR` |
| `the target's site-packages is not writable` | Use `--user` or `--new-venv DIR`. Do not use `sudo` |
| `no --from: the interpreter to copy from is never guessed` | Name it; the candidates are listed |
| `the package index cannot be reached` | Check the network and `pip config list`. Nothing was changed |
| `the target changed while this run was being prepared` | Something else installed into it meanwhile. Run it again |
| `Another PakLibMigrate run (pid N) holds ...` | Wait for it. `--no-lock` overrides |
| `--undo: ... is Python 3.16.0 now` | Another Python is at that path now. Uninstall by hand from the list in the rollback file |
| `NAME comes from a URL ...` | Something it needs is fetched from a URL, which pip would build. It is left out |
| `--constraint: ... line N is not a package with versions` | Only plain `name<version` lines are accepted |

`~/.paklibmigrate.log` has the exact pip command behind each of these, and `-v` streams
pip's output.

## Worked Example: 3.14 to 3.15

A 3.14 virtualenv holds pandas, requests with its `socks` extra, rich and docopt. The
output below is from a real run, with long paths shortened and the panels left out.
First, what would happen:

```text
$ python3 PakLibMigrate.py --from ~/envs/work314 --to 3.15 --new-venv ~/envs/work315 --check-only

  ✔ 17 packages on the source, 0 on the target (0.2s)
  ⚠ 4 of 5 packages available as wheels for Python 3.15.0

🔍 Plan: 5 selected packages
╭──────────┬────────┬────────┬─────────────────────────────────╮
│ Package  │ Source │ Target │ How                             │
├──────────┼────────┼────────┼─────────────────────────────────┤
│ pandas   │ 2.3.3  │ 3.1.2  │ wheel                           │
│ PySocks  │ 1.7.1  │ 1.7.1  │ wheel                           │
│ requests │ 2.32.3 │ 2.34.2 │ wheel                           │
│ rich     │ 13.9.4 │ 15.0.0 │ wheel                           │
│ docopt   │ 0.6.2  │ 0.6.2  │ build: needs a source build     │
│ pip      │ 25.2   │        │ skipped: the target has its own │
╰──────────┴────────┴────────┴─────────────────────────────────╯
  4 to migrate, 10 dependencies, 1 to build, 1 skipped
  nothing was changed (5.8s)
```

It exits 3. numpy is not in the table because pandas brings it. `min` takes the newest
version that is not older than the source's, which for pandas is a new major version. If
your code is not ready for it, this is the moment for `--spec 'pandas<3'`, which here needs
a build. The index has no wheel of docopt at all.

The same command without `--check-only` asks about the build, rehearses, and asks again
before it changes anything:

```text
⚠ 1 package must be built from source
    docopt>=0.6.2
  building runs the package's own code on this machine

• Build it? (y/N): y
  ✔ Built docopt 0.6.2 (0.4s)
  ✔ Downloaded 14 files (18.8 MB) (0.8s)

🔄 Rehearsing 15 files in a throwaway venv
  ✔ Installed 15 files (15.4s)
  ✔ No new dependency conflicts (0.6s)
  ✔ 5 packages imported

• Install 5 packages and 10 files they need into ~/envs/work315/bin/python? (y/N): y

  ✔ Created ~/envs/work315 (Python 3.15.0)
  ✔ Rollback file: ~/.paklibmigrate_rollback_20261202_111406.json
  ✔ Installed 15 files (27.0s)
  ✔ 15 packages installed at the planned versions (0.7s)
  no longer needed (dependencies nothing on the target needs): pytz
  the source was not changed
  undo with: python3 PakLibMigrate.py --undo ~/.paklibmigrate_rollback_20261202_111406.json
```

It exits 0. With `-y`, docopt would not have been built: the other four would have been
migrated, with exit 2. `--exclude docopt` makes that exit 0, and `--allow-build docopt`
builds it.

Undo lists what it will do, asks, and takes out all 15:

```text
$ python3 PakLibMigrate.py --undo

• Uninstall 15 and restore 0 packages? (y/N): y
  ✔ Uninstalled (2.6s)
```
