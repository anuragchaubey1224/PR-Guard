"""Unified-diff validation and application.

Boundary: decides whether a generated diff may be applied at all, and applies it only to a
disposable copy of the exported tree -- never to the trusted export, and never through a
shell `patch` or a `git apply` against trusted files.

Rejects malformed, truncated, oversized and binary diffs, path traversal, absolute paths,
symlinks, mode changes and denylisted paths. Dependency manifests and lockfiles are
refused as well: verification runs against the `/deps` directory built from the original
declaration, so such a patch could not be honestly verified.
"""

import dataclasses
import pathlib
import re
import shutil
from enum import StrEnum, unique
from typing import Final

from app.core.config import Settings
from app.core.exceptions import UnsafePatchError


@unique
class Refusal(StrEnum):
    """Why a patch was refused.

    An enum rather than prose, because the reason reaches a published comment and because
    every branch here has a test named after it. "The patch was rejected" is not something a
    reader can act on; "it changes a dependency manifest" is.
    """

    MALFORMED = "malformed diff"
    TRUNCATED = "truncated hunk"
    TOO_MANY_FILES = "too many files"
    TOO_MANY_HUNKS = "too many hunks"
    TOO_LARGE = "patch too large"
    BINARY = "binary content"
    MODE_CHANGE = "file mode change"
    PATH_TRAVERSAL = "path outside the repository"
    ABSOLUTE_PATH = "absolute path"
    SYMLINK = "path goes through a symlink"
    DENYLISTED = "path is not modifiable"
    DEPENDENCY_CHANGE = "dependency change required"
    CONTEXT_MISMATCH = "context does not match the file"
    MISSING_FILE = "file does not exist"
    FILE_EXISTS = "file already exists"


HUNK_HEADER: Final = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? "
    r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@"
)
"""A hunk header, with the counts optional as the format allows.

`@@ -1 +1 @@` means one line at line one. Treating a missing count as zero rather than one
is the classic off-by-one in diff parsers, and it silently drops a single-line change.
"""

DEV_NULL: Final = "/dev/null"

BINARY_MARKERS: Final = ("GIT binary patch", "Binary files ", "literal ", "delta ")
MODE_MARKERS: Final = ("old mode ", "new mode ", "deleted file mode ", "new file mode ")

DENYLIST_DIRECTORIES: Final = (
    # Anything that decides what runs in CI. A patch here is a patch to the thing that would
    # review the patch.
    ".github/",
    ".gitlab/",
    ".circleci/",
    ".buildkite/",
    ".git/",
)

DENYLIST_NAMES: Final = frozenset(
    {
        ".gitlab-ci.yml",
        "azure-pipelines.yml",
        "jenkinsfile",
        ".travis.yml",
        "makefile",
        ".gitattributes",
        ".gitmodules",
    }
)

DEPENDENCY_NAMES: Final = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "poetry.lock",
        "uv.lock",
        "pdm.lock",
        "pipfile",
        "pipfile.lock",
        "constraints.txt",
    }
)
"""Manifests and lockfiles, refused with their own reason.

Not merely denylisted. Verification runs against the `/deps` directory built from the
original declaration, so a patch that changes what the project depends on could not be
honestly verified -- the tests would pass or fail against dependencies the patch did not ask
for. Saying "dependency change required" tells the author what to do; "not modifiable" does
not.
"""

SECRET_SHAPED_SUFFIXES: Final = (".pem", ".key", ".p12", ".pfx", ".keystore", ".jks")
SECRET_SHAPED_PREFIXES: Final = (".env", "id_rsa", "id_ed25519", "credentials", ".netrc", ".npmrc")

PREFIXES: Final = ("a/", "b/")


def _refuse(reason: Refusal, **context: object) -> UnsafePatchError:
    return UnsafePatchError(str(reason), context={"reason": str(reason), **context})


@dataclasses.dataclass(frozen=True, slots=True)
class Hunk:
    """One contiguous change, with the context lines that locate it."""

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[str, ...]


@dataclasses.dataclass(frozen=True, slots=True)
class FilePatch:
    """Every change to one file."""

    path: str
    hunks: tuple[Hunk, ...]
    creates: bool = False
    deletes: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class ParsedPatch:
    """A diff that parsed. Parsing says nothing about whether it may be applied."""

    files: tuple[FilePatch, ...]

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(patch.path for patch in self.files)

    @property
    def hunk_count(self) -> int:
        return sum(len(patch.hunks) for patch in self.files)


