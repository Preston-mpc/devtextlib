# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to
follow [Semantic Versioning](https://semver.org/).

## [1.1.1] - 2026-12-30

### Fixed
- Comments that tools read are no longer extracted by default: `# ruff:`, `# nosec`,
  `# nosemgrep`, `# NOSONAR`, upper-case `# NOQA`, `# /// script` blocks, `# %%` cells,
  `# SPDX-` tags and others, including directives that follow other text.
- `extract` works again on a file that was restored and edited, instead of reporting
  "already processed", and `status` no longer calls a restored file extracted.
- `restore` warns when a logged comment has no marker left in the code, instead of
  dropping it silently. `--json` lists these under `unplaced`.
- Files are written to a temporary file and swapped in, so an interrupted write cannot
  damage the source. The reference is saved before the code is changed.

### Changed
- A fresh extract after a restore refreshes the backup. The older backup, and any
  reference holding comments no longer in the code, are kept under dated names.
- README: clearer introduction, a demo and results from the Python standard library.

## [1.1.0] - 2026-12-07

### Added
- Packaging: `pyproject.toml` with a `devtextlib` console entry point, so the tool
  is installable with `pip install .` and runs as `devtextlib ...`.
- `status` command: reports which files are extracted, how many comments are logged,
  whether a backup exists, how many new comments are not yet extracted, and any
  orphaned reference files (a reference whose code file is gone).
- `--exclude GLOB` (repeatable) and `--respect-gitignore` for folder scans.
- `--json` output for all commands, and `--quiet` to show only skips, failures and
  the summary.
- `--version` flag.
- GitHub Actions CI running the self-test on Linux, macOS and Windows across
  Python 3.9–3.13.

## [1.0.0] - 2026-12-07

### Added
- Initial release: `extract` and `restore` for `.py`/`.bat` files.
- Python comments detected with the standard-library tokenizer (a `#` inside a
  string is never mistaken for a comment).
- Generated files kept tidy in a `DevLogs/` folder (`logs/` references, `.bak/`
  backups) beside the code.
- Functional comments (shebangs, encoding lines, `# type:`, `# noqa`, etc.) left in
  place unless `--include-directives`.
- Byte-exact, reversible round-trips, including mixed newline styles and BOMs.
- Idempotent re-runs: markers are never re-extracted, the pristine backup is never
  overwritten, and `--force` appends only genuinely new comments.
- Built-in `--self-test`.
