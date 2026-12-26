"""Fetching one commit and exporting it without anything that could execute.

Boundary: the only place this process runs `git`, and the only place a repository's contents
land on the host disk.

The shape is D8, and it is two directories rather than one on purpose:

    staging/   a real repository, with `.git`, its remote and its credential. Never mounted.
    export/    the working tree of one commit and nothing else. The only thing mounted.

`git archive` is what separates them. A sandbox handed `staging/` would be handed
`.git/config` with a remote URL, any `.git/hooks` the repository ships, its `.gitmodules`, and
whatever an LFS filter was configured to run. Handed `export/`, it gets files.

Nothing here runs repository-supplied code. Hooks are pointed at nowhere, submodules are not
recursed, LFS and every other smudge filter is switched off, and the fetch is told not to run
anything on our behalf. A repository is input, not a program.
"""

import asyncio
import contextlib
import logging
import pathlib
import shutil
import tarfile
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Final

from app.core.config import Settings
from app.core.exceptions import (
    RepositoryTooLargeError,
    RevisionUnavailableError,
    SourceFetchError,
)
from app.core.ports import Checkout
from app.core.redaction import Redactor

logger = logging.getLogger(__name__)

TOKEN_ENV_VAR: Final = "PRGUARD_GIT_TOKEN"  # noqa: S105 -- a variable name, not a value
"""Where the installation token is handed to `git`.

In the environment of the git process, not in its argument list: argv is readable by any
process on the host, and a URL carrying a token is written into `.git/config` and into every
proxy log between here and GitHub. The sandbox never sees this variable -- it is set on one
trusted child process that needs it, and nothing in `export/` records that it existed.
"""

AUTH_CONFIG_ARGUMENT: Final = f"--config-env=http.extraHeader={TOKEN_ENV_VAR}"
"""How git is told the credential: by the name of the variable holding it.

`--config-env` (git 2.31 and later) makes git read a configuration value out of the named
environment variable. argv carries the variable's name; the value never appears there, in
`.git/config`, or in any URL. The alternative -- a `credential.helper` shell snippet -- works
too and needs a shell, quoting and a subprocess to get right.

The header is attached to every HTTP request this one invocation makes. That is acceptable
because the URL is constructed here from a validated repository name, and GitHub's redirects
for a renamed repository stay on github.com. It would not be acceptable for a URL that came
from a payload, which is the other reason `_remote_url` exists.
"""

GIT_SAFETY_CONFIG: Final = (
    # Repository hooks are the obvious way a checkout runs code on the host. There is no
    # "disable hooks" switch, so they are pointed somewhere there are none.
    "core.hooksPath=/dev/null",
    # LFS and any other smudge/clean filter would run a program named by the repository.
    "filter.lfs.smudge=",
    "filter.lfs.process=",
    "filter.lfs.required=false",
    # A submodule is another remote fetched on the repository's say-so.
    "submodule.recurse=false",
    # Never stop waiting for someone to type a password that nobody will.
    "core.askPass=",
)

PROCESS_ENV: Final = {
    # Built rather than inherited. A fetch does not need the worker's environment, and the
    # less it carries the less there is to leak into a log or a subprocess.
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_ALLOW_PROTOCOL": "https",
    "GIT_LFS_SKIP_SMUDGE": "1",
    "HOME": "/nonexistent",
    "PATH": "/usr/local/bin:/usr/bin:/bin",
}

TAR_BLOCK_BYTES: Final = 512
TAR_MINIMUM_BYTES: Final = 10_240
"""What an archive costs before it holds anything.

Tar rounds every entry up to a 512-byte block and `git archive` pads the whole file to tar's
default twenty-block factor, so the smallest possible archive is ten kilobytes. The tree cap
is about how much source gets mounted; comparing it directly against the packed file would
refuse a three-line repository for its framing.
"""

ARCHIVE_NAME: Final = "export.tar"
STAGING_DIR: Final = "staging"
EXPORT_DIR: Final = "export"