# -------------------------------------------------------------------------- parsing ---


def _strip_prefix(raw: str) -> str:
    """Remove git's `a/` or `b/`, and nothing else.

    Only the first occurrence, and only at the start. A file genuinely named `a/a/thing.py`
    exists in some repositories, and stripping every `a/` would quietly rewrite the path.
    """
    path = raw.split("\t", 1)[0].strip()
    for prefix in PREFIXES:
        if path.startswith(prefix):
            return path[len(prefix) :]
    return path


def parse_patch(diff: str, settings: Settings) -> ParsedPatch:
    """Read a unified diff, or refuse it.

    Written out by hand rather than handed to `git apply` or `patch`. Both of those are
    excellent at applying diffs and neither can be asked "would this be safe?" -- by the time
    they report a problem they have already written files, and `git apply` in particular
    honours mode changes, symlink creation and rename directives that this never should.

    Byte and file caps are checked before anything is parsed. A forty-megabyte diff should
    cost a length check, not a parse.
    """
    if len(diff.encode("utf-8")) > settings.diff_max_bytes:
        raise _refuse(
            Refusal.TOO_LARGE,
            bytes=len(diff.encode("utf-8")),
            limit=settings.diff_max_bytes,
        )

    for marker in BINARY_MARKERS:
        if any(line.startswith(marker) for line in diff.splitlines()):
            # A binary hunk cannot be reviewed by reading it, which is the only review this
            # system performs.
            raise _refuse(Refusal.BINARY, marker=marker.strip())

    for marker in MODE_MARKERS:
        if any(line.startswith(marker) for line in diff.splitlines()):
            # An executable bit is a change nobody reading the diff's text would notice.
            raise _refuse(Refusal.MODE_CHANGE, marker=marker.strip())

    files: list[FilePatch] = []
    lines = diff.splitlines()
    index = 0

    while index < len(lines):
        line = lines[index]
        if not line.startswith("--- "):
            index += 1
            continue

        if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ "):
            raise _refuse(Refusal.MALFORMED, detail="a --- line without a +++ line")

        old_raw = line[4:]
        new_raw = lines[index + 1][4:]
        index += 2

        creates = old_raw.split("\t", 1)[0].strip() == DEV_NULL
        deletes = new_raw.split("\t", 1)[0].strip() == DEV_NULL
        if creates and deletes:
            raise _refuse(Refusal.MALFORMED, detail="a file created and deleted at once")

        # The surviving side names the file. For a deletion that is the old path; for
        # everything else the new one, so a rename is read as a write to its destination and
        # then refused for not matching the source.
        path = _strip_prefix(old_raw if deletes else new_raw)
        if not path or path == DEV_NULL:
            raise _refuse(Refusal.MALFORMED, detail="a file header with no path")

        hunks, index = _parse_hunks(lines, index, settings)
        if not hunks:
            raise _refuse(Refusal.MALFORMED, detail="a file header with no hunks", path=path)

        files.append(FilePatch(path=path, hunks=hunks, creates=creates, deletes=deletes))
        if len(files) > settings.diff_max_files:
            raise _refuse(Refusal.TOO_MANY_FILES, files=len(files), limit=settings.diff_max_files)

    if not files:
        raise _refuse(Refusal.MALFORMED, detail="no file headers were found")

    total_hunks = sum(len(patch.hunks) for patch in files)
    if total_hunks > settings.diff_max_hunks:
        raise _refuse(Refusal.TOO_MANY_HUNKS, hunks=total_hunks, limit=settings.diff_max_hunks)

    return ParsedPatch(files=tuple(files))


