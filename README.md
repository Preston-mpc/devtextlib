# DevTextLib

[![CI](https://github.com/Preston-mpc/devtextlib/actions/workflows/ci.yml/badge.svg)](https://github.com/Preston-mpc/devtextlib/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)

**Lift the developer comments out of a source file into a tidy reference document, leaving a short numbered marker in their place — then put them back whenever you like, byte-for-byte.**

The code stays shorter and easier to skim; every comment lives one click away in a companion file and is never lost. Pure Python standard library, no dependencies.

---

## The idea

Given `inventory.py`:

```python
#!/usr/bin/env python3
# Inventory helper for the warehouse app
import math  # for ceil

def boxes_needed(items, per_box):
    # round up so nothing is left loose
    return math.ceil(items / per_box)  # total boxes
```

`devtextlib extract inventory.py` turns it into:

```python
#!/usr/bin/env python3
# 0.1
import math  # 0.2

def boxes_needed(items, per_box):
    # 0.3
    return math.ceil(items / per_box)  # 0.4
```

…and writes `DevLogs/logs/inventory.py.comments.md`:

```
0.1 - # Inventory helper for the warehouse app
0.2 - # for ceil
0.3 - # round up so nothing is left loose
0.4 - # total boxes
```

`devtextlib restore inventory.py` reconstructs the original exactly. (Notice the shebang stayed put — see [Functional comments](#functional-comments-are-left-alone).)

## Install

```bash
pip install .
```

This installs a `devtextlib` command. You can also just run the single file directly — it has no dependencies:

```bash
python devtextlib.py --help
```

## Usage

```bash
devtextlib extract PATH [PATH ...]      # pull comments out into DevLogs/logs/...
devtextlib restore PATH [PATH ...]      # put them back, exactly
devtextlib status PATH [PATH ...]       # report what's extracted, logged, orphaned
```

A `PATH` can be a file or a folder. By default `extract` edits the file in place and first
saves an untouched copy under `DevLogs/.bak/`.

### Examples

```bash
devtextlib extract app.py                      # one file, in place (backup kept)
devtextlib extract src/ --recursive            # a whole tree
devtextlib extract app.py --copy               # write app.stripped.py, leave app.py alone
devtextlib extract app.py --dry-run            # show what would happen, change nothing
devtextlib extract src/ -r --exclude "*_test.py" --respect-gitignore
devtextlib restore app.py                      # rehydrate the comments
devtextlib status src/ -r                      # overview of a tree
devtextlib status src/ -r --json               # machine-readable
```

### Options

| Option | Applies to | Meaning |
| --- | --- | --- |
| `-r`, `--recursive` | all | recurse into sub-folders |
| `--exclude GLOB` | all | skip paths matching this glob (repeatable) |
| `--respect-gitignore` | all | skip files ignored by a `.gitignore` in the scanned folder |
| `--json` | all | machine-readable output |
| `-q`, `--quiet` | all | print only skips, failures and the summary |
| `--copy` | extract | write `<name>.stripped<ext>` instead of editing the original |
| `--no-backup` | extract | don't write a `.bak` (ignored with `--copy`) |
| `--dry-run` | extract/restore | report without writing anything |
| `--include-directives` | extract | also extract shebangs, encoding lines and tool directives |
| `--force` | extract | re-process an already-extracted file to pick up new comments |

## How it works

Everything DevTextLib generates goes into a `DevLogs/` folder next to the code, so your
source directory stays clean:

```
your-project/
  app.py
  DevLogs/
    logs/
      app.py.comments.md     # the comment reference
    .bak/
      app.py.bak             # untouched backup of the original
```

The reference file is both human-readable and the source of truth for `restore`.

### Safety guarantees

- **Reversible and byte-exact.** `restore` reproduces the original to the byte, including
  mixed/`CRLF`/`LF` line endings and UTF-8 BOMs.
- **Your original is backed up once.** The `.bak` is written on the first extract and never
  overwritten, so a stripped file can't clobber the pristine copy.
- **Re-runs are safe and idempotent.** Markers (`# 0.3`) are recognised and never
  re-extracted. A plain re-run is skipped; `--force` on an unchanged file is a no-op;
  `--force` after you've added new comments *appends* them with fresh numbers and keeps the
  old reference intact.
- **Nothing is written unless it can all be written.** Files that can't be parsed are
  reported and skipped, never half-edited.

### Functional comments are left alone

Comments that affect tooling or runtime are **not** treated as developer comments by default,
because removing them can change behaviour:

- shebangs (`#!/usr/bin/env python3`)
- encoding declarations (`# -*- coding: utf-8 -*-`)
- directives: `# type:`, `# noqa`, `# pragma`, `# pylint:`, `# flake8:`, `# mypy:`,
  `# fmt:`, `# yapf`, `# isort:`, and similar

Pass `--include-directives` if you want those extracted too.

## Supported languages

| Language | Extensions | Comments detected |
| --- | --- | --- |
| Python | `.py`, `.pyw` | `#` line comments, via the standard-library tokenizer — a `#` inside a string or f-string is never mistaken for a comment |
| Batch | `.bat`, `.cmd` | full-line `REM ...` and leading `:: ...` |

More languages (JS/TS, C/C++/Java/Go/Rust, shell, SQL, CSS, HTML, PowerShell) are on the
roadmap — see [below](#roadmap).

## Development

No dependencies. The test suite is built in:

```bash
python devtextlib.py --self-test
```

It creates temporary files and verifies extract/restore round-trips byte-for-byte across
Python and batch, newline/BOM handling, directive preservation, copy/dry-run modes,
idempotent re-runs, scan filters and the `status` command. CI runs it on Linux, macOS and
Windows across Python 3.9–3.13.

## Roadmap

- Multi-language comment support (line + block comments) with a string-aware scanner;
  optional `pygments` backend for robust tokenizing.
- Optional Python docstring extraction (`--docstrings`).
- A `pre-commit` hook.

## Notes & limits

- `--respect-gitignore` is best-effort: it reads the `.gitignore` at the scanned root and
  supports plain globs, directory patterns and root-anchored patterns. It does not honour
  negation (`!`) or nested `.gitignore` files.
- Batch inline comments (e.g. `cmd & REM ...`) are not detected; only full-line `REM`/`::`.

## License

[MIT](LICENSE).
