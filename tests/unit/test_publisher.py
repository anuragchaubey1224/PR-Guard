"""Finding the one comment again, and never editing somebody else's.

The case that matters is the second: a person who quotes the report in a reply carries the
marker verbatim, and a publisher that matched on the marker alone would rewrite their words.
"""

from typing import Any

import pytest

from app.core.enums import PublicationState
from app.core.exceptions import GitHubUnavailableError
from app.services.publisher import find_our_comment, publish
from app.services.report_formatter import MARKER

pytestmark = pytest.mark.unit

APP = "prguard"


def comment(
    identifier: int,
    *,
    body: str = f"{MARKER}\n## PRGuard",
    login: str = "prguard[bot]",
    account_type: str = "Bot",
) -> dict[str, Any]:
    return {"id": identifier, "body": body, "user": {"login": login, "type": account_type}}


class FakeGateway:
    def __init__(self, comments: list[dict[str, Any]] | None = None) -> None:
        self.comments = comments or []
        self.created: list[tuple[str, int, str]] = []
        self.updated: list[tuple[str, int, str]] = []
        self.listed = 0
        self.missing: set[int] = set()
        self.next_id = 900

    async def list_issue_comments(self, repository: str, number: int) -> tuple[dict[str, Any], ...]:
        self.listed += 1
        return tuple(self.comments)

    async def create_issue_comment(self, repository: str, number: int, body: str) -> int:
        self.created.append((repository, number, body))
        self.next_id += 1
        return self.next_id

    async def update_issue_comment(self, repository: str, comment_id: int, body: str) -> int:
        if comment_id in self.missing:
            raise LookupError(f"comment {comment_id} is gone")
        self.updated.append((repository, comment_id, body))
        return comment_id


class TestFindingOurComment:
    async def test_nothing_on_a_fresh_pull_request(self) -> None:
        assert await find_our_comment(FakeGateway(), "o/r", 1, APP) is None

    async def test_our_own_comment_is_found(self) -> None:
        gateway = FakeGateway([comment(11)])

        assert await find_our_comment(gateway, "o/r", 1, APP) == 11

    async def test_a_person_quoting_the_report_is_not_ours(self) -> None:
        """The case the author filter exists for.

        A reply that quotes the comment carries the marker verbatim, and editing it would be
        this agent rewriting somebody else's words in their own thread.
        """
        quoted = comment(
            12,
            body=f"I ran this locally:\n\n> {MARKER}\n> ## PRGuard: Tests passed",
            login="alice",
            account_type="User",
        )
        gateway = FakeGateway([quoted])

        assert await find_our_comment(gateway, "o/r", 1, APP) is None

    async def test_another_bots_comment_is_not_ours(self) -> None:
        other = comment(13, login="dependabot[bot]")
        gateway = FakeGateway([other])

        assert await find_our_comment(gateway, "o/r", 1, APP) is None

    async def test_our_own_comment_without_the_marker_is_not_ours(self) -> None:
        """The marker is required as well as the author.

        A deployment may post other things one day, and an agent that edited any of its own
        comments would eventually overwrite one of them with a review.
        """
        unmarked = comment(14, body="just a note from the app")
        gateway = FakeGateway([unmarked])

        assert await find_our_comment(gateway, "o/r", 1, APP) is None

    @pytest.mark.parametrize("login", ["prguard", "prguard[bot]", "PRGuard[bot]", "PRGUARD"])
    async def test_the_login_is_matched_whatever_the_decoration(self, login: str) -> None:
        # Configuration holds the App's slug; requiring the `[bot]` form would mean every
        # deployment had to know GitHub's spelling of it.
        gateway = FakeGateway([comment(15, login=login)])

        assert await find_our_comment(gateway, "o/r", 1, APP) == 15

    async def test_a_user_account_with_our_name_is_not_ours(self) -> None:
        # A real person could register the name. The account type is what separates them.
        impostor = comment(16, login="prguard", account_type="User")
        gateway = FakeGateway([impostor])

        assert await find_our_comment(gateway, "o/r", 1, APP) is None

    async def test_the_newest_of_several_wins(self) -> None:
        # If a bug ever posted two, editing the newest is what a reader sees at the bottom of
        # the thread, and the older one stays truthful about the commit it described.
        gateway = FakeGateway([comment(20), comment(21), comment(22)])

        assert await find_our_comment(gateway, "o/r", 1, APP) == 22

    @pytest.mark.parametrize(
        "malformed",
        [
            {"id": 1},
            {"id": 2, "body": None, "user": {"login": "prguard", "type": "Bot"}},
            {"id": 3, "body": MARKER, "user": None},
            {"id": 4, "body": MARKER},
            {"body": MARKER, "user": {"login": "prguard", "type": "Bot"}},
        ],
    )
    async def test_a_malformed_comment_is_skipped_not_crashed_on(
        self, malformed: dict[str, Any]
    ) -> None:
        # Read field by field: GitHub adds fields, and a comment shaped unexpectedly is not a
        # reason to fail a job that has already done all its work.
        gateway = FakeGateway([malformed])

        assert await find_our_comment(gateway, "o/r", 1, APP) is None


