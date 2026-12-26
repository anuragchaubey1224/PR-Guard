"""Parsing a delivery.

The payload is attacker-shaped: anything may be absent, the wrong type, or crafted. The
cases that matter most are the ones where being wrong is expensive -- a fork read as an
internal branch would run untrusted code, and a repository name read loosely would become
part of a filesystem path during checkout.
"""

from typing import Any

import pytest
from pydantic import ValidationError

from app.api.schemas import PullRequestEvent

pytestmark = pytest.mark.unit

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40


def payload(**overrides: Any) -> dict[str, Any]:
    """A delivery for an internal branch, opened by a human."""
    body: dict[str, Any] = {
        "action": "opened",
        "number": 7,
        "repository": {"id": 42, "full_name": "acme/widgets"},
        "pull_request": {
            "number": 7,
            "draft": False,
            "head": {"sha": HEAD_SHA, "ref": "feature", "repo": {"id": 42}},
            "base": {"sha": BASE_SHA, "ref": "main", "repo": {"id": 42}},
            "user": {"login": "developer", "type": "User"},
        },
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(body.get(key), dict):
            body[key] = {**body[key], **value}
        else:
            body[key] = value
    return body


def pull_request(**overrides: Any) -> dict[str, Any]:
    return payload(pull_request={**payload()["pull_request"], **overrides})


class TestParsing:
    def test_a_delivery_parses_into_the_fields_the_system_uses(self) -> None:
        event = PullRequestEvent.model_validate(payload())

        assert event.action == "opened"
        assert event.repository.full_name == "acme/widgets"
        assert event.pull_request.number == 7
        assert event.pull_request.head.sha == HEAD_SHA
        assert event.pull_request.base.sha == BASE_SHA
        assert event.pull_request.draft is False

    def test_fields_github_adds_later_are_ignored(self) -> None:
        # Rejecting unknown fields would turn a GitHub release into an outage here. This is
        # the opposite of the rule for settings, where an unknown name is a typo.
        body = payload()
        body["some_future_field"] = {"nested": [1, 2, 3]}
        body["pull_request"]["auto_merge"] = None

        assert PullRequestEvent.model_validate(body).action == "opened"

    def test_a_parsed_delivery_cannot_be_edited(self) -> None:
        event = PullRequestEvent.model_validate(payload())

        with pytest.raises(ValidationError):
            event.action = "closed"  # type: ignore[misc]

    def test_draft_defaults_to_false_when_absent(self) -> None:
        body = pull_request()
        del body["pull_request"]["draft"]

        assert PullRequestEvent.model_validate(body).pull_request.draft is False

    def test_head_and_base_at_the_same_commit_are_refused(self) -> None:
        # Nothing to review, and an empty diff range to compute.
        with pytest.raises(ValidationError, match="same commit"):
            PullRequestEvent.model_validate(
                pull_request(head={"sha": HEAD_SHA, "repo": {"id": 42}}, base={"sha": HEAD_SHA})
            )


class TestForkDetection:
    """The expensive thing to get backwards: a fork read as an internal branch."""

    def test_the_same_repository_is_not_a_fork(self) -> None:
        assert PullRequestEvent.model_validate(payload()).is_fork is False

    def test_a_different_repository_is_a_fork(self) -> None:
        event = PullRequestEvent.model_validate(
            pull_request(head={"sha": HEAD_SHA, "repo": {"id": 99}})
        )

        assert event.is_fork is True

    def test_a_missing_head_repository_counts_as_a_fork(self) -> None:
        # GitHub sends this when the source repository has been deleted. The guarantee
        # needed is "this code came from the repository that installed us", and an absent
        # id cannot establish it, so the unverifiable case is refused.
        event = PullRequestEvent.model_validate(pull_request(head={"sha": HEAD_SHA, "repo": None}))

        assert event.is_fork is True

    def test_an_omitted_head_repository_counts_as_a_fork(self) -> None:
        event = PullRequestEvent.model_validate(pull_request(head={"sha": HEAD_SHA}))

        assert event.is_fork is True


class TestAuthor:
    def test_a_bot_is_recognised(self) -> None:
        event = PullRequestEvent.model_validate(
            pull_request(user={"login": "dependabot[bot]", "type": "Bot"})
        )

        assert event.is_bot_author is True
        assert event.author_login == "dependabot[bot]"

    def test_a_person_is_not_a_bot(self) -> None:
        assert PullRequestEvent.model_validate(payload()).is_bot_author is False

    def test_a_deleted_account_leaves_no_author(self) -> None:
        event = PullRequestEvent.model_validate(pull_request(user=None))

        assert event.author_login is None
        assert event.is_bot_author is False

    def test_an_absent_type_is_read_as_a_person(self) -> None:
        # The opposite fail-direction to forks, deliberately. An unverifiable fork may run
        # untrusted code; an unverifiable author type at worst spends a review on a bot,
        # while defaulting the other way would silently ignore real people's pull requests.
        event = PullRequestEvent.model_validate(pull_request(user={"login": "someone"}))

        assert event.is_bot_author is False


class TestShaValidation:
    @pytest.mark.parametrize(
        "sha",
        [
            "A" * 40,
            "a" * 39,
            "a" * 41,
            " " + "a" * 40,
            "a" * 40 + " ",
            "a" * 40 + "\n",
            "\n" + "a" * 40,
            "z" * 40,
            "",
            "a" * 20 + "/" + "a" * 19,
        ],
        ids=[
            "uppercase",
            "too short",
            "too long",
            "leading space",
            "trailing space",
            "trailing newline",
            "leading newline",
            "not hexadecimal",
            "empty",
            "contains a slash",
        ],
    )
    def test_a_malformed_sha_is_refused(self, sha: str) -> None:
        with pytest.raises(ValidationError):
            PullRequestEvent.model_validate(pull_request(head={"sha": sha, "repo": {"id": 42}}))

    def test_a_well_formed_sha_is_accepted(self) -> None:
        sha = "0123456789abcdef0123456789abcdef01234567"

        event = PullRequestEvent.model_validate(pull_request(head={"sha": sha, "repo": {"id": 42}}))

        assert event.pull_request.head.sha == sha


class TestRepositoryName:
    @pytest.mark.parametrize(
        "name",
        ["acme/widgets", "a/b", "acme-corp/my_widget.js", "ACME/Widgets"],
    )
    def test_a_real_repository_name_is_accepted(self, name: str) -> None:
        event = PullRequestEvent.model_validate(payload(repository={"full_name": name}))

        assert event.repository.full_name == name

    @pytest.mark.parametrize(
        "name",
        [
            "../../etc/passwd",
            "acme/../../etc",
            "acme/widgets/extra",
            "widgets",
            "acme/wid gets",
            "acme/widgets\x00",
            "acme/widgets\n",
            "/absolute/path",
            "",
            "a" * 200 + "/" + "b" * 200,
        ],
        ids=[
            "traversal",
            "traversal inside",
            "extra segment",
            "no owner",
            "space",
            "null byte",
            "newline",
            "absolute",
            "empty",
            "too long",
        ],
    )
    def test_anything_that_could_escape_a_path_is_refused(self, name: str) -> None:
        # This value becomes part of a workspace path during checkout.
        with pytest.raises(ValidationError):
            PullRequestEvent.model_validate(payload(repository={"full_name": name}))


class TestAsNewJob:
    def test_every_field_the_job_row_needs_is_mapped(self) -> None:
        event = PullRequestEvent.model_validate(payload())

        job = event.as_new_job(delivery_id="d-123", event="pull_request")

        assert job.delivery_id == "d-123"
        assert job.event == "pull_request"
        assert job.action == "opened"
        assert job.repository_full_name == "acme/widgets"
        assert job.repository_id == 42
        assert job.pr_number == 7
        assert job.head_sha == HEAD_SHA
        assert job.base_sha == BASE_SHA
        assert job.head_repository_id == 42
        assert job.is_fork is False
        assert job.is_draft is False
        assert job.author_login == "developer"

    def test_a_fork_is_recorded_as_one(self) -> None:
        event = PullRequestEvent.model_validate(
            pull_request(head={"sha": HEAD_SHA, "repo": {"id": 99}}, draft=True)
        )

        job = event.as_new_job(delivery_id="d-1", event="pull_request")

        assert job.is_fork is True
        assert job.head_repository_id == 99
        assert job.is_draft is True

    def test_a_missing_head_repository_leaves_no_id(self) -> None:
        event = PullRequestEvent.model_validate(pull_request(head={"sha": HEAD_SHA, "repo": None}))

        job = event.as_new_job(delivery_id="d-1", event="pull_request")

        assert job.head_repository_id is None
        assert job.is_fork is True


class TestRequiredFields:
    @pytest.mark.parametrize(
        "removal",
        ["action", "repository", "pull_request"],
    )
    def test_a_missing_top_level_field_is_refused(self, removal: str) -> None:
        body = payload()
        del body[removal]

        with pytest.raises(ValidationError):
            PullRequestEvent.model_validate(body)

    @pytest.mark.parametrize("removal", ["number", "head", "base"])
    def test_a_missing_pull_request_field_is_refused(self, removal: str) -> None:
        body = payload()
        del body["pull_request"][removal]

        with pytest.raises(ValidationError):
            PullRequestEvent.model_validate(body)

    def test_a_payload_that_is_not_an_object_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            PullRequestEvent.model_validate([1, 2, 3])
