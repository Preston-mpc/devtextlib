#!/usr/bin/env python3
"""DevTextLib - move developer comments out of Python, batch and C files into a sidecar
reference file, replacing each comment in the code with a short marker (0.1, 0.2, ...).

The goal is smaller code files that are easier to skim, while keeping every comment
one click away in a companion document and fully restorable.

For a script `a.py` the `extract` command produces (keeping the source folder tidy
by tucking everything it generates into a DevLogs folder beside the code):
  * a.py                             - the code, each comment replaced by `# 0.1`, `# 0.2`, ...
  * DevLogs/logs/a.py.comments.md    - the reference doc: `0.1 - # original comment`
  * DevLogs/.bak/a.py.bak            - an untouched backup of the original (unless --no-backup)

`restore` reverses it exactly, putting every original comment back.

Supported comment kinds:
  * Python (.py) : `#` comments  (detected with the stdlib tokenizer, so a `#`
                   inside a string or f-string is never mistaken for a comment).
  * Batch  (.bat/.cmd) : full-line `REM ...` and leading `:: ...` comments.
  * C      (.c/.h) : standalone `// ...` comments.

Functional comments that affect tooling or runtime are left in place by default
(shebangs, encoding declarations, `# type:`, `# noqa`, `# pylint:`, `# fmt:`, etc.);
pass --include-directives to extract those too.

Only the Python standard library is used.

Examples
--------
  python devtextlib.py extract script.py
  python devtextlib.py extract "C:\\proj" --recursive
  python devtextlib.py extract script.py --copy        # write script.stripped.py, keep original
  python devtextlib.py extract script.py --dry-run     # show what would happen
  python devtextlib.py restore script.py
  python devtextlib.py --self-test
"""

from __future__ import annotations

import argparse
import fnmatch
import io
import json
import os
import re
import shutil
import tokenize
from dataclasses import dataclass, field
from datetime import date, datetime

__version__ = "1.1.1"

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

PY_EXTS = {".py", ".pyw"}
BAT_EXTS = {".bat", ".cmd"}
C_EXTS = {".c", ".h"}
REF_SUFFIX = ".comments.md"
BACKUP_SUFFIX = ".bak"
COPY_TAG = ".stripped"

# Everything the tool generates is tucked into a DevLogs folder beside the code,
# so the source directory itself stays clean:
#   DevLogs/logs/<name>.comments.md   (the comment reference files)
#   DevLogs/.bak/<name>.bak           (backups of edited originals)
DEVLOGS_DIR = "DevLogs"
LOGS_SUBDIR = "logs"
BAK_SUBDIR = ".bak"

# A comment that has been replaced looks like `0.1` (after the leader is removed).
MARKER_RE = re.compile(r"^0\.\d+$")

# Python comments that tools read, so removing them would change behaviour.
_TOOL_DIRECTIVES = r"""(?:
    (?i:noqa | nosec | nosonar | nosemgrep)\b |
    type: | pragma\b | pylint: | flake8: | ruff: | mypy: | pyright: | pyre- |
    pyrefly: | pytype: | ty: | fmt: | yapf\b | isort: | autopep8: | nopep8\b |
    doctest: | cython: | distutils: | nuitka-project | noinspection\b |
    codespell: | cspell: | deptry: | skipcq\b
)"""
PY_DIRECTIVE_RE = re.compile(
    r"^\#\s*(?: ! | -\*- | coding[:=] | vim: | %% | SPDX- | " + _TOOL_DIRECTIVES + ")",
    re.VERBOSE,
)
# Many tools also accept a directive after other text: `# long URL  # noqa: E501`.
PY_TRAILING_DIRECTIVE_RE = re.compile(r"\#\s*" + _TOOL_DIRECTIVES, re.VERBOSE)
# Inline script metadata (PEP 723): a `# /// script` ... `# ///` block.
PY_SCRIPT_BLOCK_RE = re.compile(
    r"^# /// [a-zA-Z0-9-]+$\n(?:^#(?:| .*)$\n)+^# ///$", re.MULTILINE)

# Reference-file line:  `0.1 - # the original comment text`
REF_LINE_RE = re.compile(r"^(0\.\d+) - (.*)$")

# C: recognise comment openers and quotes. Skip numbers so C23 digit separators
# (e.g. 1'000) cannot start a character literal. Shared headers can also
# contain raw strings with their own closing delimiter.
C_TOKEN_RE = re.compile(r"""//|/\*|\b[0-9][\w.']*|R"([^\s()\\]{0,16})\(|["']""")
C_DIRECTIVE_RE = re.compile(
    r"\b(?:NOLINT(?:NEXTLINE|BEGIN|END)?\b|clang-format\b|SPDX-|"
    r"IWYU pragma:|cppcheck-suppress\b|NOSONAR\b|(?:LCOV|GCOV)_EXCL_)",
    re.IGNORECASE,
)

