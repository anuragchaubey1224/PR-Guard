"""Two-stage offline dependency materialization.

Boundary: turns a pull request's declared dependencies into a read-only `/deps` directory
without ever executing untrusted code with network access.

Stage A runs `pip download --only-binary=:all:` with network from a trusted, secret-free
container. Because only wheels are accepted, no package code is executed: this stage
handles untrusted *data* with a trusted tool. Stage B installs those wheels offline with
`--no-index --find-links` into `/deps`. The untrusted test container then mounts `/deps`
read-only with PYTHONPATH and never runs a package manager.

Requirements naming VCS, URL, local-path or editable sources, and packages published
without a wheel, are rejected as policy failures and reported by name. Both stages use the
same image digest as the sandbox so the resulting binaries match its ABI.
"""

import dataclasses
import logging
import pathlib
import re
import tomllib
from typing import Final

from packaging.requirements import InvalidRequirement
from packaging.requirements import Requirement as Pep508Requirement

from app.core.config import Settings
from app.core.exceptions import (
    UnsupportedEcosystemError,
    UnsupportedRequirementError,
)

logger = logging.getLogger(__name__)

MANIFEST_NAMES: Final = (
    "requirements.txt",
    "requirements-dev.txt",
    "requirements-test.txt",
    "dev-requirements.txt",
    "test-requirements.txt",
)
"""The files this version reads, by exact name.

A fixed list rather than a glob. `requirements*.txt` would also match `requirements.in`,
which is pip-compile's input and names constraints rather than resolved versions, and
`requirements-docs.txt`, which installs a documentation toolchain nobody is going to test.
"""

PYPROJECT: Final = "pyproject.toml"

REFUSED_OPTIONS: Final = {
    "-e": "an editable install",
    "--editable": "an editable install",
    "-i": "an alternative package index",
    "--index-url": "an alternative package index",
    "--extra-index-url": "an additional package index",
    "-f": "a find-links source",
    "--find-links": "a find-links source",
    "--trusted-host": "an unverified host",
    "--pre": "pre-release versions",
    "--no-binary": "a source build",
    "--only-binary": "a build policy of its own",
    "--constraint": "a constraints file",
    "-c": "a constraints file",
    "--requirement": "another requirements file",
    "-r": "another requirements file",
}
"""Options a requirements file may not carry, and what each one would do.

Every one of these changes where code comes from or how it is built, and the networked
download stage would obey them. `--index-url` is the sharpest: whoever can open a pull
request would choose the index that stage fetches from.

`-r` is refused rather than followed. Following it means resolving a path out of a file
inside an untrusted export, and `-r ../../etc/passwd` is the obvious first thing to try.
"""

VCS_SCHEMES: Final = ("git+", "hg+", "svn+", "bzr+")

_HASH_OPTION: Final = re.compile(r"--hash[=\s]+(?P<value>[A-Za-z0-9_]+:[0-9a-fA-F]+)")

_COMMENT: Final = re.compile(r"(^|\s)#.*$")
"""A comment starts at a `#` that begins the line or follows whitespace.

pip's own rule, and worth matching exactly: `httpx==0.28.1  # the client` is an ordinary line
in a requirements file, and a parser that refuses it refuses a great many real repositories.
Not any `#` at all, because a URL fragment such as `#egg=` carries one without whitespace --
those lines are refused for being URLs, but for that reason rather than by accident.
"""


@dataclasses.dataclass(frozen=True, slots=True)
class DeclaredRequirement:
    """One dependency, reduced to what this version will act on.

    A name, a specifier, extras, a marker and whatever hashes came with it. Deliberately not
    the original line: re-emitting what was parsed, rather than passing the text through, is
    what makes it impossible for an option to survive validation by hiding in whitespace or a
    line continuation.
    """

    name: str
    specifier: str
    extras: tuple[str, ...]
    marker: str | None
    hashes: tuple[str, ...]
    source: str

    def as_line(self) -> str:
        extras = f"[{','.join(self.extras)}]" if self.extras else ""
        marker = f" ; {self.marker}" if self.marker else ""
        hashes = "".join(f" --hash={value}" for value in self.hashes)
        return f"{self.name}{extras}{self.specifier}{marker}{hashes}"


