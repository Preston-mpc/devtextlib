# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to
follow [Semantic Versioning](https://semver.org/).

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
