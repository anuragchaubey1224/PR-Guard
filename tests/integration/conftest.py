"""One clean slate per integration run.

Most tests in this tier roll back. A few cannot -- the dispatcher and the worker own their own
transactions, and testing them means committing for real -- and those clean up after
themselves on the way out.

Which works until one of them fails. A test that fails mid-procedure never reaches its
cleanup, so its rows outlive the run, and the *next* run fails somewhere else entirely: in
`test_fixtures.py`, whose whole job is to assert that a test starts with empty tables. That
has now happened twice, and both times the first thirty seconds went on the wrong question.

So the tier truncates once before it starts. Not per test -- that would be slow and would
hide the rollback isolation this suite deliberately checks -- but once, so that a previous
run's wreckage cannot be mistaken for this run's bug.
"""

from collections.abc import AsyncIterator

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

# Every table the application writes, in one statement. `CASCADE` handles the foreign keys
# and `RESTART IDENTITY` the sequences; naming them explicitly rather than reflecting the
# schema means a new table has to be added here deliberately, which is the right amount of
# friction for a statement that deletes everything.
TABLES = (
    "pr_jobs",
    "outbox_events",
    "patch_attempts",
    "sandbox_runs",
    "agent_runs",
    "audit_events",
    "pr_reports",
    "worker_heartbeats",
)


@pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)
async def a_clean_database(engine: AsyncEngine) -> AsyncIterator[None]:
    """Truncate every application table before the tier runs.

    Depends on `engine`, so the schema is at head first: truncating a table that migrations
    have not created yet would fail with a less useful error than the one this prevents.
    """
    async with engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))
    yield
