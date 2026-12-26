"""What the checkout does with the token, and what it refuses to run.

These are the tests that matter for this module. A repository is input, not a program, and
the two ways that goes wrong are handing its code somewhere it runs and handing its author
our credential. Everything here is about one of those.

The tests that actually fetch and export are in the integration tier: they need a real `git`.
"""

import pathlib
from typing import Any

import pytest

from app.core.config import Settings
from app.core.ports import SourceFetcher
from app.core.redaction import REDACTED, Redactor
from app.services.git_checkout import (
    AUTH_CONFIG_ARGUMENT,
    GIT_SAFETY_CONFIG,
    PROCESS_ENV,
    TOKEN_ENV_VAR,
    GitCheckout,
    _looks_like_a_missing_commit,
)

pytestmark = pytest.mark.unit

TOKEN = "ghs_a_very_secret_installation_token"


class Invocation:
    """One recorded `git` call."""

    def __init__(self, arguments: Any, env: Any) -> None:
        self.arguments = [str(a) for a in arguments]
        self.env = dict(env)


@pytest.fixture
def recorded_git(monkeypatch: pytest.MonkeyPatch) -> list[Invocation]:
    """Record every invocation and run none of them."""
    calls: list[Invocation] = []

    async def fake_run(
        _self: GitCheckout, arguments: Any, *, cwd: Any, env: Any, timeout_seconds: float
    ) -> str:
        calls.append(Invocation(arguments, env))
        return ""

    monkeypatch.setattr(GitCheckout, "_run_git", fake_run)
    return calls


def a_checkout(tmp_path: pathlib.Path, token: str | None = TOKEN) -> GitCheckout:
    settings = Settings(_env_file=None, workspace_root=str(tmp_path / "workspaces"))
    return GitCheckout(settings, Redactor(), token)


class TestThePortIsSatisfied:
    def test_it_is_a_source_fetcher(self, tmp_path: pathlib.Path) -> None:
        fetcher: SourceFetcher = a_checkout(tmp_path)

        assert fetcher is not None


class TestTheTokenStaysOutOfArgv:
    async def test_no_argument_contains_it(
        self, tmp_path: pathlib.Path, recorded_git: list[Invocation]
    ) -> None:
        """argv is readable by any process on the host.

        A token in a fetch URL is also written into `.git/config` and into every proxy log
        between here and GitHub, which is why the credential helper's awkwardness is worth it.
        """
        checkout = a_checkout(tmp_path)

        with pytest.raises(Exception):  # noqa: B017, PT011 -- the export has nothing to pack
            async with checkout.checkout(repository="acme/widgets", sha="a" * 40, job_id="j1"):
                pass

        assert recorded_git, "no git call was recorded, so this test proves nothing"
        for call in recorded_git:
            assert not any(TOKEN in argument for argument in call.arguments)

    async def test_it_is_in_the_environment_instead(
        self, tmp_path: pathlib.Path, recorded_git: list[Invocation]
    ) -> None:
        checkout = a_checkout(tmp_path)

        with pytest.raises(Exception):  # noqa: B017, PT011
            async with checkout.checkout(repository="acme/widgets", sha="a" * 40, job_id="j2"):
                pass

        fetch = next(c for c in recorded_git if "fetch" in c.arguments)
        # The whole header, since that is what `http.extraHeader` expects to be handed.
        assert fetch.env[TOKEN_ENV_VAR] == f"Authorization: Bearer {TOKEN}"

    async def test_the_argument_names_the_variable_rather_than_the_value(
        self, tmp_path: pathlib.Path, recorded_git: list[Invocation]
    ) -> None:
        # Expansion happens in the shell git spawns, from the environment, not here.
        checkout = a_checkout(tmp_path)

        with pytest.raises(Exception):  # noqa: B017, PT011
            async with checkout.checkout(repository="acme/widgets", sha="a" * 40, job_id="j3"):
                pass

        fetch = next(c for c in recorded_git if "fetch" in c.arguments)
        authorisation = next(a for a in fetch.arguments if a.startswith("--config-env="))
        assert authorisation.endswith(f"={TOKEN_ENV_VAR}")
        assert TOKEN not in authorisation

    async def test_without_a_token_no_helper_is_configured(
        self, tmp_path: pathlib.Path, recorded_git: list[Invocation]
    ) -> None:
        # A public repository needs no credential, and configuring one that resolves to
        # nothing would make every failure look like an authentication problem.
        checkout = a_checkout(tmp_path, token=None)

        with pytest.raises(Exception):  # noqa: B017, PT011
            async with checkout.checkout(repository="acme/widgets", sha="a" * 40, job_id="j4"):
                pass

        fetch = next(c for c in recorded_git if "fetch" in c.arguments)
        assert AUTH_CONFIG_ARGUMENT not in fetch.arguments
        assert TOKEN_ENV_VAR not in fetch.env

    def test_it_is_registered_with_the_redactor(self, tmp_path: pathlib.Path) -> None:
        # Git quotes the URL it was given in its own error messages, and those are logged.
        redactor = Redactor()
        GitCheckout(Settings(_env_file=None), redactor, TOKEN)

        assert redactor.text(f"fatal: could not read from {TOKEN}@github.com") == (
            f"fatal: could not read from {REDACTED}@github.com"
        )


