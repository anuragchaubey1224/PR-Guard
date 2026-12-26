"""Find-or-create the one PRGuard comment.

Boundary: the only component that writes to GitHub, and the only write the App is permitted
to make. It never commits, pushes, merges or approves; it posts or edits exactly one issue
comment per pull request and records which one.

Finding the existing comment takes two independent signals -- the marker and the author --
because either alone is wrong: a person who quotes the report carries the marker, and the App
may legitimately have other comments on a busy repository.
"""

import logging
from datetime import UTC, datetime
from typing import Any, Final, Protocol

from app.core.enums import PublicationState
from app.core.exceptions import GitHubUnavailableError
from app.services.report_formatter import MARKER

logger = logging.getLogger(__name__)

COMMENTS_PER_PAGE: Final = 100
MAX_COMMENTS_SCANNED: Final = 300
"""How far back to look for our own comment.

Bounded, because the search runs on every publication and a thread with two thousand comments
would otherwise cost twenty round trips before anything is written. Our comment is edited in
place on every run, so on any pull request this agent has reviewed it is recent by definition;
past this many comments, posting a second one is the better failure.
"""

BOT_ACCOUNT_TYPES: Final = frozenset({"Bot"})


class CommentGateway(Protocol):
    """The three calls publication needs, and no others.

    Narrowed to this rather than handed the whole client: the point of a component that
    publishes is that publishing is all it can do.
    """

    async def list_issue_comments(
        self, repository: str, number: int
    ) -> tuple[dict[str, Any], ...]: ...

    async def create_issue_comment(self, repository: str, number: int, body: str) -> int: ...

    async def update_issue_comment(self, repository: str, comment_id: int, body: str) -> int: ...


def _is_ours(comment: dict[str, Any], app_login: str) -> bool:
    """Whether this comment is the one we wrote.

    Two signals, both required. The marker alone is not enough -- a person quoting the report
    in a reply carries it verbatim, and editing their comment would be this agent rewriting
    somebody else's words. The author alone is not enough either, since the App may have other
    comments.
    """
    body = comment.get("body")
    if not isinstance(body, str) or MARKER not in body:
        return False

    user = comment.get("user")
    if not isinstance(user, dict):
        return False

    login = str(user.get("login", ""))
    account_type = str(user.get("type", ""))

    # A GitHub App's comments are authored by `<slug>[bot]`, so the login is compared with the
    # suffix stripped rather than matched exactly: configuration holds the slug, and requiring
    # the decorated form would mean every deployment had to know GitHub's spelling of it.
    expected = app_login.removesuffix("[bot]").lower()
    return login.removesuffix("[bot]").lower() == expected and account_type in BOT_ACCOUNT_TYPES


async def find_our_comment(
    gateway: CommentGateway, repository: str, number: int, app_login: str
) -> int | None:
    """The id of our comment on this pull request, if there is one.

    The last match wins. If a bug ever posted two, editing the newest is what a reader sees
    at the bottom of the thread, and the older one at least stays truthful about the commit it
    described.
    """
    comments = await gateway.list_issue_comments(repository, number)
    ours = [c for c in comments if _is_ours(c, app_login)]
    if not ours:
        return None
    identifier = ours[-1].get("id")
    return int(identifier) if isinstance(identifier, int) else None


async def publish(
    gateway: CommentGateway,
    *,
    repository: str,
    number: int,
    body: str,
    app_login: str,
    known_comment_id: int | None = None,
) -> tuple[int, PublicationState]:
    """Post or edit the one comment. Returns its id and the resulting state.

    A known id is tried first and the search is the fallback, not the other way round: the id
    was recorded by a previous run of this same job, and trusting it saves a listing call on
    the common path -- a retry after a network failure, where nothing about the thread has
    changed.

    A known id that GitHub no longer recognises falls through to the search rather than
    failing, because somebody deleting the comment is an ordinary thing for them to do.
    """
    if known_comment_id is not None:
        try:
            updated = await gateway.update_issue_comment(repository, known_comment_id, body)
        except GitHubUnavailableError:
            raise
        except LookupError:
            logger.info(
                "the recorded comment is gone; looking for another",
                extra={"comment_id": known_comment_id},
            )
        else:
            return updated, PublicationState.PUBLISHED

    existing = await find_our_comment(gateway, repository, number, app_login)
    if existing is not None:
        updated = await gateway.update_issue_comment(repository, existing, body)
        logger.info("edited the existing report", extra={"comment_id": updated})
        return updated, PublicationState.PUBLISHED

    created = await gateway.create_issue_comment(repository, number, body)
    logger.info("posted a new report", extra={"comment_id": created})
    return created, PublicationState.PUBLISHED


def published_now() -> datetime:
    return datetime.now(UTC)
