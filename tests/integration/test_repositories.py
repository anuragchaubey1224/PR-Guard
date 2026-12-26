"""Persistence behaviour against a real PostgreSQL.

The unit tier covers what is decided before any SQL runs. Everything here needs the server:
`ON CONFLICT` under a genuine unique constraint, a transaction that actually rolls back, a
conditional UPDATE that matches no row, and `FOR UPDATE SKIP LOCKED` under real concurrency.

Most tests take `db_session`, whose transaction is discarded afterwards. The concurrency
test cannot: two dispatchers competing for rows need two connections and committed data, so
it cleans up after itself.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.enums import AgentRole, JobState, OutboxState, SkipReason
from app.core.exceptions import (
    BudgetExhaustedError,
    FailureClass,
    IllegalStateTransitionError,
    PolicyRejectionError,
)
from app.core.redaction import Redactor
from app.db import repositories as repo
from app.db.models import AgentRun, AuditEvent, OutboxEvent, PRJob
from tests.conftest import PROJECT_ROOT

SHA = "a" * 40
BASE_SHA = "b" * 40


def a_job(delivery_id: str, *, pr_number: int = 7, repository: str = "o/r") -> repo.NewJob:
    return repo.NewJob(
        delivery_id=delivery_id,
        event="pull_request",
        action="opened",
        repository_full_name=repository,
        repository_id=1,
        pr_number=pr_number,
        head_sha=SHA,
        base_sha=BASE_SHA,
    )


class TestJobCreation:
    async def test_a_delivery_becomes_a_job_and_an_event(self, db_session: AsyncSession) -> None:
        created = await repo.create_job_with_outbox(db_session, a_job("d1"))

        assert created.created is True
        assert created.job.state is JobState.ACCEPTED
        assert created.job.patch_attempt_count == 0
        assert await db_session.scalar(select(func.count()).select_from(OutboxEvent)) == 1

    async def test_a_redelivery_returns_the_same_job(self, db_session: AsyncSession) -> None:
        first = await repo.create_job_with_outbox(db_session, a_job("d1"))
        # GitHub redelivers with the same delivery id but the payload may differ.
        second = await repo.create_job_with_outbox(db_session, a_job("d1", pr_number=99))

        assert second.created is False
        assert second.job.id == first.job.id
        assert second.job.pr_number == 7, "a redelivery must not overwrite the original"

    async def test_a_redelivery_queues_no_second_event(self, db_session: AsyncSession) -> None:
        # Two events for one job would mean the same work enqueued twice.
        await repo.create_job_with_outbox(db_session, a_job("d1"))
        await repo.create_job_with_outbox(db_session, a_job("d1"))

        assert await db_session.scalar(select(func.count()).select_from(OutboxEvent)) == 1

    async def test_an_unknown_delivery_is_not_found(self, db_session: AsyncSession) -> None:
        assert await repo.get_job_by_delivery_id(db_session, "never-seen") is None

    async def test_a_skipped_job_is_recorded_but_not_queued(self, db_session: AsyncSession) -> None:
        skipped = await repo.create_skipped_job(db_session, a_job("d-fork"), reason=SkipReason.FORK)

        assert skipped.job.state is JobState.SKIPPED_FORK
        assert skipped.job.skip_reason is SkipReason.FORK
        assert skipped.job.finished_at is not None
        # Writing no event is what makes a skip cost nothing.
        assert await db_session.scalar(select(func.count()).select_from(OutboxEvent)) == 0

    async def test_a_policy_skip_uses_the_policy_state(self, db_session: AsyncSession) -> None:
        skipped = await repo.create_skipped_job(
            db_session, a_job("d-draft"), reason=SkipReason.DRAFT
        )
        assert skipped.job.state is JobState.SKIPPED_POLICY


async def _write_a_job_whose_event_the_database_rejects(
    session: AsyncSession, new_job: repo.NewJob
) -> None:
    """One unit of work: a job row, then an outbox row PostgreSQL will not accept.

    Reaches past the public function on purpose. Reproducing a genuine failure of the second
    write means issuing the two writes separately, and `attempts = -1` violates the outbox
    check constraint -- so this is the server rejecting it rather than a simulation.
    """
    async with session.begin_nested():
        job_id = await repo._insert_job(session, new_job, state=JobState.ACCEPTED)
        await session.execute(
            insert(OutboxEvent).values(job_id=job_id, state=OutboxState.PENDING, attempts=-1)
        )


async def _create_job_with_outbox_in_one_unit(session: AsyncSession, new_job: repo.NewJob) -> None:
    async with session.begin_nested():
        await repo.create_job_with_outbox(session, new_job)


class TestAtomicity:
    """The project's gate: no job row survives a failed outbox insert."""

    async def test_a_rejected_outbox_insert_takes_the_job_with_it(
        self, db_session: AsyncSession
    ) -> None:
        with pytest.raises(IntegrityError):
            await _write_a_job_whose_event_the_database_rejects(db_session, a_job("d-atomic"))

        assert await repo.get_job_by_delivery_id(db_session, "d-atomic") is None

    async def test_the_public_path_leaves_nothing_when_the_event_fails(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The same guarantee through `create_job_with_outbox` itself."""
        calls = {"count": 0}

        def failing_insert(entity: object) -> object:
            calls["count"] += 1
            if calls["count"] == 2:  # the outbox insert
                raise RuntimeError("the queue table is unavailable")
            return insert(entity)  # type: ignore[arg-type]

        monkeypatch.setattr(repo, "insert", failing_insert)

        with pytest.raises(RuntimeError):
            await _create_job_with_outbox_in_one_unit(db_session, a_job("d-public-atomic"))

        monkeypatch.undo()
        assert await repo.get_job_by_delivery_id(db_session, "d-public-atomic") is None


class TestTransitions:
    async def test_a_legal_move_is_applied(self, db_session: AsyncSession) -> None:
        job = (await repo.create_job_with_outbox(db_session, a_job("d1"))).job

        moved = await repo.transition_job_state(
            db_session, job.id, expected=JobState.ACCEPTED, target=JobState.QUEUED
        )
        assert moved.state is JobState.QUEUED

    async def test_entering_running_stamps_a_start_time(self, db_session: AsyncSession) -> None:
        job = (await repo.create_job_with_outbox(db_session, a_job("d1"))).job
        await repo.transition_job_state(
            db_session, job.id, expected=JobState.ACCEPTED, target=JobState.QUEUED
        )

        running = await repo.transition_job_state(
            db_session, job.id, expected=JobState.QUEUED, target=JobState.RUNNING
        )
        assert running.started_at is not None
        assert running.finished_at is None

    async def test_a_terminal_move_stamps_a_finish_time_and_the_failure(
        self, db_session: AsyncSession
    ) -> None:
        job = (await repo.create_job_with_outbox(db_session, a_job("d1"))).job

        failed = await repo.transition_job_state(
            db_session,
            job.id,
            expected=JobState.ACCEPTED,
            target=JobState.FAILED_INFRA,
            failure_class=FailureClass.INFRA_FAILURE,
            error_message="docker unavailable",
        )
        assert failed.finished_at is not None
        assert failed.failure_class is FailureClass.INFRA_FAILURE
        assert failed.error_message == "docker unavailable"

    async def test_any_of_several_expected_states_is_accepted(
        self, db_session: AsyncSession
    ) -> None:
        # Every expected state must permit the target, so a caller can name the states a
        # run may legitimately be in -- here, the graph finishing either with or without a
        # repair attempt -- without knowing which one it reached.
        job = (await repo.create_job_with_outbox(db_session, a_job("d1"))).job
        for expected, target in (
            (JobState.ACCEPTED, JobState.QUEUED),
            (JobState.QUEUED, JobState.RUNNING),
            (JobState.RUNNING, JobState.REVIEWING),
        ):
            await repo.transition_job_state(db_session, job.id, expected=expected, target=target)

        moved = await repo.transition_job_state(
            db_session,
            job.id,
            expected=[JobState.REVIEWING, JobState.REPAIRING],
            target=JobState.PUBLISHING,
        )
        assert moved.state is JobState.PUBLISHING

    async def test_a_job_moved_by_someone_else_raises(self, db_session: AsyncSession) -> None:
        """Only the UPDATE's own predicate can catch this, which is the point of having it."""
        job = (await repo.create_job_with_outbox(db_session, a_job("d1"))).job
        await repo.transition_job_state(
            db_session, job.id, expected=JobState.ACCEPTED, target=JobState.QUEUED
        )
        await repo.transition_job_state(
            db_session, job.id, expected=JobState.QUEUED, target=JobState.RUNNING
        )

        # PUBLISHING is legal from REVIEWING, so the state machine permits the move; the job
        # simply is not in that state.
        with pytest.raises(IllegalStateTransitionError) as caught:
            await repo.transition_job_state(
                db_session, job.id, expected=JobState.REVIEWING, target=JobState.PUBLISHING
            )

        assert caught.value.context["actual"] == JobState.RUNNING.value
        assert caught.value.context["expected"] == [JobState.REVIEWING.value]

    async def test_a_missing_job_raises(self, db_session: AsyncSession) -> None:
        with pytest.raises(IllegalStateTransitionError) as caught:
            await repo.transition_job_state(
                db_session, uuid.uuid4(), expected=JobState.ACCEPTED, target=JobState.QUEUED
            )
        assert caught.value.message == "no such job"

    async def test_a_finished_job_cannot_be_restarted(self, db_session: AsyncSession) -> None:
        # A redelivered webhook must never revive a completed job.
        job = (await repo.create_job_with_outbox(db_session, a_job("d1"))).job
        await repo.transition_job_state(
            db_session, job.id, expected=JobState.ACCEPTED, target=JobState.SKIPPED_POLICY
        )

        with pytest.raises(IllegalStateTransitionError):
            await repo.transition_job_state(
                db_session, job.id, expected=JobState.SKIPPED_POLICY, target=JobState.QUEUED
            )


class TestSupersede:
    async def test_only_unfinished_siblings_are_retired(self, db_session: AsyncSession) -> None:
        unfinished = (await repo.create_job_with_outbox(db_session, a_job("s1", pr_number=42))).job
        finished = (await repo.create_job_with_outbox(db_session, a_job("s2", pr_number=42))).job
        newest = (await repo.create_job_with_outbox(db_session, a_job("s3", pr_number=42))).job
        other_pr = (await repo.create_job_with_outbox(db_session, a_job("s4", pr_number=43))).job
        other_repo = (
            await repo.create_job_with_outbox(
                db_session, a_job("s5", pr_number=42, repository="o/other")
            )
        ).job
        # Terminal, and reachable from ACCEPTED without a run: a skip is the cheapest way
        # to put a sibling into a finished state.
        await repo.transition_job_state(
            db_session, finished.id, expected=JobState.ACCEPTED, target=JobState.SKIPPED_POLICY
        )

        retired = await repo.supersede_open_jobs(
            db_session, repository_full_name="o/r", pr_number=42, keep_job_id=newest.id
        )

        assert retired == [unfinished.id]
        for untouched in (newest, other_pr, other_repo):
            refreshed = await db_session.get(PRJob, untouched.id, populate_existing=True)
            assert refreshed is not None
            assert refreshed.state is JobState.ACCEPTED
        still_finished = await db_session.get(PRJob, finished.id, populate_existing=True)
        assert still_finished is not None
        assert still_finished.state is JobState.SKIPPED_POLICY

    async def test_a_retired_job_is_stamped(self, db_session: AsyncSession) -> None:
        old = (await repo.create_job_with_outbox(db_session, a_job("s1", pr_number=42))).job
        new = (await repo.create_job_with_outbox(db_session, a_job("s2", pr_number=42))).job

        await repo.supersede_open_jobs(
            db_session, repository_full_name="o/r", pr_number=42, keep_job_id=new.id
        )

        # Write-through: the entity held from before the statement is stale by contract.
        refreshed = await db_session.get(PRJob, old.id, populate_existing=True)
        assert refreshed is not None
        assert refreshed.state is JobState.SUPERSEDED
        assert refreshed.superseded_at is not None
        assert refreshed.finished_at is not None

    async def test_nothing_to_retire_is_not_an_error(self, db_session: AsyncSession) -> None:
        only = (await repo.create_job_with_outbox(db_session, a_job("s1", pr_number=42))).job

        assert (
            await repo.supersede_open_jobs(
                db_session, repository_full_name="o/r", pr_number=42, keep_job_id=only.id
            )
            == []
        )


class TestAudit:
    async def test_a_payload_is_redacted_on_the_way_in(self, db_session: AsyncSession) -> None:
        job = (await repo.create_job_with_outbox(db_session, a_job("d1"))).job
        redactor = Redactor(secrets=["supersecretvalue"])

        await repo.append_audit_event(
            db_session,
            job_id=job.id,
            event_type="accepted",
            payload={
                "github_token": "ghp_realtoken123",
                "note": "contains supersecretvalue here",
                "prompt_tokens": 1234,
            },
            redactor=redactor,
        )

        stored = await db_session.scalar(
            select(AuditEvent.payload).where(AuditEvent.job_id == job.id)
        )
        assert stored is not None
        assert stored["github_token"] == "***redacted***"
        note = stored["note"]
        assert isinstance(note, str)
        assert "supersecretvalue" not in note
        # A metric that merely ends in "tokens" is not a credential and must survive.
        assert stored["prompt_tokens"] == 1234


class TestOutboxDispatch:
    async def test_claiming_leases_the_due_events(self, db_session: AsyncSession) -> None:
        for n in range(3):
            await repo.create_job_with_outbox(db_session, a_job(f"c{n}", pr_number=n))

        claimed = await repo.claim_outbox_events(db_session, limit=10, lease_seconds=30)

        assert len(claimed) == 3
        assert {event.attempts for event in claimed} == {1}

    async def test_a_leased_event_is_not_claimed_again(self, db_session: AsyncSession) -> None:
        await repo.create_job_with_outbox(db_session, a_job("c1"))
        await repo.claim_outbox_events(db_session, limit=10, lease_seconds=30)

        # The lease is the dispatcher's window to enqueue without holding a row lock.
        assert await repo.claim_outbox_events(db_session, limit=10, lease_seconds=30) == []

    async def test_the_claim_limit_is_respected(self, db_session: AsyncSession) -> None:
        for n in range(5):
            await repo.create_job_with_outbox(db_session, a_job(f"c{n}", pr_number=n))

        assert len(await repo.claim_outbox_events(db_session, limit=2, lease_seconds=30)) == 2

    async def test_a_dispatched_event_is_finished_with(self, db_session: AsyncSession) -> None:
        await repo.create_job_with_outbox(db_session, a_job("c1"))
        [claimed] = await repo.claim_outbox_events(db_session, limit=1, lease_seconds=30)

        await repo.mark_outbox_dispatched(db_session, claimed.event_id)

        event = await db_session.get(OutboxEvent, claimed.event_id, populate_existing=True)
        assert event is not None
        assert event.state is OutboxState.DISPATCHED
        assert event.dispatched_at is not None
        assert event.last_error is None

    async def test_a_failure_schedules_a_later_retry(self, db_session: AsyncSession) -> None:
        await repo.create_job_with_outbox(db_session, a_job("c1"))
        [claimed] = await repo.claim_outbox_events(db_session, limit=1, lease_seconds=1)

        settled = await repo.mark_outbox_failed(
            db_session,
            claimed.event_id,
            attempts=claimed.attempts,
            error="redis refused the connection",
            max_attempts=10,
            backoff_cap_seconds=60.0,
        )

        assert settled is OutboxState.PENDING
        event = await db_session.get(OutboxEvent, claimed.event_id, populate_existing=True)
        assert event is not None
        assert event.state is OutboxState.PENDING
        assert event.last_error == "redis refused the connection"
        # The backoff must be in the future, or the dispatcher would spin on it.
        assert await db_session.scalar(
            select(OutboxEvent.next_attempt_at > func.now()).where(
                OutboxEvent.id == claimed.event_id
            )
        )

    async def test_spent_attempts_become_a_dead_letter(self, db_session: AsyncSession) -> None:
        # An accepted job that never reached the queue needs a human, not another retry.
        await repo.create_job_with_outbox(db_session, a_job("c1"))
        [claimed] = await repo.claim_outbox_events(db_session, limit=1, lease_seconds=30)

        settled = await repo.mark_outbox_failed(
            db_session,
            claimed.event_id,
            attempts=10,
            error="gave up",
            max_attempts=10,
            backoff_cap_seconds=60.0,
        )

        assert settled is OutboxState.DEAD_LETTER
        event = await db_session.get(OutboxEvent, claimed.event_id, populate_existing=True)
        assert event is not None
        assert event.state is OutboxState.DEAD_LETTER

    async def test_a_dead_lettered_event_is_never_claimed(self, db_session: AsyncSession) -> None:
        await repo.create_job_with_outbox(db_session, a_job("c1"))
        [claimed] = await repo.claim_outbox_events(db_session, limit=1, lease_seconds=0)
        await repo.mark_outbox_failed(
            db_session,
            claimed.event_id,
            attempts=10,
            error="gave up",
            max_attempts=10,
            backoff_cap_seconds=60.0,
        )

        assert await repo.claim_outbox_events(db_session, limit=10, lease_seconds=30) == []


class TestOutboxConcurrency:
    """`FOR UPDATE SKIP LOCKED` under two dispatchers, which needs two real connections."""

    async def test_two_dispatchers_never_claim_the_same_event(self, engine: AsyncEngine) -> None:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        ready = asyncio.Event()

        async def dispatcher() -> list[uuid.UUID]:
            async with factory() as session, session.begin():
                await ready.wait()
                claimed = await repo.claim_outbox_events(session, limit=5, lease_seconds=30)
                return [event.event_id for event in claimed]

        try:
            async with factory() as session, session.begin():
                for n in range(10):
                    await repo.create_job_with_outbox(
                        session, a_job(f"concurrent-{n}", pr_number=n)
                    )

            first = asyncio.create_task(dispatcher())
            second = asyncio.create_task(dispatcher())
            await asyncio.sleep(0.05)
            ready.set()
            claimed_first, claimed_second = await asyncio.gather(first, second)

            assert set(claimed_first) & set(claimed_second) == set(), "an event was claimed twice"
            assert len(claimed_first) + len(claimed_second) == 10

            async with factory() as session:
                attempts = (await session.scalars(select(OutboxEvent.attempts))).all()
            assert sorted(attempts) == [1] * 10, "an event was attempted more than once"
        finally:
            # This test commits, so it clears up rather than relying on a rollback.
            async with factory() as session, session.begin():
                await session.execute(text("TRUNCATE pr_jobs CASCADE"))


class TestTheDailyTokenLedger:
    """A ceiling that has to survive a worker restart, so it is read from the rows.

    Against real Postgres, because the whole claim is that the figure is durable -- an
    in-memory counter would pass any test that did not restart something, and restarting a
    stub proves nothing.
    """

    @staticmethod
    async def _a_call(
        session: AsyncSession, job_id: UUID, *, prompt: int, completion: int, at: datetime
    ) -> None:
        session.add(
            AgentRun(
                job_id=job_id,
                role=AgentRole.ANALYZER,
                provider="anthropic",
                model="claude-opus-5-6",
                prompt_tokens=prompt,
                completion_tokens=completion,
                succeeded=True,
                created_at=at,
            )
        )
        await session.flush()

    async def test_an_empty_day_has_spent_nothing(self, db_session: AsyncSession) -> None:
        ledger = repo.DailyLedger(limit=1000)

        assert await ledger.spent_today(db_session, datetime.now(UTC)) == 0

    async def test_it_sums_both_directions(self, db_session: AsyncSession) -> None:
        # Input and output both cost money, and a ledger that counted one would be wrong by
        # whichever is larger.
        created = await repo.create_job_with_outbox(db_session, a_job("d-ledger-1"))
        now = datetime.now(UTC)
        await self._a_call(db_session, created.job.id, prompt=100, completion=40, at=now)
        await self._a_call(db_session, created.job.id, prompt=7, completion=3, at=now)

        assert await repo.DailyLedger(limit=1000).spent_today(db_session, now) == 150

    async def test_yesterdays_spend_does_not_count(self, db_session: AsyncSession) -> None:
        created = await repo.create_job_with_outbox(db_session, a_job("d-ledger-2"))
        now = datetime.now(UTC).replace(hour=12)
        await self._a_call(
            db_session, created.job.id, prompt=9999, completion=9999, at=now - timedelta(days=1)
        )

        assert await repo.DailyLedger(limit=100).spent_today(db_session, now) == 0

    async def test_the_boundary_is_midnight_utc(self, db_session: AsyncSession) -> None:
        """Not a local midnight.

        A boundary that moves with a host's timezone is a boundary nobody can reason about,
        and this one decides whether work stops.
        """
        created = await repo.create_job_with_outbox(db_session, a_job("d-ledger-3"))
        noon = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
        just_after_midnight = noon.replace(hour=0, minute=1)
        just_before = just_after_midnight - timedelta(minutes=2)

        await self._a_call(
            db_session, created.job.id, prompt=10, completion=0, at=just_after_midnight
        )
        await self._a_call(db_session, created.job.id, prompt=500, completion=0, at=just_before)

        assert await repo.DailyLedger(limit=1000).spent_today(db_session, noon) == 10

    async def test_a_ceiling_not_yet_reached_permits_the_call(
        self, db_session: AsyncSession
    ) -> None:
        created = await repo.create_job_with_outbox(db_session, a_job("d-ledger-4"))
        now = datetime.now(UTC)
        await self._a_call(db_session, created.job.id, prompt=50, completion=0, at=now)

        await repo.DailyLedger(limit=100).check(db_session, now)

    async def test_reaching_the_ceiling_stops_the_next_call(self, db_session: AsyncSession) -> None:
        created = await repo.create_job_with_outbox(db_session, a_job("d-ledger-5"))
        now = datetime.now(UTC)
        await self._a_call(db_session, created.job.id, prompt=60, completion=40, at=now)

        with pytest.raises(BudgetExhaustedError) as caught:
            await repo.DailyLedger(limit=100).check(db_session, now)

        assert caught.value.context["spent_today"] == 100
        assert caught.value.context["limit"] == 100

    async def test_the_breach_is_terminal(self, db_session: AsyncSession) -> None:
        # A spent daily budget is not retried: tomorrow is not a retry interval.
        assert issubclass(BudgetExhaustedError, PolicyRejectionError)

    async def test_it_counts_every_job_not_just_this_one(self, db_session: AsyncSession) -> None:
        """The point of a daily ceiling.

        A per-job limit cannot stop a hundred jobs each spending their allowance, which is
        precisely the shape of a repository whose CI is failing on every push.
        """
        now = datetime.now(UTC)
        for index in range(3):
            created = await repo.create_job_with_outbox(db_session, a_job(f"d-ledger-many-{index}"))
            await self._a_call(db_session, created.job.id, prompt=40, completion=0, at=now)

        assert await repo.DailyLedger(limit=1000).spent_today(db_session, now) == 120


class TestTheQueueGauges:
    """Depth and age, read from the database rather than counted in a worker.

    A counter in a worker that has just restarted answers "how deep is the queue" with zero,
    which is the one answer that is always wrong at the moment it matters most.
    """

    async def test_an_empty_queue_reports_zeroes_rather_than_nothing(
        self, db_session: AsyncSession
    ) -> None:
        gauges = await repo.read_queue_gauges(db_session)

        assert gauges.undispatched_events == 0
        assert gauges.queued_jobs == 0
        assert gauges.running_jobs == 0
        # Zero, not None. A dashboard that has to special-case an absent age shows a gap
        # where it should show a floor.
        assert gauges.oldest_event_age_seconds == 0.0
        assert gauges.oldest_queued_age_seconds == 0.0

    async def test_a_committed_delivery_appears_as_an_undispatched_event(
        self, db_session: AsyncSession
    ) -> None:
        await repo.create_job_with_outbox(db_session, a_job("gauge-one"))
        await db_session.flush()

        gauges = await repo.read_queue_gauges(db_session)

        assert gauges.undispatched_events == 1

    async def test_the_age_is_measured_against_the_database_clock(
        self, db_session: AsyncSession
    ) -> None:
        """Both instants are the server's.

        Comparing a database timestamp against the worker's own `datetime.now()` is how a few
        seconds of clock drift becomes a queue that appears to hold work from the future --
        and a negative age reads as a bug in the dashboard rather than in the clock.
        """
        created = await repo.create_job_with_outbox(db_session, a_job("gauge-age"))
        await db_session.flush()
        # Backdated through the row rather than by waiting, so the test takes no time.
        await db_session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.job_id == created.job.id)
            .values(created_at=datetime.now(UTC) - timedelta(minutes=5))
            .execution_options(synchronize_session=False)
        )

        gauges = await repo.read_queue_gauges(db_session)

        assert 290 <= gauges.oldest_event_age_seconds <= 310

    async def test_a_queued_job_is_counted_and_aged(self, db_session: AsyncSession) -> None:
        created = await repo.create_job_with_outbox(db_session, a_job("gauge-queued"))
        await repo.transition_job_state(
            db_session, created.job.id, expected=JobState.ACCEPTED, target=JobState.QUEUED
        )
        await db_session.flush()

        gauges = await repo.read_queue_gauges(db_session)

        assert gauges.queued_jobs == 1
        assert gauges.running_jobs == 0

    async def test_a_job_past_its_deadline_is_reported_as_stuck(
        self, db_session: AsyncSession
    ) -> None:
        """The signal that something went wrong rather than slowly.

        A job past its deadline that is still marked running means the worker that owned it
        neither published a partial report nor stopped -- it was killed, or it is wedged.
        Nothing else in this system reports that.
        """
        created = await repo.create_job_with_outbox(db_session, a_job("gauge-stuck"))
        await repo.transition_job_state(
            db_session, created.job.id, expected=JobState.ACCEPTED, target=JobState.QUEUED
        )
        await repo.transition_job_state(
            db_session,
            created.job.id,
            expected=JobState.QUEUED,
            target=JobState.RUNNING,
            deadline_at=datetime.now(UTC) - timedelta(minutes=1),
        )
        await db_session.flush()

        gauges = await repo.read_queue_gauges(db_session)

        assert gauges.running_jobs == 1
        assert gauges.jobs_past_deadline == 1

    async def test_a_running_job_inside_its_deadline_is_not_stuck(
        self, db_session: AsyncSession
    ) -> None:
        created = await repo.create_job_with_outbox(db_session, a_job("gauge-running"))
        await repo.transition_job_state(
            db_session, created.job.id, expected=JobState.ACCEPTED, target=JobState.QUEUED
        )
        await repo.transition_job_state(
            db_session,
            created.job.id,
            expected=JobState.QUEUED,
            target=JobState.RUNNING,
            deadline_at=datetime.now(UTC) + timedelta(minutes=20),
        )
        await db_session.flush()

        gauges = await repo.read_queue_gauges(db_session)

        assert gauges.running_jobs == 1
        assert gauges.jobs_past_deadline == 0

    async def test_one_statement_rather_than_six(self, db_session: AsyncSession) -> None:
        """Six round trips on a connection from a pool of five, on an interval, is a cost
        this host notices. The subqueries are what keep it to one."""
        source = (PROJECT_ROOT / "app/db/repositories.py").read_text()
        body = source.split("async def read_queue_gauges")[1].split("\ndef ")[0]

        assert body.count("await session.execute") == 1
        assert "scalar_subquery()" in body