class TestNothingTheRepositoryShipsIsRun:
    @pytest.mark.parametrize(
        "setting",
        [
            "core.hooksPath=/dev/null",
            "filter.lfs.smudge=",
            "filter.lfs.process=",
            "submodule.recurse=false",
        ],
    )
    async def test_the_fetch_disables_it(
        self, tmp_path: pathlib.Path, recorded_git: list[Invocation], setting: str
    ) -> None:
        """Each of these is a way a checkout runs code the repository chose.

        Hooks have no switch, so they are pointed somewhere there are none; a smudge filter
        names a program; a submodule is another remote fetched on the repository's say-so.
        """
        checkout = a_checkout(tmp_path)

        with pytest.raises(Exception):  # noqa: B017, PT011
            async with checkout.checkout(repository="acme/widgets", sha="a" * 40, job_id="j5"):
                pass

        fetch = next(c for c in recorded_git if "fetch" in c.arguments)
        # Two argv entries. Asserting the glued form is what this test did at first, and it
        # passed against a stub while real git answered "unknown option".
        pairs = list(zip(fetch.arguments, fetch.arguments[1:], strict=False))
        assert ("-c", setting) in pairs

    async def test_submodules_are_not_recursed_on_the_command_line_either(
        self, tmp_path: pathlib.Path, recorded_git: list[Invocation]
    ) -> None:
        checkout = a_checkout(tmp_path)

        with pytest.raises(Exception):  # noqa: B017, PT011
            async with checkout.checkout(repository="acme/widgets", sha="a" * 40, job_id="j6"):
                pass

        fetch = next(c for c in recorded_git if "fetch" in c.arguments)
        assert "--no-recurse-submodules" in fetch.arguments

    def test_only_https_is_permitted(self) -> None:
        # Not `file`, not `ext`, and above all not `ext::`, which names a command to run.
        assert PROCESS_ENV["GIT_ALLOW_PROTOCOL"] == "https"

    def test_no_prompt_can_stall_the_worker(self) -> None:
        assert PROCESS_ENV["GIT_TERMINAL_PROMPT"] == "0"
        assert "core.askPass=" in GIT_SAFETY_CONFIG

    def test_the_host_configuration_is_ignored(self) -> None:
        # Whatever is in /etc/gitconfig or a developer's ~/.gitconfig is not part of this.
        assert PROCESS_ENV["GIT_CONFIG_NOSYSTEM"] == "1"
        assert PROCESS_ENV["GIT_CONFIG_GLOBAL"] == "/dev/null"

    def test_the_credential_is_passed_by_variable_name(self) -> None:
        # `--config-env` makes git read the value out of the named variable, so argv carries
        # the name and nothing else.
        assert AUTH_CONFIG_ARGUMENT.startswith("--config-env=http.extraHeader=")
        assert AUTH_CONFIG_ARGUMENT.endswith(TOKEN_ENV_VAR)


class TestTheRemoteCannotBeRedirected:
    def test_the_url_is_built_from_the_name(self) -> None:
        assert GitCheckout._remote_url("acme/widgets") == "https://github.com/acme/widgets.git"

    @pytest.mark.parametrize(
        "hostile",
        [
            "evil.com/acme/widgets",
            "acme/widgets@evil.com",
            "acme/widgets#@evil.com",
        ],
    )
    def test_a_name_that_could_redirect_never_reaches_here(self, hostile: str) -> None:
        """The validation upstream is what makes this safe, so it is asserted here too.

        A payload carries `clone_url` and `ssh_url`, and trusting either would let whoever can
        reach the webhook choose the host this fetch authenticates to. The name pattern is
        the thing standing in the way.
        """
        from app.api.schemas import Repository

        with pytest.raises(ValueError, match="full_name"):
            Repository(id=1, full_name=hostile)


class TestTellingAMissingCommitFromADeadNetwork:
    @pytest.mark.parametrize(
        "stderr",
        [
            "fatal: couldn't find remote ref deadbeef",
            "error: Server does not allow request for unadvertised object abc123",
            "fatal: remote error: upload-pack: not our ref deadbeef",
            "fatal: the remote end did not send all necessary objects",
        ],
    )
    def test_gits_ways_of_saying_it_is_gone(self, stderr: str) -> None:
        # Terminal: a commit that is gone stays gone, and retrying spends the budget proving
        # it. Matching on message text is unpleasant and it is what git offers -- the exit
        # code is 128 either way.
        assert _looks_like_a_missing_commit(stderr) is True

    @pytest.mark.parametrize(
        "stderr",
        [
            "fatal: unable to access 'https://github.com/acme/widgets.git/': Could not resolve host",
            "fatal: Authentication failed",
            "error: RPC failed; curl 56 recv failure",
            "",
        ],
    )
    def test_everything_else_stays_retryable(self, stderr: str) -> None:
        assert _looks_like_a_missing_commit(stderr) is False