class TestPublishing:
    async def test_a_first_report_is_posted(self) -> None:
        gateway = FakeGateway()

        comment_id, state = await publish(
            gateway, repository="o/r", number=7, body="hello", app_login=APP
        )

        assert state is PublicationState.PUBLISHED
        assert gateway.created == [("o/r", 7, "hello")]
        assert comment_id == 901

    async def test_a_second_run_edits_rather_than_posting_again(self) -> None:
        """One comment per pull request, however many times the job runs.

        A synchronize event on a busy branch fires on every push; posting each time would turn
        the conversation into the agent talking to itself.
        """
        gateway = FakeGateway([comment(30)])

        comment_id, _ = await publish(
            gateway, repository="o/r", number=7, body="updated", app_login=APP
        )

        assert gateway.created == []
        assert gateway.updated == [("o/r", 30, "updated")]
        assert comment_id == 30

    async def test_a_recorded_id_skips_the_search(self) -> None:
        """The id was recorded by a previous run of this same job.

        Trusting it saves a listing call on the common path: a retry after a network failure,
        where nothing about the thread has changed.
        """
        gateway = FakeGateway([comment(40)])

        comment_id, _ = await publish(
            gateway,
            repository="o/r",
            number=7,
            body="retry",
            app_login=APP,
            known_comment_id=40,
        )

        assert gateway.listed == 0
        assert comment_id == 40

    async def test_a_deleted_comment_falls_through_to_the_search(self) -> None:
        # Somebody deleting the comment is an ordinary thing for them to do.
        gateway = FakeGateway([comment(50)])
        gateway.missing = {41}

        comment_id, state = await publish(
            gateway,
            repository="o/r",
            number=7,
            body="again",
            app_login=APP,
            known_comment_id=41,
        )

        assert gateway.listed == 1
        assert comment_id == 50
        assert state is PublicationState.PUBLISHED

    async def test_a_deleted_comment_with_nothing_else_posts_a_new_one(self) -> None:
        gateway = FakeGateway()
        gateway.missing = {42}

        comment_id, _ = await publish(
            gateway,
            repository="o/r",
            number=7,
            body="fresh",
            app_login=APP,
            known_comment_id=42,
        )

        assert len(gateway.created) == 1
        assert comment_id == 901

    async def test_an_outage_on_the_recorded_id_is_not_mistaken_for_deletion(self) -> None:
        """A 5xx is not a 404.

        Falling through to the search on an outage would post a second comment every time
        GitHub had a bad minute.
        """

        class Failing(FakeGateway):
            async def update_issue_comment(
                self, repository: str, comment_id: int, body: str
            ) -> int:
                raise GitHubUnavailableError("502", context={})

        gateway = Failing([comment(60)])

        with pytest.raises(GitHubUnavailableError):
            await publish(
                gateway,
                repository="o/r",
                number=7,
                body="x",
                app_login=APP,
                known_comment_id=60,
            )

        assert gateway.created == []
