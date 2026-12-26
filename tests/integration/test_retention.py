"""Retention against a real PostgreSQL.

What needs the server: that the cutoff comparison picks the right rows, that the job sweep
leaves unfinished work alone, and that deleting a job really does take its children with it
through the schema's cascades rather than leaving orphans behind.

These tests commit, because the sweep commits each batch on purpose, so they clean up
instead of relying on a rollback.
"""

import datetime as dt
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest_asyncio
from sqlalchemy import func, insert, select, text

from app.core.enums import AgentRole, JobState, ReportVerdict, SandboxPhase
from app.db.models import AgentRun, AuditEvent, PRJob, PRReport, SandboxRun
from app.db.retention import PurgeCounts, purge_expired
from app.db.session import Database

AUDIT_DAYS = 30
REPORT_DAYS = 180


def days_ago(days: float) -> dt.datetime:
    return dt.datetime.now(dt.UTC) - dt.timedelta(days=days)


@pytest_asyncio.fixture(loop_scope="session")
async def swept(database: Database) -> AsyncIterator[Database]:
    """An empty database before and after, since these tests commit."""
    async with database.transaction() as session:
        await session.execute(text("TRUNCATE pr_jobs CASCADE"))
    yield database
    async with database.transaction() as session:
        await session.execute(text("TRUNCATE pr_jobs CASCADE"))


async def make_job(
    database: Database,
    *,
    age_days: float,
    state: JobState = JobState.SUCCEEDED,
    audit_age_days: float | None = None,
    sandbox_age_days: float | None = None,
) -> UUID:
    """A job of a given age, optionally with an audit row and a sandbox row of their own."""
    job_id = uuid4()
    async with database.transaction() as session:
        await session.execute(
            insert(PRJob).values(
                id=job_id,
                delivery_id=str(uuid4()),
                event="pull_request",
                action="opened",
                repository_full_name="o/r",
                repository_id=1,
                pr_number=1,
                head_sha="a" * 40,
                base_sha="b" * 40,
                is_fork=False,
                is_draft=False,
                state=state,
                patch_attempt_count=0,
                infra_retry_count=0,
                created_at=days_ago(age_days),
            )
        )
        if audit_age_days is not None:
            await session.execute(
                insert(AuditEvent).values(
                    id=uuid4(),
                    job_id=job_id,
                    event_type="accepted",
                    payload={},
                    created_at=days_ago(audit_age_days),
                )
            )
        if sandbox_age_days is not None:
            await session.execute(
                insert(SandboxRun).values(
                    id=uuid4(),
                    job_id=job_id,
                    phase=SandboxPhase.INITIAL_TEST,
                    image="python:3.12-slim",
                    removed=True,
                    timed_out=False,
                    oom_killed=False,
                    created_at=days_ago(sandbox_age_days),
                )
            )
    return job_id


async def count_of(database: Database, model: type) -> int:
    async with database.transaction() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


async def purge(database: Database, *, batch_size: int = 1000) -> PurgeCounts:
    return await purge_expired(
        database,
        audit_retention_days=AUDIT_DAYS,
        report_retention_days=REPORT_DAYS,
        batch_size=batch_size,
    )


class TestAuditRetention:
    async def test_expired_audit_rows_go_and_fresh_ones_stay(self, swept: Database) -> None:
        await make_job(swept, age_days=1, audit_age_days=AUDIT_DAYS + 1)
        await make_job(swept, age_days=1, audit_age_days=AUDIT_DAYS - 1)

        counts = await purge(swept)

        assert counts.audit_events == 1
        assert await count_of(swept, AuditEvent) == 1

    async def test_a_row_exactly_at_the_boundary_stays(self, swept: Database) -> None:
        # The comparison is strictly older-than, so the window is inclusive of its last day.
        await make_job(swept, age_days=1, audit_age_days=AUDIT_DAYS - 0.01)

        await purge(swept)

        assert await count_of(swept, AuditEvent) == 1

    async def test_the_jobs_themselves_are_untouched(self, swept: Database) -> None:
        # Audit retention is shorter than the job's; a recent job keeps its row.
        await make_job(swept, age_days=1, audit_age_days=AUDIT_DAYS + 1)

        await purge(swept)

        assert await count_of(swept, PRJob) == 1


