"""Which deliveries are acknowledged but never executed.

Boundary: one pure decision, taken once at ingestion. A skipped delivery still gets a job
row -- "we saw this and chose to spend nothing on it" is the answer to a later question --
but no outbox event, which is what makes the skip free.

Nothing here logs or writes. The caller records the outcome, so the rule itself can be read
and tested as the single expression it is.

The decision is never revisited. A pull request opened as a draft is skipped, and when it is
marked ready GitHub sends a fresh delivery that this same rule then admits.
"""

from app.api.schemas import PullRequestEvent
from app.core.config import Settings
from app.core.enums import SkipReason


def _is_allowlisted(login: str | None, allowlist: tuple[str, ...]) -> bool:
    """Whether a bot has been named as permitted.

    Compared case-insensitively. GitHub logins are case-insensitive, so an allowlist typed as
    `Dependabot[bot]` has to match a delivery that says `dependabot[bot]`; a case-sensitive
    comparison would fail silently and look exactly like a correctly skipped bot.
    """
    if login is None:
        return False
    normalised = login.casefold()
    return any(entry.strip().casefold() == normalised for entry in allowlist)


def skip_reason_for(event: PullRequestEvent, settings: Settings) -> SkipReason | None:
    """Why this delivery should not be executed, or `None` to run it.

    The order is deliberate, because a delivery can satisfy more than one rule and the
    recorded reason has to be the same every time.

    A fork is checked first. It is the trust boundary, not a preference: the question the
    row answers later is whether untrusted code ever reached the system, and a fork opened
    as a draft must still record `fork`. It is also the only reason that maps to its own
    job state.

    Turning `skip_forks` off is honoured, since a setting that quietly did nothing would be
    worse, but it admits code from outside the installing repository into the sandbox. D5
    keeps it on for v1.
    """
    if settings.skip_forks and event.is_fork:
        return SkipReason.FORK
    if settings.skip_drafts and event.pull_request.draft:
        return SkipReason.DRAFT
    if event.is_bot_author and not _is_allowlisted(
        event.author_login, settings.bot_author_allowlist
    ):
        return SkipReason.BOT_AUTHOR
    return None