def _parse_hunks(lines: list[str], start: int, settings: Settings) -> tuple[tuple[Hunk, ...], int]:
    """Read every hunk belonging to one file, stopping at the next file header."""
    hunks: list[Hunk] = []
    index = start

    while index < len(lines):
        line = lines[index]
        if line.startswith(("--- ", "diff --git ", "index ")):
            break
        if not line.startswith("@@"):
            index += 1
            continue

        header = HUNK_HEADER.match(line)
        if header is None:
            raise _refuse(Refusal.MALFORMED, detail="an unreadable hunk header")

        # A missing count means one, not none. Reading it as zero is the classic parser
        # off-by-one and it silently drops a single-line change.
        old_count = int(header.group("old_count") or 1)
        new_count = int(header.group("new_count") or 1)
        index += 1

        body: list[str] = []
        seen_old = 0
        seen_new = 0
        while index < len(lines) and (seen_old < old_count or seen_new < new_count):
            current = lines[index]
            if current.startswith("\\"):
                # "\\ No newline at end of file" annotates the previous line and counts as
                # neither an old nor a new one.
                body.append(current)
                index += 1
                continue
            if current.startswith(("--- ", "@@", "diff --git ")):
                break
            if current.startswith("+"):
                seen_new += 1
            elif current.startswith("-"):
                seen_old += 1
            elif current.startswith(" ") or current == "":
                # An empty line in a diff is a context line whose content is empty; several
                # tools strip the trailing space that should be there.
                seen_old += 1
                seen_new += 1
            else:
                raise _refuse(
                    Refusal.MALFORMED, detail=f"an unexpected line in a hunk: {current[:40]!r}"
                )
            body.append(current)
            index += 1

        # The counting loop stops the moment both counts are satisfied, which leaves a marker
        # following the hunk's last line outside the body -- and that is exactly where the one
        # that matters sits, since it is the new file's final line it describes. Without this,
        # a patch that removes a trailing newline silently keeps it.
        while index < len(lines) and lines[index].startswith("\\"):
            body.append(lines[index])
            index += 1

        if seen_old != old_count or seen_new != new_count:
            # The header promised more lines than arrived. Applying a truncated hunk means
            # writing a file the diff never fully described.
            raise _refuse(
                Refusal.TRUNCATED,
                expected_old=old_count,
                expected_new=new_count,
                found_old=seen_old,
                found_new=seen_new,
            )

        hunks.append(
            Hunk(
                old_start=int(header.group("old_start")),
                old_count=old_count,
                new_start=int(header.group("new_start")),
                new_count=new_count,
                lines=tuple(body),
            )
        )
        if len(hunks) > settings.diff_max_hunks:
            raise _refuse(Refusal.TOO_MANY_HUNKS, hunks=len(hunks), limit=settings.diff_max_hunks)

    return tuple(hunks), index


# -------------------------------------------------------------------- path policy ---


def check_path(path: str, root: pathlib.Path) -> None:
    """Decide whether one path may be written at all. Raises, or returns nothing.

    Every check here is about where the write lands rather than what it contains. The order
    decides which reason a reader gets when several apply, and it is arranged so that the most
    specific actionable one wins: an absolute path is reported as an absolute path rather than
    as the denylisted path it may also be, and a path through a symlink is reported as that
    rather than as traversal, which is how it would otherwise read.
    """
    if not path or path in {".", ".."}:
        raise _refuse(Refusal.MALFORMED, path=path)

    if path.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", path):
        raise _refuse(Refusal.ABSOLUTE_PATH, path=path)

    normalised = path.replace("\\", "/")
    if any(part == ".." for part in normalised.split("/")):
        # Checked on the segments, not with `in`: a file legitimately named `a..b.py`
        # contains `..` and is perfectly safe.
        raise _refuse(Refusal.PATH_TRAVERSAL, path=path)

    # Before the resolved-path check below, and that ordering is the whole point. A path
    # through `config -> /etc` resolves outside the tree, so the check below would catch it
    # and call it traversal; "this path goes through a symlink" is both more precise and the
    # only one of the two an author can act on.
    _check_not_through_a_symlink(normalised, root)

    # Belt and braces. The segment check above is the real guard against traversal; this
    # catches anything a future change to normalisation lets through.
    target = (root / normalised).resolve()
    if root.resolve() not in target.parents and target != root.resolve():
        raise _refuse(Refusal.PATH_TRAVERSAL, path=path)

    _check_not_denylisted(normalised)


def _check_not_through_a_symlink(path: str, root: pathlib.Path) -> None:
    """Refuse a path any component of which is a symlink.

    Every component, not just the last. A repository containing `config -> /etc` turns
    `config/passwd` into a write outside the tree without a single `..` in the path, and the
    resolved-path check above would pass it because the link resolves wherever it points.
    """
    current = root
    for part in path.split("/"):
        current = current / part
        if current.is_symlink():
            raise _refuse(Refusal.SYMLINK, path=path, component=part)