@dataclasses.dataclass(frozen=True, slots=True)
class RequirementSet:
    """Everything that will be downloaded, and where it was declared."""

    requirements: tuple[DeclaredRequirement, ...]
    sources: tuple[str, ...]

    @property
    def requires_hashes(self) -> bool:
        """Whether pip will be in hash-checking mode, which is all or nothing.

        If any requirement carries a hash, pip demands one for every requirement including
        transitive ones. A manifest produced by pip-compile has them all; one with a few
        hand-added hashes does not, and that failure belongs to the manifest.
        """
        return any(requirement.hashes for requirement in self.requirements)

    def as_requirements_file(self) -> str:
        lines = [requirement.as_line() for requirement in self.requirements]
        return "\n".join(lines) + ("\n" if lines else "")


def _refuse(line: str, reason: str, source: str) -> UnsupportedRequirementError:
    """Build the refusal, naming the line so the comment can say which one.

    The line is quoted back because a report that says "a requirement was refused" sends its
    reader to search a file they cannot see from the comment.
    """
    return UnsupportedRequirementError(
        f"a requirement names {reason}, which this version will not install",
        context={"requirement": line[:200], "source": source},
    )


def _without_comment(line: str) -> str:
    return _COMMENT.sub("", line)


def parse_requirements_text(text: str, *, source: str) -> list[DeclaredRequirement]:
    """Read a requirements file, refusing anything that is not a name and a specifier.

    Continuations are joined first, then comments removed, in that order because pip uses it.
    A line ending in a backslash is one requirement split across two lines, and reading the
    halves separately refuses a file that pip accepts -- `httpx \\` on its own is not a
    requirement. The join is there for that, not as a barrier: an option split across a
    continuation is refused either way, because whichever half carries the dash is refused on
    its own.
    """
    joined = text.replace("\\\n", " ")
    parsed: list[DeclaredRequirement] = []

    for raw in joined.splitlines():
        line = _without_comment(raw).strip()
        if not line:
            continue

        # Options are checked before parsing, because `packaging` would reject most of them
        # as a syntax error and the reason given would be useless to whoever reads the comment.
        first = line.split()[0].split("=", 1)[0]
        if first in REFUSED_OPTIONS:
            raise _refuse(line, REFUSED_OPTIONS[first], source)
        if line.startswith("-"):
            raise _refuse(line, f"the option {first}", source)

        hashes = tuple(match.group("value") for match in _HASH_OPTION.finditer(line))
        without_hashes = _HASH_OPTION.sub("", line).strip()

        if without_hashes.lower().startswith(VCS_SCHEMES):
            raise _refuse(line, "a version-control checkout", source)

        try:
            requirement = Pep508Requirement(without_hashes)
        except InvalidRequirement as error:
            raise _refuse(line, f"something this version cannot read ({error})", source) from error

        if requirement.url is not None:
            # A direct reference: `thing @ https://...`, or a local path. Either names where
            # the code comes from, and neither is a package index.
            raise _refuse(line, "a direct URL or path reference", source)

        parsed.append(
            DeclaredRequirement(
                name=requirement.name,
                specifier=str(requirement.specifier),
                extras=tuple(sorted(requirement.extras)),
                marker=str(requirement.marker) if requirement.marker else None,
                hashes=hashes,
                source=source,
            )
        )

    return parsed


