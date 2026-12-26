"""Fetch and export, with a real `git` against a repository on disk.

No network: the remote is a bare repository in a temporary directory, reached over `file://`.
Production permits only `https`, so the subclass below widens that for the test and a unit
test asserts the production value separately -- the widening is the one thing here that is
not what runs in production, and it is stated rather than hidden.

The gate for this phase lives here: the export is the requested commit, it has no `.git`, and
the token appears nowhere in it.
"""

import pathlib
import subprocess
import tarfile
from typing import Any

import pytest

from app.core.config import Settings
from app.core.exceptions import RepositoryTooLargeError, RevisionUnavailableError, SourceFetchError
from app.core.redaction import Redactor
from app.services.git_checkout import PROCESS_ENV, GitCheckout

pytestmark = pytest.mark.integration

TOKEN = "ghs_a_very_secret_installation_token"


class LocalGitCheckout(GitCheckout):
    """The real thing, pointed at a repository on disk."""

    def __init__(self, settings: Settings, redactor: Redactor, remote: str, token: str | None):
        super().__init__(settings, redactor, token)
        self._remote = remote

    def _remote_url(self, repository: str) -> str:  # type: ignore[override]
        return self._remote

    def _environment(self) -> dict[str, str]:
        env = super()._environment()
        # The only departure from production in this file.
        env["GIT_ALLOW_PROTOCOL"] = "https:file"
        return env


def git(*arguments: str, cwd: pathlib.Path) -> str:
    """Run git for the fixtures, not for the code under test."""
    result = subprocess.run(  # noqa: S603
        ["git", *arguments],  # noqa: S607
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(cwd),
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        },
    )
    return result.stdout.strip()