# Batch: a full-line comment (indentation + REM/:: + rest).
BAT_REM_RE = re.compile(r"^(\s*)(rem)(?=\s|$)(.*)$", re.IGNORECASE)
BAT_COLON_RE = re.compile(r"^(\s*)(::.*)$")
# Batch: a line that now holds only a marker, e.g. `    REM 0.1` or `:: 0.3`.
BAT_MARKER_RE = re.compile(r"^(\s*)(?:rem|::)\s+(0\.\d+)\s*$", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# File reading / writing that preserves encoding, newline style and trailing NL
# --------------------------------------------------------------------------- #

@dataclass
class FileText:
    lines: list[str]          # logical lines, no newline characters
    encoding: str             # how to encode on write (may be utf-8-sig for BOM)
    terminators: list[str]    # the exact newline that follows each line ("" = none)

    def joined(self) -> str:
        return "".join(line + term for line, term in zip(self.lines, self.terminators))


_LINE_SPLIT_RE = re.compile(r"(\r\n|\r|\n)")


def split_keep_terminators(text: str) -> tuple[list[str], list[str]]:
    """Split text into lines plus the exact terminator that follows each line.

    Preserves mixed newline styles so a round-trip is byte-for-byte faithful.
    terminators[i] is the newline after lines[i] ("" for the last line if the
    file does not end with a newline).
    """
    parts = _LINE_SPLIT_RE.split(text)
    lines: list[str] = []
    terms: list[str] = []
    i = 0
    while i < len(parts):
        content = parts[i]
        sep = parts[i + 1] if i + 1 < len(parts) else ""
        i += 2
        if content == "" and sep == "" and lines:
            break  # the empty tail that follows a final newline is not a line
        lines.append(content)
        terms.append(sep)
    return lines, terms


def _detect_encoding(raw: bytes, is_python: bool) -> str:
    if is_python:
        try:
            enc, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
            return enc
        except SyntaxError:
            return "utf-8"
    # Batch / other: honour a UTF-8 BOM, otherwise try strict UTF-8, else ANSI.
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        return "cp1252"


def read_text_file(path: str, is_python: bool) -> FileText:
    with open(path, "rb") as fh:
        raw = fh.read()
    encoding = _detect_encoding(raw, is_python)
    text = raw.decode(encoding)
    lines, terms = split_keep_terminators(text)
    return FileText(lines=lines, encoding=encoding, terminators=terms)


def atomic_write(path: str, data: bytes) -> None:
    """Write to a temporary file beside `path`, then swap it in, so an interrupted
    write leaves the existing file untouched."""
    target = os.path.realpath(path)  # write through symlinks instead of replacing them
    exists = os.path.exists(target)
    if exists and not os.access(target, os.W_OK):
        raise PermissionError(f"file is read-only: {path}")
    tmp = f"{target}.{os.getpid()}.tmp"
    try:
        with open(tmp, "xb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if exists:
            shutil.copymode(target, tmp)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def write_text_file(path: str, ft: FileText) -> None:
    atomic_write(path, ft.joined().encode(ft.encoding))


# --------------------------------------------------------------------------- #
# Comment detection
# --------------------------------------------------------------------------- #

@dataclass
class Comment:
    row: int        # 0-based index into FileText.lines
    start: int      # column where the comment token begins
    end: int        # column where it ends (exclusive)
    text: str       # verbatim token, including its leader ("# foo", "REM foo", ":: foo")
    functional: bool = False  # directive/metadata we leave in place by default
    marker: str | None = None  # set if this comment is already a marker we wrote ("0.3")


def comment_marker(token_text: str) -> str | None:
    """If a comment token is one we previously wrote (`# 0.3`, `REM 0.3`, `:: 0.3`, `// 0.3`),
    return its label ("0.3"); otherwise None. Used to make re-runs idempotent."""
    body = token_text
    low = body.lstrip().lower()
    if low.startswith("rem"):
        body = body.lstrip()[3:]
    elif low.startswith(("::", "//")):
        body = body.lstrip()[2:]
    elif body.lstrip().startswith("#"):
        body = body.lstrip()[1:]
    body = body.strip()
    return body if MARKER_RE.match(body) else None


def find_py_comments(ft: FileText) -> list[Comment]:
    """Return every `#` comment, using the tokenizer so `#` inside a string is ignored."""
    source = "\n".join(ft.lines) + "\n"
    out: list[Comment] = []
    script_rows: set[int] = set()
    for m in PY_SCRIPT_BLOCK_RE.finditer(source):
        first = source.count("\n", 0, m.start())
        script_rows.update(range(first, first + m.group().count("\n") + 1))
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok in tokens:
            if tok.type != tokenize.COMMENT:
                continue
            row = tok.start[0] - 1
            start = tok.start[1]
            end = tok.end[1]
            token_text = tok.string
            if token_text.rstrip() in ("#", ""):
                continue  # empty comment: nothing worth extracting
            functional = bool(PY_DIRECTIVE_RE.match(token_text)
                              or PY_TRAILING_DIRECTIVE_RE.search(token_text)
                              or row in script_rows)
            out.append(Comment(row=row, start=start, end=end, text=token_text,
                               functional=functional, marker=comment_marker(token_text)))
    except (tokenize.TokenError, IndentationError, SyntaxError) as exc:
        raise ValueError(f"could not tokenize Python source: {exc}") from exc
    return out


def find_bat_comments(ft: FileText) -> list[Comment]:
    """Return full-line `REM ...` and leading `:: ...` comments."""
    out: list[Comment] = []
    for row, line in enumerate(ft.lines):
        m = BAT_REM_RE.match(line)
        if m:
            start = len(m.group(1))
            token = line[start:]
            if token.strip().lower() == "rem":
                continue  # bare REM with no text
            out.append(Comment(row=row, start=start, end=len(line), text=token,
                               marker=comment_marker(token)))
            continue
        m = BAT_COLON_RE.match(line)
        if m:
            start = len(m.group(1))
            token = line[start:]
            if token.strip() == "::":
                continue
            out.append(Comment(row=row, start=start, end=len(line), text=token,
                               marker=comment_marker(token)))
    return out


def find_c_comments(ft: FileText) -> list[Comment]:
    """Return only standalone // comments outside literals and block comments."""
    out: list[Comment] = []
    parts: list[str] = []
    end = ""  # closing quote or */ if a literal or block is still open
    for row, line in enumerate(ft.lines):
        # C splices lines before recognising comments. Scan the joined line (even
        # a /* can be split in two), but never edit any of its physical lines.
        stripped = line.rstrip(" \t\v\f")
        if stripped.endswith("??/"):
            # Whether this becomes a backslash depends on the compiler mode.
            raise ValueError("ambiguous C line continuation (??/ trigraph)")
        if stripped.endswith("\\"):
            parts.append(stripped[:-1])
            continue
        if parts:
            parts.append(line)
            line = "".join(parts)
            parts.clear()
        elif not end:
            token = line.lstrip(" \t\v\f")
            if token.startswith("//"):
                if token[2:].strip():
                    out.append(Comment(row, len(line) - len(token), len(line), token,
                                       functional=bool(C_DIRECTIVE_RE.search(token)),
                                       marker=comment_marker(token)))
                continue

        col = 0
        while col < len(line):
            if end:
                if end in ("'", '"') and line[col] == "\\":
                    col += 2  # escaped quote or backslash
                elif line.startswith(end, col):
                    col += len(end)
                    end = ""
                else:
                    col += 1
                continue
            match = C_TOKEN_RE.search(line, col)
            if not match or match[0] == "//":
                break  # nothing else on this line can open a block
            if match[0] == "/*":
                end = "*/"
            elif match[1] is not None:
                end = ')' + match[1] + '"'
            elif match[0] in ("'", '"'):
                end = match[0]
            col = match.end()
    return out


def find_comments(ft: FileText, path: str) -> list[Comment]:
    if is_python_file(path):
        return find_py_comments(ft)
    if is_c_file(path):
        return find_c_comments(ft)
    return find_bat_comments(ft)


# --------------------------------------------------------------------------- #
# Marker construction
# --------------------------------------------------------------------------- #

def marker_label(index: int) -> str:
    return f"0.{index}"


def py_marker_token(label: str) -> str:
    return f"# {label}"


def bat_marker_token(original: str, label: str) -> str:
    stripped = original.lstrip()
    if stripped[:2] == "::":
        return f":: {label}"
    leader = original[len(original) - len(stripped):][:3]  # keep original REM casing
    return f"{leader} {label}"


# --------------------------------------------------------------------------- #
# Reference file
# --------------------------------------------------------------------------- #

def devlogs_dirs(code_path: str) -> tuple[str, str, str]:
    """Return (DevLogs, DevLogs/logs, DevLogs/.bak) beside the given code file."""
    base = os.path.dirname(code_path)
    devlogs = os.path.join(base, DEVLOGS_DIR)
    return devlogs, os.path.join(devlogs, LOGS_SUBDIR), os.path.join(devlogs, BAK_SUBDIR)


def ref_path_for(code_path: str) -> str:
    _, logs_dir, _ = devlogs_dirs(code_path)
    return os.path.join(logs_dir, os.path.basename(code_path) + REF_SUFFIX)


def backup_path_for(code_path: str) -> str:
    _, _, bak_dir = devlogs_dirs(code_path)
    return os.path.join(bak_dir, os.path.basename(code_path) + BACKUP_SUFFIX)


def write_reference(ref_file: str, code_name: str, entries: list[tuple[str, str]]) -> None:
    lines = [
        f"# Developer comments extracted from `{code_name}`",
        "",
        f"> Generated by DevTextLib on {date.today().isoformat()}.",
        "> Each marker (e.g. `0.1`) appears in the code file where the comment used to be.",
        f'> Restore them with:  python devtextlib.py restore "{code_name}"',
        "",
    ]
    for label, verbatim in entries:
        lines.append(f"{label} - {verbatim}")
    lines.append("")
    atomic_write(ref_file, "\n".join(lines).encode("utf-8"))


def archive_file(path: str) -> str:
    """Keep a dated copy of a generated file that is about to be replaced."""
    root, ext = os.path.splitext(path)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest, n = f"{root}.{stamp}{ext}", 2
    while os.path.exists(dest):
        dest, n = f"{root}.{stamp}-{n}{ext}", n + 1
    shutil.copy2(path, dest)
    return dest


def read_reference(ref_file: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    with open(ref_file, "r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.rstrip("\n")
            m = REF_LINE_RE.match(line)
            if m:
                mapping[m.group(1)] = m.group(2)
    return mapping


# --------------------------------------------------------------------------- #
# Extract
# --------------------------------------------------------------------------- #

@dataclass
class Result:
    path: str
    ok: bool
    message: str
    extracted: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    skipped: bool = False  # intentionally left untouched (e.g. already processed)
    unplaced: list[str] = field(default_factory=list)  # logged comments with no marker left


def is_python_file(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in PY_EXTS


def is_c_file(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in C_EXTS


def is_supported(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in (PY_EXTS | BAT_EXTS | C_EXTS)


def output_path_for(code_path: str, copy: bool) -> str:
    if not copy:
        return code_path
    root, ext = os.path.splitext(code_path)
    return f"{root}{COPY_TAG}{ext}"


def extract_file(path: str, *, copy: bool, dry_run: bool, backup: bool,
                 include_directives: bool, force: bool) -> Result:
    is_py = is_python_file(path)
    out_path = output_path_for(path, copy)
    ref_file = ref_path_for(out_path)

    try:
        ft = read_text_file(path, is_py)
    except (OSError, UnicodeDecodeError) as exc:
        return Result(path, False, f"could not read: {exc}")

    bytes_before = len(ft.joined().encode(ft.encoding))

    try:
        comments = find_comments(ft, path)
    except ValueError as exc:
        return Result(path, False, str(exc))

    # Markers we wrote on a previous run are already extracted: never touch them again.
    already = [c for c in comments if c.marker]
    targets = [c for c in comments if c.marker is None and (include_directives or not c.functional)]

    # A reference is only live while the code still holds its markers. After a restore
    # it is left over from the previous round, so start again. (With --copy the markers
    # are in the copy, not in this file, so an existing reference always counts.)
    old_entries: list[tuple[str, str]] = []
    leftover: list[tuple[str, str]] = []
    if os.path.exists(ref_file):
        logged = read_reference(ref_file)
        if copy or any(c.marker in logged for c in already):
            old_entries = list(logged.items())
            if not force and not dry_run:
                return Result(path, True,
                              "already processed; skipped (use --force to pick up new comments)",
                              skipped=True)
        else:
            leftover = list(logged.items())

    # Preserve any live reference and continue numbering past it, so re-running
    # on a file that gained new comments appends rather than clobbering or colliding.

    def label_num(label: str) -> int:
        try:
            return int(label.split(".", 1)[1])
        except (IndexError, ValueError):
            return 0

    used_nums = [label_num(c.marker) for c in already]
    used_nums += [label_num(lbl) for lbl, _ in old_entries]
    next_index = (max(used_nums) + 1) if used_nums else 1

    if not targets:
        n_logged = len(old_entries) or len(already)
        if n_logged:
            note = f"already extracted; no new comments ({n_logged} already logged)"
        else:
            directives = sum(1 for c in comments if c.functional)
            note = "no developer comments found"
            if directives:
                note += f" ({directives} directive/metadata comment(s) left in place)"
        return Result(path, True, note, extracted=0,
                      bytes_before=bytes_before, bytes_after=bytes_before)

    # Replace each targeted comment with its marker. Process right-to-left within a
    # line so earlier column offsets stay valid (Python has <=1 comment per line, but
    # this keeps the logic correct and general).
    new_entries: list[tuple[str, str]] = []
    label_for: dict[int, str] = {}
    by_row: dict[int, list[Comment]] = {}
    for offset, c in enumerate(targets):
        label = marker_label(next_index + offset)
        label_for[id(c)] = label
        new_entries.append((label, c.text))
        by_row.setdefault(c.row, []).append(c)

    for row, row_comments in by_row.items():
        line = ft.lines[row]
        for c in sorted(row_comments, key=lambda c: c.start, reverse=True):
            label = label_for[id(c)]
            if is_py:
                token = py_marker_token(label)
            elif c.text.startswith("//"):
                token = f"// {label}"
            else:
                token = bat_marker_token(c.text, label)
            line = line[:c.start] + token + line[c.end:]
        ft.lines[row] = line

    entries = old_entries + new_entries  # keep prior mappings, append the new ones
    bytes_after = len(ft.joined().encode(ft.encoding))

    if dry_run:
        ref_rel = os.path.join(DEVLOGS_DIR, LOGS_SUBDIR, os.path.basename(ref_file))
        return Result(path, True,
                      f"would extract {len(targets)} comment(s) -> {ref_rel}",
                      extracted=len(targets),
                      bytes_before=bytes_before, bytes_after=bytes_after)

    if backup and not copy:
        backup_file = backup_path_for(path)
        # While the code holds markers, never overwrite the pristine original with an
        # already-stripped file. On a fresh round the code is whole again, so refresh
        # the backup and keep the older version under a dated name.
        if not old_entries or not os.path.exists(backup_file):
            try:
                os.makedirs(os.path.dirname(backup_file), exist_ok=True)
                with open(path, "rb") as src:
                    original = src.read()
                if os.path.exists(backup_file):
                    with open(backup_file, "rb") as fh:
                        changed = fh.read() != original
                    if changed:
                        archive_file(backup_file)
                atomic_write(backup_file, original)
            except OSError as exc:
                return Result(path, False, f"could not write backup: {exc}")

    try:
        os.makedirs(os.path.dirname(ref_file), exist_ok=True)
        # Keep the old reference if it holds a comment that is no longer in the code.
        current = {c.text for c in comments}
        if any(text not in current for _, text in leftover):
            archive_file(ref_file)
        # Reference first: if the second write fails, no comment has left the code.
        write_reference(ref_file, os.path.basename(out_path), entries)
        write_text_file(out_path, ft)
    except OSError as exc:
        return Result(path, False, f"could not write output: {exc}")

    ref_rel = os.path.join(DEVLOGS_DIR, LOGS_SUBDIR, os.path.basename(ref_file))
    where = os.path.basename(out_path)
    verb = "appended" if old_entries else "extracted"
    msg = f"{verb} {len(targets)} comment(s) -> {where} + {ref_rel}"
    if old_entries:
        msg += f" ({len(entries)} logged in total)"
    if backup and not copy:
        msg += f" (backup in {os.path.join(DEVLOGS_DIR, BAK_SUBDIR)})"
    return Result(path, True, msg, extracted=len(targets),
                  bytes_before=bytes_before, bytes_after=bytes_after)


# --------------------------------------------------------------------------- #
# Restore
# --------------------------------------------------------------------------- #

def restore_file(path: str, *, dry_run: bool) -> Result:
    is_py = is_python_file(path)
    ref_file = ref_path_for(path)
    if not os.path.exists(ref_file):
        return Result(path, False, f"no reference file ({os.path.basename(ref_file)}) found")

    mapping = read_reference(ref_file)
    if not mapping:
        return Result(path, False, f"reference file {os.path.basename(ref_file)} has no entries")

    try:
        ft = read_text_file(path, is_py)
    except (OSError, UnicodeDecodeError) as exc:
        return Result(path, False, f"could not read: {exc}")

    restored = 0
    placed: set[str] = set()
    if is_py or is_c_file(path):
        try:
            comments = find_comments(ft, path)
        except ValueError as exc:
            return Result(path, False, str(exc))
        by_row: dict[int, list[Comment]] = {}
        for c in comments:
            if c.marker in mapping:
                by_row.setdefault(c.row, []).append(c)
        for row, row_comments in by_row.items():
            line = ft.lines[row]
            for c in sorted(row_comments, key=lambda c: c.start, reverse=True):
                label = c.marker
                line = line[:c.start] + mapping[label] + line[c.end:]
                placed.add(label)
                restored += 1
            ft.lines[row] = line
    else:
        for row, line in enumerate(ft.lines):
            m = BAT_MARKER_RE.match(line)
            if not m:
                continue
            label = m.group(2)
            if label not in mapping:
                continue
            start = len(m.group(1))
            ft.lines[row] = line[:start] + mapping[label]
            placed.add(label)
            restored += 1

    if restored == 0:
        return Result(path, False, "no markers in the file matched the reference")

    unplaced = [label for label in mapping if label not in placed]
    note = ""
    if unplaced:
        shown = ", ".join(unplaced[:10]) + (", ..." if len(unplaced) > 10 else "")
        ref_rel = os.path.join(DEVLOGS_DIR, LOGS_SUBDIR, os.path.basename(ref_file))
        note = (f"; {len(unplaced)} not restored because the marker is gone from the code: "
                f"{shown} (text still in {ref_rel})")

    if dry_run:
        return Result(path, True, f"would restore {restored} comment(s){note}",
                      extracted=restored, unplaced=unplaced)

    try:
        write_text_file(path, ft)
    except (OSError, UnicodeEncodeError) as exc:
        return Result(path, False, f"could not write output: {exc}")

    return Result(path, True, f"restored {restored} comment(s) into {os.path.basename(path)}{note}",
                  extracted=restored, unplaced=unplaced)


# --------------------------------------------------------------------------- #
# File discovery
# --------------------------------------------------------------------------- #

def looks_generated(path: str) -> bool:
    name = os.path.basename(path)
    if name.endswith(REF_SUFFIX) or name.endswith(BACKUP_SUFFIX):
        return True
    root, ext = os.path.splitext(name)
    return root.endswith(COPY_TAG)


def _read_gitignore(root: str) -> list[str]:
    """Best-effort: read patterns from a .gitignore at the scan root.

    Supports plain globs, directory patterns ("build/"), root-anchored patterns
    ("/dist") and comments. Negation ("!...") and nested .gitignore files are not
    honoured; document this limit rather than pretend to full git semantics.
    """
    gi = os.path.join(root, ".gitignore")
    patterns: list[str] = []
    try:
        with open(gi, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and not line.startswith("!"):
                    patterns.append(line)
    except OSError:
        pass
    return patterns


def _gitignored(rel_path: str, patterns: list[str]) -> bool:
    rel = rel_path.replace(os.sep, "/")
    segments = rel.split("/")
    for pat in patterns:
        anchored = pat.startswith("/")
        is_dir = pat.endswith("/")
        core = pat.strip("/")
        if not core:
            continue
        if is_dir:  # match any path segment that is this directory
            if core in segments[:-1] or fnmatch.fnmatch(segments[0], core):
                return True
        elif anchored or "/" in core:
            if fnmatch.fnmatch(rel, core) or rel.startswith(core + "/"):
                return True
        else:  # bare pattern: match the basename, or any path segment
            if any(fnmatch.fnmatch(seg, core) for seg in segments):
                return True
    return False


def _excluded(path: str, root: str, excludes: list[str]) -> bool:
    if not excludes:
        return False
    rel = os.path.relpath(path, root).replace(os.sep, "/")
    name = os.path.basename(path)
    return any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(name, pat) for pat in excludes)


def gather_targets(inputs: list[str], recursive: bool, *,
                   excludes: list[str] | None = None,
                   respect_gitignore: bool = False) -> list[str]:
    excludes = excludes or []
    found: list[str] = []
    for item in inputs:
        if os.path.isdir(item):
            patterns = _read_gitignore(item) if respect_gitignore else []
            if recursive:
                for base, dirs, files in os.walk(item):
                    dirs[:] = [d for d in dirs if d != DEVLOGS_DIR]  # never descend into DevLogs
                    if respect_gitignore:
                        dirs[:] = [d for d in dirs
                                   if not _gitignored(os.path.relpath(os.path.join(base, d), item) + "/", patterns)]
                    for f in sorted(files):
                        p = os.path.join(base, f)
                        if not (is_supported(p) and not looks_generated(p)):
                            continue
                        if _excluded(p, item, excludes):
                            continue
                        if respect_gitignore and _gitignored(os.path.relpath(p, item), patterns):
                            continue
                        found.append(p)
            else:
                for f in sorted(os.listdir(item)):
                    p = os.path.join(item, f)
                    if not (os.path.isfile(p) and is_supported(p) and not looks_generated(p)):
                        continue
                    if _excluded(p, item, excludes):
                        continue
                    if respect_gitignore and _gitignored(f, patterns):
                        continue
                    found.append(p)
        elif os.path.isfile(item):
            found.append(item)
        else:
            found.append(item)  # keep so the caller can report "not found"
    # de-duplicate, preserve order
    seen: set[str] = set()
    ordered: list[str] = []
    for p in found:
        key = os.path.normcase(os.path.abspath(p))
        if key not in seen:
            seen.add(key)
            ordered.append(p)
    return ordered


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _result_status(r: Result) -> str:
    return "fail" if not r.ok else ("skip" if r.skipped else "ok")


def _print_results(results: list[Result], verb: str, *,
                   as_json: bool = False, quiet: bool = False) -> int:
    skipped = [r for r in results if r.skipped]
    failed = [r for r in results if not r.ok]
    ok = [r for r in results if r.ok and not r.skipped]
    total_extracted = sum(r.extracted for r in ok)
    saved = sum(r.bytes_before - r.bytes_after for r in ok)

    if as_json:
        print(json.dumps({
            "action": verb.lower(),
            "results": [{
                "path": r.path, "status": _result_status(r), "message": r.message,
                "extracted": r.extracted,
                "bytes_before": r.bytes_before, "bytes_after": r.bytes_after,
                "unplaced": r.unplaced,
            } for r in results],
            "summary": {"ok": len(ok), "skipped": len(skipped), "failed": len(failed),
                        "comments": total_extracted, "bytes_saved": saved},
        }, indent=2))
        return 0 if not failed else 1

    for r in results:
        if quiet and r.ok and not r.skipped and not r.unplaced:
            continue  # quiet hides routine successes, keeps skips, warnings and failures
        tag = "FAIL" if not r.ok else "SKIP" if r.skipped else "WARN" if r.unplaced else "OK  "
        print(f"  [{tag}] {r.path}: {r.message}")

    print()
    summary = f"{verb}: {len(ok)} file(s) ok"
    if skipped:
        summary += f", {len(skipped)} skipped"
    summary += f", {len(failed)} failed, {total_extracted} comment(s) total."
    print(summary)
    if verb == "Extract" and saved > 0:
        print(f"Code shrank by {saved} byte(s) across processed files.")
    return 0 if not failed else 1


def cmd_extract(args: argparse.Namespace) -> int:
    targets = gather_targets(args.paths, args.recursive,
                             excludes=args.exclude, respect_gitignore=args.respect_gitignore)
    if not targets:
        print("No Python, batch or C files to process.")
        return 1
    results = []
    for path in targets:
        if not os.path.isfile(path):
            results.append(Result(path, False, "not found"))
            continue
        if not is_supported(path):
            results.append(Result(path, False, "unsupported file type (need .py/.pyw/.bat/.cmd/.c/.h)"))
            continue
        results.append(extract_file(
            path, copy=args.copy, dry_run=args.dry_run, backup=not args.no_backup,
            include_directives=args.include_directives, force=args.force))
    return _print_results(results, "Extract", as_json=args.json, quiet=args.quiet)


def cmd_restore(args: argparse.Namespace) -> int:
    targets = gather_targets(args.paths, args.recursive,
                             excludes=args.exclude, respect_gitignore=args.respect_gitignore)
    if not targets:
        print("No files to restore.")
        return 1
    results = []
    for path in targets:
        if not os.path.isfile(path):
            results.append(Result(path, False, "not found"))
            continue
        results.append(restore_file(path, dry_run=args.dry_run))
    return _print_results(results, "Restore", as_json=args.json, quiet=args.quiet)


def _count_comments(path: str) -> tuple[int | None, list[str]]:
    """Return (unextracted developer comments, marker labels) currently in a file.
    The first value is None if the file cannot be read/parsed."""
    is_py = is_python_file(path)
    try:
        ft = read_text_file(path, is_py)
        comments = find_comments(ft, path)
    except (OSError, UnicodeDecodeError, ValueError):
        return None, []
    markers = [c.marker for c in comments if c.marker]
    present = sum(1 for c in comments if c.marker is None and not c.functional)
    return present, markers


def _scan_orphans(logs_dir: str, orphans: list[dict]) -> None:
    if not os.path.isdir(logs_dir):
        return
    code_dir = os.path.dirname(os.path.dirname(logs_dir))  # parent of DevLogs/
    for fn in sorted(os.listdir(logs_dir)):
        if fn.endswith(REF_SUFFIX):
            code_path = os.path.join(code_dir, fn[:-len(REF_SUFFIX)])
            if not os.path.exists(code_path):
                orphans.append({"reference": os.path.join(logs_dir, fn),
                                "expected_code": code_path})


def collect_status(paths: list[str], recursive: bool, excludes: list[str],
                   respect_gitignore: bool) -> tuple[list[dict], list[dict]]:
    files: list[dict] = []
    for path in gather_targets(paths, recursive, excludes=excludes,
                               respect_gitignore=respect_gitignore):
        if not (os.path.isfile(path) and is_supported(path)):
            continue
        ref = ref_path_for(path)
        has_backup = os.path.exists(backup_path_for(path))
        present, markers = _count_comments(path)
        # A reference left over after a restore does not make a file extracted.
        entries = read_reference(ref) if os.path.exists(ref) else {}
        extracted = bool(entries) and (present is None or any(m in entries for m in markers))
        logged = len(entries) if extracted else 0
        files.append({"path": path, "extracted": extracted, "logged": logged,
                      "backup": has_backup, "present": present, "markers": len(markers)})

    orphans: list[dict] = []
    for item in paths:
        if not os.path.isdir(item):
            continue
        if recursive:
            for base, _dirs, _files in os.walk(item):
                if (os.path.basename(base) == LOGS_SUBDIR
                        and os.path.basename(os.path.dirname(base)) == DEVLOGS_DIR):
                    _scan_orphans(base, orphans)
        else:
            _scan_orphans(os.path.join(item, DEVLOGS_DIR, LOGS_SUBDIR), orphans)
    return files, orphans


def cmd_status(args: argparse.Namespace) -> int:
    files, orphans = collect_status(args.paths, args.recursive, args.exclude,
                                    args.respect_gitignore)
    if args.json:
        print(json.dumps({"files": files, "orphans": orphans}, indent=2))
        return 0

    if not files and not orphans:
        print("No Python, batch or C files found.")
        return 0

    for f in files:
        if f["extracted"]:
            flags = [f"{f['logged']} logged"]
            flags.append("backup ok" if f["backup"] else "NO BACKUP")
            if f["present"]:
                flags.append(f"{f['present']} new comment(s) not yet extracted")
            state = "extracted"
        else:
            state = "not extracted"
            if f["present"] is None:
                flags = ["unreadable"]
            else:
                flags = [f"{f['present']} comment(s) present"]
        print(f"  {f['path']}: {state} ({', '.join(flags)})")

    if orphans:
        print("\n  Orphaned references (code file missing):")
        for o in orphans:
            print(f"    {o['reference']}  ->  expected {o['expected_code']}")

    n_ext = sum(1 for f in files if f["extracted"])
    n_pending = sum(1 for f in files if f["present"])
    print(f"\nStatus: {len(files)} file(s), {n_ext} extracted, "
          f"{n_pending} with new comments, {len(orphans)} orphaned reference(s).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="devtextlib",
        description="Move developer comments out of Python, batch and C files into a reference file.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Examples")[-1] if "Examples" in __doc__ else None,
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--self-test", action="store_true",
                   help="run the built-in round-trip self test and exit")
    sub = p.add_subparsers(dest="command")

    # Shared options, mixed into each subcommand.
    out = argparse.ArgumentParser(add_help=False)
    out.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    out.add_argument("-q", "--quiet", action="store_true",
                     help="print only the summary, skips and failures")

    scan = argparse.ArgumentParser(add_help=False)
    scan.add_argument("-r", "--recursive", action="store_true",
                      help="recurse into sub-folders when a folder is given")
    scan.add_argument("--exclude", metavar="GLOB", action="append", default=[],
                      help="skip paths matching this glob (repeatable)")
    scan.add_argument("--respect-gitignore", action="store_true",
                      help="skip files ignored by a .gitignore in the scanned folder")

    pe = sub.add_parser("extract", parents=[scan, out],
                        help="extract comments into a reference file")
    pe.add_argument("paths", nargs="+", help="file(s) and/or folder(s) to process")
    pe.add_argument("--copy", action="store_true",
                    help="write a new <name>.stripped<ext> instead of editing the original")
    pe.add_argument("--no-backup", action="store_true",
                    help="do not create a .bak backup (ignored with --copy)")
    pe.add_argument("--dry-run", action="store_true",
                    help="report what would happen without writing anything")
    pe.add_argument("--include-directives", action="store_true",
                    help="also extract shebangs, encoding lines and tool directives")
    pe.add_argument("--force", action="store_true",
                    help="re-process even if already extracted (picks up new comments)")
    pe.set_defaults(func=cmd_extract)

    pr = sub.add_parser("restore", parents=[scan, out],
                        help="put comments back from a reference file")
    pr.add_argument("paths", nargs="+", help="code file(s) and/or folder(s) to restore")
    pr.add_argument("--dry-run", action="store_true",
                    help="report what would happen without writing anything")
    pr.set_defaults(func=cmd_restore)

    ps = sub.add_parser("status", parents=[scan, out],
                        help="show which files are extracted, logged counts and orphans")
    ps.add_argument("paths", nargs="+", help="file(s) and/or folder(s) to inspect")
    ps.set_defaults(func=cmd_status)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_test()
    if not getattr(args, "command", None):
        parser.print_help()
        return 1
    return args.func(args)


# --------------------------------------------------------------------------- #
# Self test
# --------------------------------------------------------------------------- #

def run_self_test() -> int:
    import tempfile

    checks: list[tuple[str, bool]] = []

    def check(name: str, cond: bool) -> None:
        checks.append((name, bool(cond)))

    with tempfile.TemporaryDirectory() as tmp:
        # -- Python round trip -------------------------------------------------
        py_src = (
            "#!/usr/bin/env python3\n"
            "# -*- coding: utf-8 -*-\n"
            "import os  # we need os\n"
            "\n"
            "# This is a module-level note\n"
            "def greet(name):\n"
            "    msg = 'hello # not a comment'  # build the greeting\n"
            "    url = 'http://x#frag'\n"
            "    return msg  # done\n"
            "x = 1  # type: ignore\n"
            "y = 2  # noqa: E501\n"
        )
        py_path = os.path.join(tmp, "sample.py")
        with open(py_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(py_src)

        res = extract_file(py_path, copy=False, dry_run=False, backup=True,
                           include_directives=False, force=False)
        check("py extract ok", res.ok)
        # 4 real comments: "we need os", module note, "build the greeting", "done".
        check("py extracted 4 real comments", res.extracted == 4)

        with open(py_path, encoding="utf-8") as fh:
            stripped = fh.read()
        check("py shebang preserved", stripped.startswith("#!/usr/bin/env python3"))
        check("py coding line preserved", "# -*- coding: utf-8 -*-" in stripped)
        check("py type directive preserved", "# type: ignore" in stripped)
        check("py noqa directive preserved", "# noqa: E501" in stripped)
        check("py string-hash untouched", "'hello # not a comment'" in stripped)
        check("py url-hash untouched", "'http://x#frag'" in stripped)
        check("py marker present", "# 0.1" in stripped)
        check("py original comment gone", "build the greeting" not in stripped)

        ref_file = ref_path_for(py_path)
        check("py ref lives in DevLogs/logs",
              ref_file == os.path.join(tmp, DEVLOGS_DIR, LOGS_SUBDIR, "sample.py" + REF_SUFFIX))
        check("py ref file exists", os.path.exists(ref_file))
        ref = read_reference(ref_file)
        check("py ref has 4 entries", len(ref) == 4)
        check("py ref keeps verbatim", ref.get("0.3") == "# build the greeting")

        res = restore_file(py_path, dry_run=False)
        check("py restore ok", res.ok)
        with open(py_path, encoding="utf-8") as fh:
            restored = fh.read()
        check("py round-trip identical", restored == py_src)

        bak = backup_path_for(py_path)
        check("py backup lives in DevLogs/.bak",
              bak == os.path.join(tmp, DEVLOGS_DIR, BAK_SUBDIR, "sample.py" + BACKUP_SUFFIX))
        check("py backup created", os.path.exists(bak))
        with open(bak, encoding="utf-8") as fh:
            check("py backup identical to original", fh.read() == py_src)

        # -- Batch round trip --------------------------------------------------
        bat_src = (
            "@echo off\r\n"
            "REM set up the environment\r\n"
            ":: this is a note\r\n"
            "set X=1 & echo %X%\r\n"
            "    rem indented reminder\r\n"
            "echo done\r\n"
        )
        bat_path = os.path.join(tmp, "sample.bat")
        with open(bat_path, "wb") as fh:
            fh.write(bat_src.encode("utf-8"))

        res = extract_file(bat_path, copy=False, dry_run=False, backup=True,
                           include_directives=False, force=False)
        check("bat extract ok", res.ok)
        check("bat extracted 3 comments", res.extracted == 3)

        with open(bat_path, "rb") as fh:
            bat_stripped = fh.read().decode("utf-8")
        check("bat crlf preserved", "\r\n" in bat_stripped)
        check("bat marker present", re.search(r"REM 0\.\d", bat_stripped) is not None)
        check("bat colon marker present", ":: 0." in bat_stripped)
        check("bat command line untouched", "set X=1 & echo %X%" in bat_stripped)

        res = restore_file(bat_path, dry_run=False)
        check("bat restore ok", res.ok)
        with open(bat_path, "rb") as fh:
            bat_restored = fh.read().decode("utf-8")
        check("bat round-trip identical", bat_restored == bat_src)

        # -- mixed newline styles are preserved byte-for-byte ------------------
        mixed_path = os.path.join(tmp, "mixed.py")
        mixed_src = b"a = 1  # one\nb = 2  # two\r\nc = 3\r\n"
        with open(mixed_path, "wb") as fh:
            fh.write(mixed_src)
        extract_file(mixed_path, copy=False, dry_run=False, backup=False,
                     include_directives=False, force=False)
        restore_file(mixed_path, dry_run=False)
        with open(mixed_path, "rb") as fh:
            check("mixed newlines round-trip byte-exact", fh.read() == mixed_src)

        # -- include-directives ------------------------------------------------
        py2 = os.path.join(tmp, "dir.py")
        with open(py2, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("x = 1  # type: int\n# plain\n")
        res = extract_file(py2, copy=False, dry_run=False, backup=False,
                           include_directives=True, force=False)
        check("include-directives grabs type comment", res.extracted == 2)

        # -- copy mode ---------------------------------------------------------
        py3 = os.path.join(tmp, "keep.py")
        orig3 = "a = 1  # keep me\n"
        with open(py3, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(orig3)
        res = extract_file(py3, copy=True, dry_run=False, backup=True,
                           include_directives=False, force=False)
        check("copy mode ok", res.ok)
        with open(py3, encoding="utf-8") as fh:
            check("copy mode leaves original untouched", fh.read() == orig3)
        check("copy mode wrote stripped file", os.path.exists(os.path.join(tmp, "keep.stripped.py")))

        # -- dry run writes nothing -------------------------------------------
        py4 = os.path.join(tmp, "dry.py")
        orig4 = "b = 2  # hi\n"
        with open(py4, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(orig4)
        res = extract_file(py4, copy=False, dry_run=True, backup=True,
                           include_directives=False, force=False)
        check("dry-run reports ok", res.ok and res.extracted == 1)
        with open(py4, encoding="utf-8") as fh:
            check("dry-run left file unchanged", fh.read() == orig4)
        check("dry-run wrote no ref", not os.path.exists(ref_path_for(py4)))
        check("dry-run made no DevLogs", not os.path.isdir(os.path.join(tmp, DEVLOGS_DIR, LOGS_SUBDIR, "dry.py" + REF_SUFFIX)))

        # -- no comments -------------------------------------------------------
        py5 = os.path.join(tmp, "none.py")
        with open(py5, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("c = 3\n")
        res = extract_file(py5, copy=False, dry_run=False, backup=True,
                           include_directives=False, force=False)
        check("no-comment file reported ok with 0", res.ok and res.extracted == 0)
        check("no-comment file made no ref", not os.path.exists(ref_path_for(py5)))

        # -- re-running on an already-processed file is safe -------------------
        rr = os.path.join(tmp, "rerun.py")
        rr_src = "p = 1  # first\nq = 2  # second\n"
        with open(rr, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(rr_src)
        extract_file(rr, copy=False, dry_run=False, backup=True,
                     include_directives=False, force=False)
        with open(rr, encoding="utf-8") as fh:
            rr_stripped = fh.read()

        # (a) plain re-run is skipped and changes nothing
        res = extract_file(rr, copy=False, dry_run=False, backup=True,
                           include_directives=False, force=False)
        check("re-run without --force is skipped", res.ok and res.skipped)
        with open(rr, encoding="utf-8") as fh:
            check("re-run without --force left code unchanged", fh.read() == rr_stripped)

        # (b) --force on an unchanged stripped file is a safe no-op
        res = extract_file(rr, copy=False, dry_run=False, backup=True,
                           include_directives=False, force=True)
        check("--force re-run extracts nothing new", res.ok and res.extracted == 0)
        check("--force re-run reports already extracted", "already extracted" in res.message)
        with open(rr, encoding="utf-8") as fh:
            check("--force re-run left code unchanged", fh.read() == rr_stripped)
        with open(backup_path_for(rr), encoding="utf-8") as fh:
            check("--force did not clobber pristine backup", fh.read() == rr_src)
        check("--force kept original 2 ref entries", len(read_reference(ref_path_for(rr))) == 2)

        # (c) add a new comment, re-run with --force -> appended, nothing lost
        with open(rr, encoding="utf-8") as fh:
            body = fh.read()
        with open(rr, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(body + "r = 3  # third added later\n")
        res = extract_file(rr, copy=False, dry_run=False, backup=True,
                           include_directives=False, force=True)
        check("--force appends the new comment", res.ok and res.extracted == 1)
        ref = read_reference(ref_path_for(rr))
        check("ref now has 3 entries", len(ref) == 3)
        check("new comment numbered 0.3 (no collision)", ref.get("0.3") == "# third added later")
        check("old entries preserved on append", ref.get("0.1") == "# first")
        with open(backup_path_for(rr), encoding="utf-8") as fh:
            check("backup still the very first original", fh.read() == rr_src)
        restore_file(rr, dry_run=False)
        with open(rr, encoding="utf-8") as fh:
            check("restore after append recovers all three comments",
                  fh.read() == rr_src + "r = 3  # third added later\n")

        # -- recursive scan skips the DevLogs folder ---------------------------
        targets = gather_targets([tmp], recursive=True)
        check("recursive scan ignores DevLogs contents",
              not any(DEVLOGS_DIR + os.sep in os.path.abspath(p) for p in targets))

        # -- scan filters: --exclude and .gitignore ---------------------------
        scan_dir = os.path.join(tmp, "scan")
        os.makedirs(os.path.join(scan_dir, "build"), exist_ok=True)
        for rel in ("keep.py", "skip_me.py", os.path.join("build", "gen.py")):
            with open(os.path.join(scan_dir, rel), "w", encoding="utf-8") as fh:
                fh.write("x = 1  # c\n")
        with open(os.path.join(scan_dir, ".gitignore"), "w", encoding="utf-8") as fh:
            fh.write("build/\n")
        names = lambda ts: {os.path.basename(p) for p in ts}
        excl = gather_targets([scan_dir], recursive=True, excludes=["*skip_me*"])
        check("--exclude glob drops matching files", "skip_me.py" not in names(excl))
        check("--exclude keeps others", "keep.py" in names(excl))
        gi = gather_targets([scan_dir], recursive=True, respect_gitignore=True)
        check("gitignore skips ignored dir", "gen.py" not in names(gi))
        check("gitignore keeps tracked files", "keep.py" in names(gi))

        # -- status command ----------------------------------------------------
        st_dir = os.path.join(tmp, "stat")
        os.makedirs(st_dir, exist_ok=True)
        done = os.path.join(st_dir, "done.py")
        pending = os.path.join(st_dir, "pending.py")
        with open(done, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("a = 1  # one\nb = 2  # two\n")
        with open(pending, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("c = 3  # later\n")
        extract_file(done, copy=False, dry_run=False, backup=True,
                     include_directives=False, force=False)
        files, orphans = collect_status([st_dir], True, [], False)
        by = {os.path.basename(f["path"]): f for f in files}
        check("status marks extracted file", by["done.py"]["extracted"] and by["done.py"]["logged"] == 2)
        check("status sees backup", by["done.py"]["backup"] is True)
        check("status marks pending file", not by["pending.py"]["extracted"] and by["pending.py"]["present"] == 1)
        check("status finds no false orphans", orphans == [])
        os.remove(done)  # now its reference is orphaned
        _, orphans2 = collect_status([st_dir], True, [], False)
        check("status detects orphaned reference",
              any(os.path.basename(o["expected_code"]) == "done.py" for o in orphans2))

        # -- comments that tools read stay in place ----------------------------
        def put(name: str, text: str) -> str:
            path = os.path.join(tmp, name)
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            return path

        def get(path: str) -> str:
            with open(path, encoding="utf-8", newline="") as fh:
                return fh.read()

        def run(path: str, **kw: bool) -> Result:
            opts = dict(copy=False, dry_run=False, backup=True,
                        include_directives=False, force=False)
            return extract_file(path, **{**opts, **kw})

        block = '# /// script\n# dependencies = ["requests"]\n#\n# ///\n'
        tools = put("tools.py", block + "import a  # ruff: noqa\nb = 1  # nosec B101\n"
                    "c = 1  # NOQA\nd = 1  # long link  # noqa: E501\n# %% cell\n"
                    "e = 1  # just a note\n")
        before = get(tools)
        res = run(tools)
        check("tool directives stay, plain note goes", res.extracted == 1
              and get(tools) == before.replace("# just a note", "# 0.1"))
        restore_file(tools, dry_run=False)
        run(tools, include_directives=True)
        check("--include-directives still takes them", "nosec" not in get(tools))
        restore_file(tools, dry_run=False)
        check("directives round-trip identical", get(tools) == before)

        # -- C full-line comments only -----------------------------------------
        for name, nl in (("sample.c", "\n"), ("sample.h", "\r\n")):
            src = nl.join([
                "// SPDX-License-Identifier: MIT",
                "// clang-format off",
                "// NOLINT",
                "// NOLINTNEXTLINE(readability-*)",
                'const char *s = "quote \\" /*"; // inline /*',
                "char c = '\\'';",
                "\t// first note  ",
                "int n = 1'000; /* block",
                "// 0.1",
                "// end */ int m;",
                "// continued \\",
                "// still part of it",
                'const char *t = "text\\',
                '// 0.1";',
                "#ifdef __cplusplus",
                'const char *raw = R"tag(an embedded "',
                '// 0.1',
                ')tag";',
                "#endif",
                "/\\",
                "* split block",
                "// still inside */",
                "//",
                "// last note",
            ])
            path = put(name, src)
            expected = src.replace("// first note  ", "// 0.1").replace("// last note", "// 0.2")
            check(f"{name}: discovered", path in gather_targets([tmp], False))
            check(f"{name}: pending", _count_comments(path) == (2, []))
            res = run(path)
            check(f"{name}: only plain comments extracted",
                  res.ok and res.extracted == 2 and get(path) == expected)
            files, _ = collect_status([path], False, [], False)
            check(f"{name}: status", len(files) == 1 and files[0]["extracted"]
                  and files[0]["present"] == 0 and files[0]["markers"] == files[0]["logged"] == 2)
            check(f"{name}: repeat extract is safe", run(path).skipped
                  and run(path, force=True).extracted == 0 and get(path) == expected)
            res = restore_file(path, dry_run=False)
            with open(path, "rb") as fh:
                check(f"{name}: byte-exact restore",
                      res.ok and res.extracted == 2 and fh.read() == src.encode("utf-8"))
            check(f"{name}: include directives", run(path, include_directives=True).extracted == 6)

        ambiguous = "// legacy continuation ??/\nint n;\n"
        path = put("trigraph.c", ambiguous)
        check("ambiguous C continuation leaves source intact",
              not run(path).ok and get(path) == ambiguous and not os.path.exists(ref_path_for(path)))

        # -- extract again after a restore -------------------------------------
        cyc = put("cycle.py", "a = 1  # one\n")
        run(cyc)
        restore_file(cyc, dry_run=False)
        files, _ = collect_status([cyc], False, [], False)
        check("status: restored file is not extracted", not files[0]["extracted"])
        put("cycle.py", "a = 2  # changed\n")
        res = run(cyc)
        check("extract works again after restore", res.extracted == 1 and not res.skipped)
        check("second round starts a new reference",
              read_reference(ref_path_for(cyc)) == {"0.1": "# changed"})
        check("second round refreshes the backup",
              get(backup_path_for(cyc)) == "a = 2  # changed\n")
        old_baks = [f for f in os.listdir(os.path.dirname(backup_path_for(cyc)))
                    if f.startswith("cycle.py.") and f != "cycle.py.bak"]
        old_refs = [f for f in os.listdir(os.path.dirname(ref_path_for(cyc)))
                    if f.startswith("cycle.py.") and f != "cycle.py" + REF_SUFFIX]
        check("older backup and reference are kept", len(old_baks) == 1 and len(old_refs) == 1)
        _, orphans = collect_status([tmp], False, [], False)
        check("dated references are not orphans",
              not any("cycle" in o["reference"] for o in orphans))

        # -- restore reports comments it could not place -----------------------
        for name, src in (("lost.py", "a = 1  # one\nb = 2  # two\n"),
                          ("lost.bat", "REM one\nREM two\n")):
            lost = put(name, src)
            run(lost)
            put(name, get(lost).split("\n", 1)[1])
            res = restore_file(lost, dry_run=False)
            check(f"{name}: missing marker reported",
                  res.ok and res.unplaced == ["0.1"] and "0.1" in res.message)
        check("full restore reports nothing missing",
              run(cyc).ok and restore_file(cyc, dry_run=False).unplaced == [])

        # -- a failed write leaves the source file alone -----------------------
        safe = put("safe.py", "a = 1  # one\n")
        real_replace = os.replace

        def fail_on_source(src: str, dst: str) -> None:
            if os.path.basename(dst) == "safe.py":
                raise OSError("simulated failure")
            real_replace(src, dst)

        os.replace = fail_on_source  # type: ignore[assignment]
        try:
            res = run(safe)
        finally:
            os.replace = real_replace
        check("failed write is reported", not res.ok)
        check("failed write leaves source intact", get(safe) == "a = 1  # one\n")
        check("failed write leaves no temp file",
              not any(f.endswith(".tmp") for f in os.listdir(tmp)))
        check("extract succeeds after a failed write", run(safe).extracted == 1)

        # -- parser builds and exposes --version ------------------------------
        prog = build_parser()
        check("parser has status/extract/restore",
              {"extract", "restore", "status"}.issubset(
                  set(prog._subparsers._group_actions[0].choices)))  # type: ignore[attr-defined]

    passed = sum(1 for _, ok in checks if ok)
    total = len(checks)
    for name, ok in checks:
        if not ok:
            print(f"  FAIL: {name}")
    print(f"\nSelf test: {passed}/{total} checks passed.")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