def _check_not_denylisted(path: str) -> None:
    """Refuse the paths that decide what runs, and the ones that hold credentials."""
    lowered = path.lower()
    name = lowered.rsplit("/", 1)[-1]

    if name in DEPENDENCY_NAMES or re.match(r"^requirements.*\.(txt|in)$", name):
        raise _refuse(Refusal.DEPENDENCY_CHANGE, path=path)

    for directory in DENYLIST_DIRECTORIES:
        if lowered.startswith(directory) or f"/{directory}" in f"/{lowered}":
            raise _refuse(Refusal.DENYLISTED, path=path, matched=directory)

    if name in DENYLIST_NAMES or name.startswith("dockerfile") or name.startswith("docker-compose"):
        raise _refuse(Refusal.DENYLISTED, path=path, matched=name)

    if name.endswith(SECRET_SHAPED_SUFFIXES) or name.startswith(SECRET_SHAPED_PREFIXES):
        # A patch to a credential file is either an accident or the interesting kind of
        # attempt. Neither is something to apply and run.
        raise _refuse(Refusal.DENYLISTED, path=path, matched="a credential-shaped name")


# ------------------------------------------------------------------ applying it ---


def _apply_hunks_to_text(original: str, hunks: tuple[Hunk, ...], path: str) -> str:
    """Produce the new text, refusing if the context does not match.

    Exact context matching, with no fuzz and no offset search. `patch` will happily apply a
    hunk a few lines from where it claims to belong, which is a fine default for a human
    reviewing the result and a bad one here: the diff was written by a model against a file
    it was shown, and if the file is not that file the safe answer is to stop.
    """
    lines = original.splitlines(keepends=True)
    result: list[str] = []
    cursor = 0

    for hunk in sorted(hunks, key=lambda h: h.old_start):
        begin = hunk.old_start - 1 if hunk.old_count else hunk.old_start
        if begin < cursor or begin > len(lines):
            raise _refuse(
                Refusal.CONTEXT_MISMATCH, path=path, detail="a hunk starts outside the file"
            )

        result.extend(lines[cursor:begin])
        cursor = begin

        entries = hunk.lines
        for position, entry in enumerate(entries):
            if entry.startswith("\\"):
                continue
            # The marker describes the line it follows, so whether the patched file ends with
            # a newline is read from where it sits rather than guessed afterwards. After a
            # `+` line it says the new file ends without one; after a `-` line it describes
            # the file being replaced and changes nothing about the output.
            unterminated = position + 1 < len(entries) and entries[position + 1].startswith("\\")
            content = entry[1:] if entry else ""

            if entry.startswith("+"):
                result.append(content if unterminated else content + "\n")
                continue

            if cursor >= len(lines):
                raise _refuse(
                    Refusal.CONTEXT_MISMATCH, path=path, detail="the hunk runs past the file"
                )
            existing = lines[cursor].rstrip("\n")
            if existing != content:
                # Reported without quoting either line: the file is the repository's and the
                # patch is the model's, and this message is published.
                raise _refuse(Refusal.CONTEXT_MISMATCH, path=path, line=cursor + 1)
            cursor += 1
            if entry.startswith(" ") or entry == "":
                # Copied through exactly as it was, newline or not.
                result.append(lines[cursor - 1])

    result.extend(lines[cursor:])
    return "".join(result)


def apply_patch(
    diff: str, export_root: str, destination: str, settings: Settings
) -> tuple[str, ...]:
    """Validate a diff and apply it to a fresh copy. Returns the paths it changed.

    The export is copied first and never written to. That is not caution about bugs in this
    module -- it is what makes the export's hash the fixed point everything else is compared
    against. A verification run has to be able to say "the same tree, plus this patch", and it
    cannot if the tree moved.

    Validation happens entirely before the copy. There is no reason to spend a copy of a
    repository on a diff that was never going to be applied.
    """
    parsed = parse_patch(diff, settings)
    source = pathlib.Path(export_root)
    for patch in parsed.files:
        check_path(patch.path, source)

    target = pathlib.Path(destination)
    shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True)

    changed: list[str] = []
    for patch in parsed.files:
        file_path = target / patch.path
        if patch.creates and file_path.exists():
            raise _refuse(Refusal.FILE_EXISTS, path=patch.path)
        if not patch.creates and not file_path.is_file():
            raise _refuse(Refusal.MISSING_FILE, path=patch.path)

        if patch.deletes:
            file_path.unlink()
            changed.append(patch.path)
            continue

        original = "" if patch.creates else file_path.read_text(encoding="utf-8")
        updated = _apply_hunks_to_text(original, patch.hunks, patch.path)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(updated, encoding="utf-8")
        changed.append(patch.path)

    return tuple(changed)