@pytest.fixture
def remote(tmp_path: pathlib.Path) -> dict[str, Any]:
    """A repository with two commits, a hook, and a file that is not source.

    Two commits so that "the export is the commit we asked for" can be distinguished from
    "the export is whatever the branch points at now".
    """
    source = tmp_path / "source"
    source.mkdir()
    git("init", "--quiet", "--initial-branch=main", cwd=source)

    (source / "app.py").write_text("print('first')\n")
    (source / "README.md").write_text("# widgets\n")
    git("add", ".", cwd=source)
    git("commit", "--quiet", "-m", "first", cwd=source)
    first = git("rev-parse", "HEAD", cwd=source)

    (source / "app.py").write_text("print('second')\n")
    (source / "added_later.py").write_text("x = 2\n")
    git("add", ".", cwd=source)
    git("commit", "--quiet", "-m", "second", cwd=source)
    second = git("rev-parse", "HEAD", cwd=source)

    # A hook, which `git archive` does not carry and a clone would.
    hooks = source / ".git" / "hooks"
    marker = tmp_path / "the-hook-ran"
    (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch {marker}\n")
    (hooks / "post-checkout").chmod(0o755)

    bare = tmp_path / "remote.git"
    git("clone", "--quiet", "--bare", str(source), str(bare), cwd=tmp_path)
    return {"url": f"file://{bare}", "first": first, "second": second, "hook_marker": marker}


def present(path: pathlib.Path) -> bool:
    """Filesystem questions, asked from a synchronous helper.

    Not for the event loop's sake -- nothing is waiting on these tests -- but because the
    linter rule that forbids blocking path calls in a coroutine is one this project wants
    applied everywhere, and a helper is a better answer to it than a suppression.
    """
    return path.exists()


def nested_git_directories(root: pathlib.Path) -> list[str]:
    return [str(path) for path in root.rglob(".git")]


def files_containing(root: pathlib.Path, needle: str) -> list[str]:
    return [
        str(path)
        for path in root.rglob("*")
        if path.is_file() and needle in path.read_bytes().decode("utf-8", "replace")
    ]


def fetcher(tmp_path: pathlib.Path, remote_url: str, **overrides: Any) -> LocalGitCheckout:
    settings = Settings(_env_file=None, workspace_root=str(tmp_path / "workspaces"), **overrides)
    return LocalGitCheckout(settings, Redactor(), remote_url, TOKEN)


class TestThePhaseGate:
    async def test_the_export_is_the_commit_that_was_asked_for(
        self, tmp_path: pathlib.Path, remote: dict[str, Any]
    ) -> None:
        """Not the branch tip: the exact commit.

        A job accepted for one revision must review that revision. Reviewing whatever the
        branch points at by the time the worker gets to it is how a report describes code the
        author never wrote.
        """
        async with fetcher(tmp_path, remote["url"]).checkout(
            repository="acme/widgets", sha=remote["first"], job_id="gate"
        ) as checkout:
            export = pathlib.Path(checkout.export_path)

            assert (export / "app.py").read_text() == "print('first')\n"
            assert not present(export / "added_later.py")
            assert checkout.commit_sha == remote["first"]

    async def test_the_export_has_no_git_directory(
        self, tmp_path: pathlib.Path, remote: dict[str, Any]
    ) -> None:
        """The whole reason for `git archive` rather than a clone.

        `.git` carries the remote URL, the credential that reached it, any hooks the
        repository ships, and its submodule configuration. None of that belongs in a sandbox.
        """
        async with fetcher(tmp_path, remote["url"]).checkout(
            repository="acme/widgets", sha=remote["second"], job_id="nogit"
        ) as checkout:
            export = pathlib.Path(checkout.export_path)

            assert not present(export / ".git")
            assert nested_git_directories(export) == []

    async def test_the_token_appears_nowhere_in_the_export(
        self, tmp_path: pathlib.Path, remote: dict[str, Any]
    ) -> None:
        async with fetcher(tmp_path, remote["url"]).checkout(
            repository="acme/widgets", sha=remote["second"], job_id="notoken"
        ) as checkout:
            found = files_containing(pathlib.Path(checkout.export_path), TOKEN)

        assert found == []

    async def test_no_hook_the_repository_ships_is_run(
        self, tmp_path: pathlib.Path, remote: dict[str, Any]
    ) -> None:
        async with fetcher(tmp_path, remote["url"]).checkout(
            repository="acme/widgets", sha=remote["second"], job_id="nohooks"
        ):
            pass

        assert not present(remote["hook_marker"])


class TestCleanup:
    async def test_the_workspace_is_gone_afterwards(
        self, tmp_path: pathlib.Path, remote: dict[str, Any]
    ) -> None:
        async with fetcher(tmp_path, remote["url"]).checkout(
            repository="acme/widgets", sha=remote["second"], job_id="clean"
        ) as checkout:
            export = pathlib.Path(checkout.export_path)
            assert present(export)

        assert not present(export)
        assert not present(tmp_path / "workspaces" / "clean")

    async def test_it_is_gone_even_when_the_fetch_fails(self, tmp_path: pathlib.Path) -> None:
        """The case that actually leaks.

        A host with a gigabyte of disk cannot afford a directory per failed job, and a failed
        fetch is the most common failure there is.
        """
        broken = fetcher(tmp_path, f"file://{tmp_path / 'nothing-here.git'}")

        with pytest.raises(SourceFetchError):
            async with broken.checkout(repository="acme/widgets", sha="a" * 40, job_id="failed"):
                pass

        assert not present(tmp_path / "workspaces" / "failed")

    async def test_it_is_gone_when_the_body_of_the_block_raises(
        self, tmp_path: pathlib.Path, remote: dict[str, Any]
    ) -> None:
        # The review itself failing must not leave the tree behind either.
        with pytest.raises(RuntimeError):
            async with fetcher(tmp_path, remote["url"]).checkout(
                repository="acme/widgets", sha=remote["second"], job_id="raised"
            ):
                raise RuntimeError("the review blew up")

        assert not present(tmp_path / "workspaces" / "raised")


class TestAMissingCommit:
    async def test_it_is_terminal_rather_than_retried(
        self, tmp_path: pathlib.Path, remote: dict[str, Any]
    ) -> None:
        # A force-push makes this ordinary. Classing it as infrastructure would spend every
        # retry proving a commit is still gone.
        with pytest.raises(RevisionUnavailableError) as caught:
            async with fetcher(tmp_path, remote["url"]).checkout(
                repository="acme/widgets", sha="0" * 40, job_id="missing"
            ):
                pass

        assert caught.value.retryable is False


class TestTheCaps:
    async def test_too_many_files_is_refused(
        self, tmp_path: pathlib.Path, remote: dict[str, Any]
    ) -> None:
        with pytest.raises(RepositoryTooLargeError) as caught:
            async with fetcher(tmp_path, remote["url"], checkout_max_files=2).checkout(
                repository="acme/widgets", sha=remote["second"], job_id="manyfiles"
            ):
                pass

        assert caught.value.retryable is False
        assert not present(tmp_path / "workspaces" / "manyfiles")

    async def test_too_many_bytes_is_refused(
        self, tmp_path: pathlib.Path, remote: dict[str, Any]
    ) -> None:
        with pytest.raises(RepositoryTooLargeError):
            async with fetcher(tmp_path, remote["url"], checkout_max_bytes=16).checkout(
                repository="acme/widgets", sha=remote["second"], job_id="manybytes"
            ):
                pass

    async def test_a_tree_within_the_caps_is_exported(
        self, tmp_path: pathlib.Path, remote: dict[str, Any]
    ) -> None:
        # The caps are maximums, not thresholds to fall short of.
        async with fetcher(
            tmp_path, remote["url"], checkout_max_files=3, checkout_max_bytes=4096
        ).checkout(repository="acme/widgets", sha=remote["second"], job_id="within") as result:
            assert result.file_count == 3


class TestAnArchiveThatReachesOutOfTheTree:
    async def test_an_absolute_symlink_is_refused(self, tmp_path: pathlib.Path) -> None:
        """What `filter="data"` is for.

        `git archive` is not supposed to produce an archive that writes outside its
        destination, and "not supposed to" is not a boundary. A repository can hold a symlink
        to anywhere, and unpacking one without a filter puts it in the sandbox's mount.
        """
        source = tmp_path / "linky"
        source.mkdir()
        git("init", "--quiet", "--initial-branch=main", cwd=source)
        (source / "ok.txt").write_text("fine\n")
        (source / "escape").symlink_to("/etc/passwd")
        git("add", ".", cwd=source)
        git("commit", "--quiet", "-m", "with a link out", cwd=source)
        sha = git("rev-parse", "HEAD", cwd=source)
        bare = tmp_path / "linky.git"
        git("clone", "--quiet", "--bare", str(source), str(bare), cwd=tmp_path)

        with pytest.raises(tarfile.AbsoluteLinkError):
            async with fetcher(tmp_path, f"file://{bare}").checkout(
                repository="acme/widgets", sha=sha, job_id="escape"
            ):
                pass

        assert not present(tmp_path / "workspaces" / "escape")


class TestProductionStillOnlyAllowsHttps:
    def test_the_widening_above_is_only_in_this_file(self) -> None:
        # Stated rather than hidden: the subclass permits `file://`, the shipped code does not.
        assert PROCESS_ENV["GIT_ALLOW_PROTOCOL"] == "https"