def parse_pyproject(text: str, *, source: str) -> list[DeclaredRequirement]:
    """Read `[project].dependencies`, and nothing else.

    Not the optional dependencies: installing every extra a project declares is how a review
    of a small change ends up downloading a machine-learning stack. Not `[tool.poetry]`
    either -- its dependency syntax is its own, and claiming support this version does not
    have is worse than saying so.
    """
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise UnsupportedEcosystemError(
            "pyproject.toml could not be read", context={"source": source, "error": str(error)}
        ) from error

    project = document.get("project")
    if not isinstance(project, dict):
        if "tool" in document and "poetry" in document.get("tool", {}):
            raise UnsupportedEcosystemError(
                "the project declares its dependencies through Poetry, which this version "
                "does not read",
                context={"source": source},
            )
        return []

    declared = project.get("dependencies", [])
    if not isinstance(declared, list):
        raise UnsupportedEcosystemError(
            "the project's dependencies are not a list", context={"source": source}
        )

    return parse_requirements_text("\n".join(str(entry) for entry in declared), source=source)


def discover_manifests(export_root: pathlib.Path) -> list[pathlib.Path]:
    """Find the dependency manifests, at the top of the export only.

    Not a recursive search. A monorepo holds a dozen `requirements.txt` files belonging to
    components this pull request does not touch, and installing all of them turns a two-line
    change into a download of everything the repository has ever depended on. Depth is also a
    traversal question: a recursive search follows whatever directory structure the export
    contains.
    """
    return [path for name in (*MANIFEST_NAMES, PYPROJECT) if (path := export_root / name).is_file()]


def validate_requirements(export_root: pathlib.Path, settings: Settings) -> RequirementSet:
    """Read and check every manifest in the export, or refuse with the reason.

    Runs on the host, on data from an untrusted repository, and executes nothing: a manifest
    is read as text, never imported and never handed to a build backend. That is the whole
    point of the wheels-only rule -- the stage with network handles untrusted data with a
    trusted tool rather than running untrusted code.
    """
    manifests = discover_manifests(export_root)
    if not manifests:
        # Not an error. A repository with no declared dependencies is a repository whose
        # tests may well run against the standard library and pytest alone.
        return RequirementSet(requirements=(), sources=())

    total_bytes = 0
    collected: list[DeclaredRequirement] = []
    sources: list[str] = []

    for manifest in manifests:
        raw = manifest.read_bytes()
        total_bytes += len(raw)
        if total_bytes > settings.max_requirements_bytes:
            raise UnsupportedRequirementError(
                "the dependency manifests are larger than the cap allows",
                context={"bytes": total_bytes, "limit": settings.max_requirements_bytes},
            )

        text = raw.decode("utf-8", errors="replace")
        source = manifest.name
        sources.append(source)
        if source == PYPROJECT:
            collected.extend(parse_pyproject(text, source=source))
        else:
            collected.extend(parse_requirements_text(text, source=source))

    if len(collected) > settings.max_requirements:
        # A count cap rather than only a byte cap: a short file can name two thousand
        # packages, and the download stage would spend its whole timeout on them.
        raise UnsupportedRequirementError(
            "the pull request declares more dependencies than the cap allows",
            context={"requirements": len(collected), "limit": settings.max_requirements},
        )

    deduplicated = _deduplicate(collected)
    logger.info(
        "requirements validated",
        extra={"requirements": len(deduplicated), "sources": sources},
    )
    return RequirementSet(requirements=tuple(deduplicated), sources=tuple(sources))


def _deduplicate(requirements: list[DeclaredRequirement]) -> list[DeclaredRequirement]:
    """Collapse identical entries, keeping the first and every distinct constraint.

    Two manifests naming `pytest` identically is ordinary and means one download. Two naming
    it differently is a conflict, and it is pip's job to say so rather than this function's
    to pick a winner -- silently dropping one would install a version the repository never
    asked for.
    """
    seen: set[tuple[str, str, tuple[str, ...], str | None]] = set()
    unique: list[DeclaredRequirement] = []
    for requirement in requirements:
        identity = (
            requirement.name.lower(),
            requirement.specifier,
            requirement.extras,
            requirement.marker,
        )
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(requirement)
    return unique