class GitCheckout:
    """Fetches and exports commits for one worker process.

    Built with the settings and a redactor. The redactor is not decoration: git writes the
    URL it was given into its own error messages, and those messages are logged.
    """

    def __init__(self, settings: Settings, redactor: Redactor, token: str | None = None) -> None:
        self._settings = settings
        self._redactor = redactor
        self._token = token
        # Registered, not merely held. Git quotes the URL it was given in its own error
        # messages, and those messages are logged; this is what makes that safe.
        redactor.add_secret(token)

    # ------------------------------------------------------------------- running git ---

    def _environment(self) -> dict[str, str]:
        env = dict(PROCESS_ENV)
        if self._token is not None:
            env[TOKEN_ENV_VAR] = f"Authorization: Bearer {self._token}"
        return env

    async def _run_git(
        self,
        arguments: Sequence[str],
        *,
        cwd: pathlib.Path,
        env: Mapping[str, str],
        timeout_seconds: float,
    ) -> str:
        """One git invocation, off the event loop and on a leash.

        `create_subprocess_exec` rather than a shell: there is no quoting to get wrong and no
        shell to interpret a branch name as a command. Returns stderr, because git says what
        went wrong there and the caller has to tell a missing commit from a dead network.
        """
        # The subcommand, for the error context: `arguments[0]` is a `-c` flag as often as
        # not, and "git -c failed" says nothing about which stage went wrong.
        subcommand = next((a for a in arguments if not a.startswith("-") and "=" not in a), "git")
        process = await asyncio.create_subprocess_exec(
            "git",
            *arguments,
            cwd=str(cwd),
            env=dict(env),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(timeout_seconds):
                _stdout, stderr = await process.communicate()
        except TimeoutError:
            # Killed rather than left behind: an abandoned fetch keeps writing to a directory
            # this code is about to delete.
            process.kill()
            with contextlib.suppress(ProcessLookupError):
                await process.wait()
            raise SourceFetchError(
                "git did not finish in time",
                context={"command": subcommand, "timeout_seconds": timeout_seconds},
            ) from None

        message = self._redactor.text(stderr.decode("utf-8", errors="replace").strip())
        if process.returncode != 0:
            raise SourceFetchError(
                "git failed",
                context={
                    "command": subcommand,
                    "exit_code": process.returncode,
                    "stderr": message[:2000],
                },
            )
        return message

    # -------------------------------------------------------------------- the stages ---

    @staticmethod
    def _remote_url(repository: str) -> str:
        """Built from the repository's full name, never taken from the delivery.

        A payload carries `clone_url` and `ssh_url`, and using either would let whoever can
        reach the webhook choose the host this fetch authenticates to. The full name is
        validated against `^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$` before it reaches here, which is
        what stops an `@`, a second slash or a scheme turning this into a different URL --
        that pattern is load-bearing, not cosmetic.
        """
        return f"https://github.com/{repository}.git"

    @staticmethod
    def _make_private_directory(path: pathlib.Path) -> None:
        """Create it owner-only from the moment it exists, not after it is populated."""
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o700)

    async def _fetch_into_staging(self, staging: pathlib.Path, repository: str, sha: str) -> None:
        await asyncio.to_thread(self._make_private_directory, staging)
        env = self._environment()
        timeout = self._settings.checkout_timeout_seconds
        config: list[str] = []
        for entry in GIT_SAFETY_CONFIG:
            # Two entries, not one glued together: `git -ccore.hooksPath=...` is an unknown
            # option. Caught by the test that runs a real git, not by the one that records
            # arguments -- a stub validates the caller's assumption, not git's grammar.
            config += ["-c", entry]
        if self._token is not None:
            config.append(AUTH_CONFIG_ARGUMENT)

        await self._run_git(["init", "--quiet"], cwd=staging, env=env, timeout_seconds=timeout)

        try:
            await self._run_git(
                [
                    *config,
                    "fetch",
                    "--quiet",
                    "--depth=1",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "--no-write-fetch-head",
                    self._remote_url(repository),
                    sha,
                ],
                cwd=staging,
                env=env,
                timeout_seconds=timeout,
            )
        except SourceFetchError as error:
            # A commit that is gone and a network that is down both fail here, and they could
            # not want more different handling: one is terminal, the other is worth retrying.
            if _looks_like_a_missing_commit(str(error.context.get("stderr", ""))):
                raise RevisionUnavailableError(
                    "the commit is no longer on the remote",
                    context={"repository": repository, "sha": sha},
                ) from error
            raise

    async def _export(self, staging: pathlib.Path, export: pathlib.Path, sha: str) -> Checkout:
        """`git archive` the commit, then unpack it under the caps."""
        archive = staging.parent / ARCHIVE_NAME
        await self._run_git(
            ["archive", "--format=tar", f"--output={archive}", sha],
            cwd=staging,
            env=self._environment(),
            timeout_seconds=self._settings.checkout_timeout_seconds,
        )

        # A guard on what landed on disk, which on a one-gigabyte host is its own concern.
        # The accurate check is per member below; this one only has to be certain that no
        # archive worth unpacking is refused, which is what the framing allowance buys.
        allowance = max(
            TAR_MINIMUM_BYTES,
            self._settings.checkout_max_bytes
            + TAR_BLOCK_BYTES * (self._settings.checkout_max_files + 2),
        )
        packed = (await asyncio.to_thread(archive.stat)).st_size
        if packed > allowance:
            raise RepositoryTooLargeError(
                "the exported archive is larger than the checkout cap allows",
                context={"bytes": packed, "allowance": allowance},
            )

        await asyncio.to_thread(self._make_private_directory, export)
        return await asyncio.to_thread(self._unpack, archive, export, sha)

    def _unpack(self, archive: pathlib.Path, export: pathlib.Path, sha: str) -> Checkout:
        """Unpack the archive, counting as it goes. Runs in a thread: `tarfile` blocks.

        `filter="data"` is the whole security argument for this function. It refuses absolute
        paths, anything reaching outside the destination with `..`, symlinks and hard links
        pointing out of the tree, device files, and setuid bits. Without it a crafted archive
        writes wherever this process can write; `git archive` is not supposed to produce one,
        but "not supposed to" is not a boundary.
        """
        max_files = self._settings.checkout_max_files
        max_bytes = self._settings.checkout_max_bytes
        files = 0
        total = 0

        with tarfile.open(archive, mode="r:") as tar:
            while (member := tar.next()) is not None:
                if member.isdir():
                    tar.extract(member, export, filter="data")
                    continue
                files += 1
                total += member.size
                if files > max_files:
                    raise RepositoryTooLargeError(
                        "the exported tree holds more files than the checkout cap allows",
                        context={"files": files, "limit": max_files},
                    )
                if total > max_bytes:
                    # Counted from the headers as they are read, so a tar that claims to
                    # expand to a terabyte is refused rather than unpacked.
                    raise RepositoryTooLargeError(
                        "the exported tree is larger than the checkout cap allows",
                        context={"bytes": total, "limit": max_bytes},
                    )
                tar.extract(member, export, filter="data")

        return Checkout(
            export_path=str(export), commit_sha=sha, file_count=files, total_bytes=total
        )

    # ------------------------------------------------------------------ the interface ---

    @contextlib.asynccontextmanager
    async def checkout(self, *, repository: str, sha: str, job_id: str) -> AsyncIterator[Checkout]:
        """Fetch `sha`, yield a clean export of it, and remove everything afterwards.

        The cleanup is in a `finally`, so it runs when the fetch fails, when a cap refuses the
        tree, when the job's deadline cancels the task, and when the review simply finishes.
        A worker on a one-gigabyte host cannot afford a directory that outlives its job.
        """
        root = pathlib.Path(self._settings.workspace_root) / job_id
        staging = root / STAGING_DIR
        export = root / EXPORT_DIR
        try:
            await asyncio.to_thread(self._make_private_directory, root)
            await self._fetch_into_staging(staging, repository, sha)
            result = await self._export(staging, export, sha)
            logger.info(
                "checkout exported",
                extra={
                    "repository": repository,
                    "sha": sha,
                    "files": result.file_count,
                    "bytes": result.total_bytes,
                },
            )
            yield result
        finally:
            # `ignore_errors`, because a cleanup that raises would replace the real failure
            # with its own, and the leftover directory is the lesser problem to report.
            await asyncio.to_thread(shutil.rmtree, root, ignore_errors=True)
            if await asyncio.to_thread(root.exists):
                logger.error("the workspace could not be removed", extra={"path": str(root)})


_MISSING_COMMIT_MARKERS: Final = (
    "couldn't find remote ref",
    "could not find remote ref",
    "not our ref",
    "upload-pack: not our ref",
    "did not send all necessary objects",
    "unadvertised object",
)


def _looks_like_a_missing_commit(stderr: str) -> bool:
    """Whether git is saying the commit is gone rather than unreachable.

    Matching on message text is unpleasant and it is what git offers: the exit code is 128 for
    both. Kept narrow and listed in one place, so a false negative is a retried fetch that
    fails again rather than a wrong answer.
    """
    lowered = stderr.lower()
    return any(marker in lowered for marker in _MISSING_COMMIT_MARKERS)
