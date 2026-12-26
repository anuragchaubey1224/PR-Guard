"""The skip rule.

A delivery can satisfy more than one rule at once, so most of what matters here is
precedence: which reason gets recorded, and which rules a setting or an allowlist may not
override. Getting that wrong is quiet -- the delivery is still skipped, just filed under the
wrong reason, or admitted when it should not have been.
"""

from typing import Any

import pytest

from app.api.schemas import PullRequestEvent
from app.api.skip_policy import skip_reason_for
from app.core.config import Settings
from app.core.enums import SkipReason

pytestmark = pytest.mark.unit

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
INTERNAL_REPO_ID = 42


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


def delivery(
    *,
    fork: bool = False,
    draft: bool = False,
    author: dict[str, str] | None = None,
) -> PullRequestEvent:
    """A human-opened pull request on an internal branch, unless told otherwise."""
    head_repo_id = 99 if fork else INTERNAL_REPO_ID
    return PullRequestEvent.model_validate(
        {
            "action": "opened",
            "repository": {"id": INTERNAL_REPO_ID, "full_name": "acme/widgets"},
            "pull_request": {
                "number": 7,
                "draft": draft,
                "head": {"sha": HEAD_SHA, "repo": {"id": head_repo_id}},
                "base": {"sha": BASE_SHA},
                "user": author if author is not None else {"login": "dev", "type": "User"},
            },
        }
    )


def bot(login: str = "dependabot[bot]") -> dict[str, str]:
    return {"login": login, "type": "Bot"}


class TestTheDefaultConfiguration:
    def test_an_ordinary_pull_request_runs(self) -> None:
        assert skip_reason_for(delivery(), settings()) is None

    def test_a_fork_is_skipped(self) -> None:
        assert skip_reason_for(delivery(fork=True), settings()) is SkipReason.FORK

    def test_a_draft_is_skipped(self) -> None:
        assert skip_reason_for(delivery(draft=True), settings()) is SkipReason.DRAFT

    def test_a_bot_is_skipped(self) -> None:
        assert skip_reason_for(delivery(author=bot()), settings()) is SkipReason.BOT_AUTHOR

    def test_a_pull_request_from_a_deleted_account_still_runs(self) -> None:
        # No author is not the same as a bot author.
        assert skip_reason_for(delivery(author=None), settings()) is None


class TestPrecedence:
    """A delivery can satisfy several rules; the recorded reason must be the same every time."""

    def test_a_fork_outranks_a_draft(self) -> None:
        # The row answers "did untrusted code reach us", and fork is the only reason with a
        # job state of its own.
        event = delivery(fork=True, draft=True)

        assert skip_reason_for(event, settings()) is SkipReason.FORK

    def test_a_fork_outranks_a_bot(self) -> None:
        event = delivery(fork=True, author=bot())

        assert skip_reason_for(event, settings()) is SkipReason.FORK

    def test_a_draft_outranks_a_bot(self) -> None:
        event = delivery(draft=True, author=bot())

        assert skip_reason_for(event, settings()) is SkipReason.DRAFT

    def test_a_fork_outranks_everything(self) -> None:
        event = delivery(fork=True, draft=True, author=bot())

        assert skip_reason_for(event, settings()) is SkipReason.FORK


class TestSettingsAreHonoured:
    def test_forks_can_be_admitted(self) -> None:
        # Honoured rather than quietly ignored, though it admits code from outside the
        # installing repository.
        event = delivery(fork=True)

        assert skip_reason_for(event, settings(skip_forks=False)) is None

    def test_admitting_forks_does_not_admit_drafts(self) -> None:
        event = delivery(fork=True, draft=True)

        assert skip_reason_for(event, settings(skip_forks=False)) is SkipReason.DRAFT

    def test_drafts_can_be_admitted(self) -> None:
        event = delivery(draft=True)

        assert skip_reason_for(event, settings(skip_drafts=False)) is None

    def test_admitting_drafts_does_not_admit_bots(self) -> None:
        event = delivery(draft=True, author=bot())

        assert skip_reason_for(event, settings(skip_drafts=False)) is SkipReason.BOT_AUTHOR

    def test_admitting_everything_configurable_still_runs_an_ordinary_request(self) -> None:
        event = delivery()

        assert skip_reason_for(event, settings(skip_forks=False, skip_drafts=False)) is None


class TestTheBotAllowlist:
    def test_a_named_bot_runs(self) -> None:
        event = delivery(author=bot("renovate[bot]"))

        config = settings(bot_author_allowlist=("renovate[bot]",))

        assert skip_reason_for(event, config) is None

    @pytest.mark.parametrize(
        "configured",
        ["Renovate[bot]", "RENOVATE[BOT]", "renovate[Bot]"],
    )
    def test_the_allowlist_is_case_insensitive(self, configured: str) -> None:
        # GitHub logins are case-insensitive. A case-sensitive comparison would fail
        # silently and look exactly like a correctly skipped bot.
        event = delivery(author=bot("renovate[bot]"))

        config = settings(bot_author_allowlist=(configured,))

        assert skip_reason_for(event, config) is None

    def test_whitespace_around_an_entry_does_not_hide_it(self) -> None:
        event = delivery(author=bot("renovate[bot]"))

        config = settings(bot_author_allowlist=("  renovate[bot]  ",))

        assert skip_reason_for(event, config) is None

    def test_an_unnamed_bot_is_still_skipped(self) -> None:
        event = delivery(author=bot("dependabot[bot]"))

        config = settings(bot_author_allowlist=("renovate[bot]",))

        assert skip_reason_for(event, config) is SkipReason.BOT_AUTHOR

    def test_a_partial_match_is_not_a_match(self) -> None:
        event = delivery(author=bot("renovate[bot]"))

        config = settings(bot_author_allowlist=("renovate",))

        assert skip_reason_for(event, config) is SkipReason.BOT_AUTHOR

    def test_the_allowlist_does_not_admit_a_fork(self) -> None:
        # Naming a bot as trusted says nothing about where its code came from.
        event = delivery(fork=True, author=bot("renovate[bot]"))

        config = settings(bot_author_allowlist=("renovate[bot]",))

        assert skip_reason_for(event, config) is SkipReason.FORK

    def test_the_allowlist_does_not_admit_a_draft(self) -> None:
        event = delivery(draft=True, author=bot("renovate[bot]"))

        config = settings(bot_author_allowlist=("renovate[bot]",))

        assert skip_reason_for(event, config) is SkipReason.DRAFT

    def test_the_allowlist_changes_nothing_for_a_person(self) -> None:
        event = delivery()

        config = settings(bot_author_allowlist=("dev",))

        assert skip_reason_for(event, config) is None


class TestEveryReasonIsReachable:
    @pytest.mark.parametrize(
        ("reason", "event"),
        [
            (SkipReason.FORK, delivery(fork=True)),
            (SkipReason.DRAFT, delivery(draft=True)),
            (SkipReason.BOT_AUTHOR, delivery(author=bot())),
        ],
        ids=[r.value for r in SkipReason],
    )
    def test_a_delivery_exists_that_produces_it(
        self, reason: SkipReason, event: PullRequestEvent
    ) -> None:
        # A reason the rule can never return would be a dead branch in the schema's check
        # constraint and in every report that reads it.
        assert skip_reason_for(event, settings()) is reason

    def test_the_cases_above_cover_the_whole_enum(self) -> None:
        assert len(SkipReason) == 3