class TestSandboxRetention:
    async def test_sandbox_rows_expire_with_the_audit_window(self, swept: Database) -> None:
        # Not with the job's: these carry container output, which is what fills the disk.
        await make_job(swept, age_days=1, sandbox_age_days=AUDIT_DAYS + 1)
        await make_job(swept, age_days=1, sandbox_age_days=AUDIT_DAYS - 1)

        counts = await purge(swept)

        assert counts.sandbox_runs == 1
        assert await count_of(swept, SandboxRun) == 1


class TestJobRetention:
    async def test_a_finished_job_past_its_window_is_removed(self, swept: Database) -> None:
        await make_job(swept, age_days=REPORT_DAYS + 1, state=JobState.SUCCEEDED)
        await make_job(swept, age_days=REPORT_DAYS - 1, state=JobState.SUCCEEDED)

        counts = await purge(swept)

        assert counts.jobs == 1
        assert await count_of(swept, PRJob) == 1

    async def test_an_unfinished_job_is_never_removed(self, swept: Database) -> None:
        """A job still in flight after 180 days is a bug worth seeing, not evidence to destroy."""
        for state in (JobState.ACCEPTED, JobState.QUEUED, JobState.RUNNING, JobState.PUBLISHING):
            await make_job(swept, age_days=REPORT_DAYS + 10, state=state)

        counts = await purge(swept)

        assert counts.jobs == 0
        assert await count_of(swept, PRJob) == 4

    async def test_every_terminal_state_is_eligible(self, swept: Database) -> None:
        terminal = (
            JobState.SUCCEEDED,
            JobState.FAILED_TESTS,
            JobState.FAILED_UNVERIFIED,
            JobState.FAILED_INFRA,
            JobState.SKIPPED_FORK,
            JobState.SKIPPED_POLICY,
            JobState.SUPERSEDED,
            JobState.DEADLINE_EXCEEDED,
            JobState.DEAD_LETTER,
        )
        for state in terminal:
            await make_job(swept, age_days=REPORT_DAYS + 1, state=state)

        counts = await purge(swept)

        assert counts.jobs == len(terminal)
        assert await count_of(swept, PRJob) == 0

    async def test_children_go_with_the_job(self, swept: Database) -> None:
        job_id = await make_job(
            swept,
            age_days=REPORT_DAYS + 1,
            audit_age_days=1,
            sandbox_age_days=1,
        )
        async with swept.transaction() as session:
            await session.execute(
                insert(PRReport).values(
                    id=uuid4(),
                    job_id=job_id,
                    verdict=ReportVerdict.TESTS_PASSED,
                    body="# PRGuard",
                    patch_verified=False,
                    publication_attempts=1,
                )
            )
            await session.execute(
                insert(AgentRun).values(
                    id=uuid4(),
                    job_id=job_id,
                    role=AgentRole.ANALYZER,
                    provider="anthropic",
                    model="claude-opus-5",
                    prompt_tokens=10,
                    completion_tokens=5,
                    succeeded=True,
                )
            )

        await purge(swept)

        # The audit and sandbox rows were fresh, so only the cascade can have removed them.
        for model in (PRJob, PRReport, AgentRun, AuditEvent, SandboxRun):
            assert await count_of(swept, model) == 0, model.__name__


class TestBatching:
    async def test_a_small_batch_still_clears_the_table(self, swept: Database) -> None:
        for _ in range(5):
            await make_job(swept, age_days=1, audit_age_days=AUDIT_DAYS + 1)

        counts = await purge(swept, batch_size=2)

        assert counts.audit_events == 5
        assert counts.reached_batch_limit is False
        assert await count_of(swept, AuditEvent) == 0

    async def test_an_empty_database_is_a_no_op(self, swept: Database) -> None:
        counts = await purge(swept)

        assert counts.total == 0
        assert counts.reached_batch_limit is False
