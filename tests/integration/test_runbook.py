"""The runbook's SQL, run against the real schema.

A runbook is the thing somebody reads at three in the morning, and a query in it that names a
column which was renamed two releases ago is worse than no runbook: it is a procedure that
appears to be authoritative and then fails, while the person following it wonders what else
they have got wrong.

So every statement in `deploy/RUNBOOK.md` is extracted and executed here. Not checked for
plausibility -- executed, against a database at head, inside a transaction that is rolled
back. A renamed column fails this file.
"""

import re

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import PROJECT_ROOT

pytestmark = pytest.mark.integration

RUNBOOK = PROJECT_ROOT / "deploy" / "RUNBOOK.md"

# A placeholder in the runbook is written `<like this>`, because the reader is meant to
# substitute it. These are the names it uses; each is replaced with the id of a row this test
# creates, so the procedures act on something real rather than merely parsing.
PLACEHOLDER_NAMES = ("<id>", "<the id>", "<event id>")


@pytest.fixture
async def a_job(db_session: AsyncSession) -> tuple[str, str]:
    """One job and its outbox event, so the recovery procedures have a target.

    Executed against real rows rather than against placeholder uuids. An `UPDATE ... WHERE id
    = <nothing>` succeeds and affects nothing, which would let a procedure that names the
    wrong table pass this file.
    """
    from app.db import repositories as repo

    created = await repo.create_job_with_outbox(
        db_session,
        repo.NewJob(
            delivery_id="runbook-check",
            event="pull_request",
            action="opened",
            repository_full_name="acme/widgets",
            repository_id=1,
            pr_number=1,
            head_sha="a" * 40,
            base_sha="b" * 40,
        ),
    )
    await db_session.flush()
    event_id = await db_session.scalar(
        text("SELECT id::text FROM outbox_events WHERE job_id = :job"),
        {"job": str(created.job.id)},
    )
    return str(created.job.id), str(event_id)


def statements() -> list[str]:
    """Every SQL statement in the runbook, one per entry.

    Taken from the `psql` invocations and the heredocs, which is where they all are. A fenced
    `sh` block that happens to contain the word SELECT in prose is not matched, because the
    extraction keys on the command rather than on the keyword.
    """
    text_ = RUNBOOK.read_text()
    found: list[str] = []

    # `psql -c "..."`, possibly wrapped over several lines.
    for match in re.finditer(r'psql -c "(.+?)"', text_, re.DOTALL):
        found.append(match.group(1))

    # `psql <<'SQL' ... SQL`, which is how the multi-statement procedures are written.
    for match in re.finditer(r"psql <<'SQL'\n(.*?)\nSQL", text_, re.DOTALL):
        found.append(match.group(1))

    return found


def _substitute(statement: str, job_id: str, event_id: str) -> str:
    for placeholder in PLACEHOLDER_NAMES:
        replacement = event_id if placeholder == "<event id>" else job_id
        statement = statement.replace(placeholder, replacement)
    # The runbook wraps long statements for the page; PostgreSQL does not mind, but the
    # leading whitespace of a continuation line is noise in a failure message.
    return "\n".join(line.strip() for line in statement.splitlines() if line.strip())


def split(statement: str) -> list[str]:
    """One heredoc can hold several statements, and `BEGIN`/`COMMIT` around them.

    The transaction control is dropped: this test is already inside a transaction that gets
    rolled back, and a nested `COMMIT` would end it.
    """
    pieces: list[str] = []
    current: list[str] = []
    quoted = False
    # Quote-aware, because a statement's own text may contain a semicolon -- the audit row's
    # JSON does. Splitting naively turned that into two broken statements and reported it as
    # a syntax error in the runbook, which was a bug in this helper rather than in the SQL.
    for character in statement:
        if character == "'":
            quoted = not quoted
        if character == ";" and not quoted:
            pieces.append("".join(current))
            current = []
            continue
        current.append(character)
    pieces.append("".join(current))

    cleaned = [piece.strip() for piece in pieces if piece.strip()]
    return [piece for piece in cleaned if piece.upper() not in {"BEGIN", "COMMIT", "ROLLBACK"}]


class TestEveryQueryInTheRunbookStillWorks:
    def test_the_runbook_has_queries_to_check(self) -> None:
        """A guard on the extraction itself.

        If the runbook's formatting changes so that nothing matches, every other test in this
        file passes vacuously -- which is the failure mode that makes this kind of test worth
        less than nothing.
        """
        assert len(statements()) >= 6

    @pytest.mark.parametrize("statement", statements(), ids=lambda s: s.split("\n")[0][:60])
    async def test_it_runs_against_the_real_schema(
        self, db_session: AsyncSession, a_job: tuple[str, str], statement: str
    ) -> None:
        job_id, event_id = a_job
        for piece in split(_substitute(statement, job_id, event_id)):
            await db_session.execute(text(piece))


class TestTheRunbookNamesWhatExists:
    def test_every_setting_it_mentions_is_a_real_one(self) -> None:
        """A runbook that tells somebody to change `PRGUARD_LLM_BUDGET` is a runbook that
        wastes an hour at the worst possible time."""
        from app.core.config import Settings

        known = {f"PRGUARD_{name.upper()}" for name in Settings.model_fields}
        mentioned = set(re.findall(r"\bPRGUARD_[A-Z_]+\b", RUNBOOK.read_text()))

        assert mentioned, "the runbook names no settings at all"
        assert mentioned <= known, f"unknown settings: {sorted(mentioned - known)}"

    def test_every_state_it_mentions_is_a_real_one(self) -> None:
        from app.core.enums import JobState, OutboxState

        # Both machines, because the runbook touches both tables and `state` is the column
        # name in each. A query against `outbox_events` comparing a `JobState` would be a
        # procedure that silently matches nothing.
        known = {state.value for state in JobState} | {state.value for state in OutboxState}
        # Only the ones written as a state, in a table cell or a `state = '...'` comparison.
        mentioned = set(re.findall(r"state = '([a-z_]+)'", RUNBOOK.read_text()))

        assert mentioned, "the runbook compares against no states"
        assert mentioned <= known, f"unknown states: {sorted(mentioned - known)}"

    def test_the_metric_names_it_greps_for_exist(self) -> None:
        """The procedures say `grep llm.budget_exhausted`. If that string stops being emitted,
        the procedure silently finds nothing and reads as "the budget is fine"."""
        from app.core.metrics import Metric

        known = {str(metric) for metric in Metric}
        mentioned = set(re.findall(r"grep (?:-i )?([a-z]+\.[a-z_]+)", RUNBOOK.read_text()))

        assert mentioned, "the runbook greps for no metrics"
        assert mentioned <= known, f"unknown metrics: {sorted(mentioned - known)}"
