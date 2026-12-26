"""Scheduled removal of data past its retention window.

Boundary: the sweep loop and one transaction per batch. No SQL lives here; the statements
belong to `app.db.repositories`, which owns all of it.

This is the one module that commits on its own behalf, and deliberately so. A janitor that
deleted months of rows inside a single transaction would hold its locks, and its dead tuples,
for the whole sweep -- which on a 1 GB host is how the disk fills while the job that is meant
to free it is still running. Committing each batch also means an interrupted sweep keeps the
work it already did, and the next run continues from there rather than starting over.

The policy itself is the capacity plan's: audit and sandbox output rows live 30 days, a
finished job and everything under it lives 180 days.
"""

import dataclasses
from typing import Final, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repositories
from app.db.session import Database

BATCH_SIZE: Final = 1000
"""Rows per transaction. Small enough that a sweep never becomes the slowest query."""

MAX_BATCHES_PER_TABLE: Final = 1_000
"""A stop, so a sweep cannot run unbounded if rows arrive as fast as they are removed."""


class _BatchDeleter(Protocol):
    """One bounded delete, as `repositories` exposes it."""

    async def __call__(self, session: AsyncSession, *, older_than_days: int, limit: int) -> int: ...


@dataclasses.dataclass(frozen=True, slots=True)
class PurgeCounts:
    """What a sweep removed, for the log line that records it."""

    audit_events: int
    sandbox_runs: int
    jobs: int
    reached_batch_limit: bool
    """True if a table stopped at `MAX_BATCHES_PER_TABLE` with rows still expired.

    Not an error: the next scheduled sweep continues. It is worth a warning, because a sweep
    that never finishes means the retention window is not actually being honoured.
    """

    @property
    def total(self) -> int:
        return self.audit_events + self.sandbox_runs + self.jobs


async def _sweep(
    database: Database,
    deleter: _BatchDeleter,
    *,
    older_than_days: int,
    batch_size: int,
) -> tuple[int, bool]:
    """Delete in committed batches until a batch comes back short."""
    removed = 0
    for _ in range(MAX_BATCHES_PER_TABLE):
        async with database.transaction() as session:
            deleted = await deleter(session, older_than_days=older_than_days, limit=batch_size)
        removed += deleted
        # A short batch means the table ran out of expired rows, which is the only way to
        # know without a second counting query.
        if deleted < batch_size:
            return removed, False
    return removed, True


async def purge_expired(
    database: Database,
    *,
    audit_retention_days: int,
    report_retention_days: int,
    batch_size: int = BATCH_SIZE,
) -> PurgeCounts:
    """Apply the retention policy once.

    Audit and sandbox rows are swept before jobs: they are the numerous ones, they expire
    first, and removing them up front leaves less for the job cascade to carry.
    """
    audit_events, audit_capped = await _sweep(
        database,
        repositories.delete_expired_audit_events,
        older_than_days=audit_retention_days,
        batch_size=batch_size,
    )
    sandbox_runs, sandbox_capped = await _sweep(
        database,
        repositories.delete_expired_sandbox_runs,
        older_than_days=audit_retention_days,
        batch_size=batch_size,
    )
    jobs, jobs_capped = await _sweep(
        database,
        repositories.delete_expired_jobs,
        older_than_days=report_retention_days,
        batch_size=batch_size,
    )
    return PurgeCounts(
        audit_events=audit_events,
        sandbox_runs=sandbox_runs,
        jobs=jobs,
        reached_batch_limit=audit_capped or sandbox_capped or jobs_capped,
    )
