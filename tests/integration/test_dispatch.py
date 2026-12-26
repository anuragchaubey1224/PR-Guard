"""Dispatch against real PostgreSQL and real Redis.

Three things can only be shown here. That an event committed while Redis was unreachable is
still dispatched once it comes back -- the reason the outbox exists at all. That an event
claimed by a dispatcher which then died comes back by itself. And that blocking work does not
stop the dispatcher, provided it runs off the event loop, which is the rule the whole worker
design rests on.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from arq.connections import ArqRedis, RedisSettings, create_pool
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import app.worker.outbox_dispatcher as dispatcher_module
from app.core.config import Settings
from app.core.enums import JobState, OutboxState
from app.core.redaction import Redactor
from app.core.security import SIGNATURE_HEADER, compute_signature
from app.db import repositories as repo
from app.db.models import OutboxEvent, PRJob
from app.db.session import Database
from app.main import create_app
from app.worker import pipeline, tasks
from app.worker.arq_worker import (
    CONTAINER_SLOT_KEY,
    DATABASE_KEY,
    REDACTOR_KEY,
    SETTINGS_KEY,
    WorkerCtx,
    database_of,
    redactor_of,
    settings_of,
)
from app.worker.outbox_dispatcher import PR_JOB_TASK, dispatch_once, run_dispatcher
from app.worker.tasks import OUTCOME_ALREADY_FINISHED, OUTCOME_COMPLETED, run_pr_job

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _restore_root_logging() -> Iterator[None]:
    """Anything that runs a lifespan installs its own handlers; put the suite's back."""
    root = logging.getLogger()
    handlers = root.handlers[:]
    level = root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


class FlakyQueue:
    """The real client, with the outage switched on and off.

    An ARQ pool cannot be opened against a Redis that is already down, so "Redis is
    unavailable" cannot be staged that way. The shape that actually occurs is this one: a pool
    that was working when the worker started and stopped answering afterwards. Everything
    except the outage is the real client against the real server, including the recovery.
    """

    def __init__(self, pool: ArqRedis) -> None:
        self._pool = pool
        self.down = True

    async def enqueue_job(
        self, function: str, *args: object, _job_id: str | None = None
    ) -> object | None:
        if self.down:
            raise ConnectionError("Error 61 connecting to redis. Connect call failed.")
        return await self._pool.enqueue_job(function, *args, _job_id=_job_id)


def settings_for(database_url: str, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {"database_url": database_url}
    return Settings(_env_file=None, **{**defaults, **overrides})


@pytest_asyncio.fixture(loop_scope="session")
async def database(dedicated_engine: AsyncEngine) -> AsyncIterator[Database]:
    """A `Database` over this module's own database, cleared on the way in."""
    async with dedicated_engine.begin() as connection:
        await connection.execute(text("DELETE FROM pr_jobs"))
    yield Database(
        engine=dedicated_engine,
        sessionmaker=async_sessionmaker(dedicated_engine, expire_on_commit=False),
    )


@pytest_asyncio.fixture(loop_scope="session")
async def reader(dedicated_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with AsyncSession(dedicated_engine, expire_on_commit=False) as session:
        yield session


@pytest_asyncio.fixture(loop_scope="session")
async def queue(redis_url: str) -> AsyncIterator[ArqRedis]:
    """A real ARQ client against the test Redis, left empty on both sides."""
    pool = await create_pool(RedisSettings.from_dsn(redis_url))
    await pool.flushdb()
    try:
        yield pool
    finally:
        await pool.flushdb()
        await pool.aclose()


async def a_committed_job(database: Database, *, delivery: str, head_sha: str) -> UUID:
    """A job and its outbox event, exactly as the webhook writes them."""
    async with database.transaction() as session:
        creation = await repo.create_job_with_outbox(
            session,
            repo.NewJob(
                delivery_id=delivery,
                event="pull_request",
                action="opened",
                repository_full_name="acme/widgets",
                repository_id=42,
                pr_number=7,
                head_sha=head_sha,
                base_sha="b" * 40,
                head_repository_id=42,
            ),
        )
        return creation.job.id


class TestTheHappyPath:
    async def test_a_committed_job_reaches_the_queue(
        self, database: Database, queue: ArqRedis, reader: AsyncSession
    ) -> None:
        """The phase gate, from the database's side: the outbox row ends up dispatched."""
        job_id = await a_committed_job(database, delivery="d-1", head_sha="a" * 40)

        outcome = await dispatch_once(database, queue, settings_for(str(database.engine.url)))

        assert outcome.dispatched == 1
        event = await reader.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
        assert event is not None
        await reader.refresh(event)
        assert event.state is OutboxState.DISPATCHED
        assert event.dispatched_at is not None

    async def test_the_job_is_marked_queued_in_the_same_breath(
        self, database: Database, queue: ArqRedis, reader: AsyncSession
    ) -> None:
        job_id = await a_committed_job(database, delivery="d-2", head_sha="a" * 40)

        await dispatch_once(database, queue, settings_for(str(database.engine.url)))

        job = await reader.get(PRJob, job_id)
        assert job is not None
        await reader.refresh(job)
        assert job.state is JobState.QUEUED

    async def test_the_queued_job_carries_its_id(self, database: Database, queue: ArqRedis) -> None:
        job_id = await a_committed_job(database, delivery="d-3", head_sha="c" * 40)

        await dispatch_once(database, queue, settings_for(str(database.engine.url)))

        queued = await queue.queued_jobs()
        assert [(j.function, j.args) for j in queued] == [(PR_JOB_TASK, (str(job_id),))]


class TestRedisUnavailable:
    async def test_an_event_survives_an_outage_and_goes_out_on_recovery(
        self, database: Database, queue: ArqRedis, reader: AsyncSession
    ) -> None:
        """Why the outbox exists.

        The job was committed and acknowledged with a `202` while the queue was unreachable.
        Nothing about that acknowledgement was a lie: the event waits, and the next pass after
        Redis returns sends it.
        """
        job_id = await a_committed_job(database, delivery="d-down", head_sha="d" * 40)
        config = settings_for(str(database.engine.url))
        flaky = FlakyQueue(queue)

        outcome = await dispatch_once(database, flaky, config)

        assert outcome.deferred == 1
        event = await reader.scalar(select(OutboxEvent).where(OutboxEvent.job_id == job_id))
        assert event is not None
        await reader.refresh(event)
        assert event.state is OutboxState.PENDING
        assert event.attempts == 1
        assert event.last_error
        event_id = event.id

        # Redis is back. The event is due again only after its backoff, so the wait is
        # shortened rather than slept through.
        async with database.transaction() as session:
            await session.execute(
                text("UPDATE outbox_events SET next_attempt_at = now() WHERE job_id = :job"),
                {"job": job_id},
            )

        flaky.down = False
        recovered = await dispatch_once(database, flaky, config)

        assert recovered.dispatched == 1
        # Re-read rather than refresh the object above: its state is what the assertion is
        # about, and reusing the narrowed variable hides a comparison that cannot hold.
        final = await reader.scalar(select(OutboxEvent.state).where(OutboxEvent.id == event_id))
        assert final is OutboxState.DISPATCHED


class TestDuplicates:
    async def test_the_same_job_enqueued_twice_is_one_queued_job(
        self, database: Database, queue: ArqRedis
    ) -> None:
        # The queue-level key is the second line of defence behind the unique delivery id.
        job_id = await a_committed_job(database, delivery="d-dup", head_sha="e" * 40)

        first = await queue.enqueue_job(PR_JOB_TASK, str(job_id), _job_id=str(job_id))
        second = await queue.enqueue_job(PR_JOB_TASK, str(job_id), _job_id=str(job_id))

        assert first is not None
        assert second is None
        assert len(await queue.queued_jobs()) == 1


class TestADeadDispatcher:
    async def test_a_claimed_event_comes_back_by_itself(
        self, database: Database, reader: AsyncSession
    ) -> None:
        """A dispatcher killed between claiming and enqueuing loses nothing.

        The claim only hides the row for the length of its lease. Nothing has to notice the
        process died, which is what makes the worker safe to kill at any moment.
        """
        await a_committed_job(database, delivery="d-lease", head_sha="f" * 40)

        async with database.transaction() as session:
            claimed = await repo.claim_outbox_events(session, limit=10, lease_seconds=0.2)
        assert len(claimed) == 1

        async with database.transaction() as session:
            while_leased = await repo.claim_outbox_events(session, limit=10, lease_seconds=0.2)
        assert while_leased == [], "the lease did not hide the row"

        await asyncio.sleep(0.3)

        async with database.transaction() as session:
            after_lease = await repo.claim_outbox_events(session, limit=10, lease_seconds=30)
        assert [event.event_id for event in after_lease] == [claimed[0].event_id]
        assert after_lease[0].attempts == claimed[0].attempts + 1


class TestBlockingWorkDoesNotStopTheDispatcher:
    """§1.5, demonstrated in both directions.

    One test shows the rule being followed, the other shows what it costs to break it. Without
    the second, the first would pass just as well on a dispatcher that never ran.
    """

    @staticmethod
    def _counting_pass(monkeypatch: pytest.MonkeyPatch) -> list[int]:
        passes = [0]
        original = dispatcher_module.dispatch_once

        async def counted(*args: Any) -> Any:
            passes[0] += 1
            return await original(*args)

        monkeypatch.setattr(dispatcher_module, "dispatch_once", counted)
        return passes

    async def test_work_handed_to_a_thread_leaves_it_polling(
        self, database: Database, queue: ArqRedis, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        passes = self._counting_pass(monkeypatch)
        config = settings_for(str(database.engine.url), outbox_poll_interval_seconds=0.01)
        dispatcher = asyncio.create_task(run_dispatcher(database, queue, config))
        await asyncio.sleep(0.05)
        before = passes[0]

        # Exactly how every Docker and git call in the later phases is made.
        await asyncio.to_thread(time.sleep, 0.5)

        after = passes[0]
        dispatcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dispatcher

        assert after - before > 5, f"the dispatcher only managed {after - before} passes"

    async def test_work_left_on_the_loop_stops_it_dead(
        self, database: Database, queue: ArqRedis, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The same half second, spent the wrong way. Nothing is dispatched, no health key is
        # written, and nothing anywhere reports a problem.
        passes = self._counting_pass(monkeypatch)
        config = settings_for(str(database.engine.url), outbox_poll_interval_seconds=0.01)
        dispatcher = asyncio.create_task(run_dispatcher(database, queue, config))
        await asyncio.sleep(0.05)
        before = passes[0]

        # The linter forbids this line, and rightly: it is the same rule the worker design
        # depends on. Silenced only here, because a test that demonstrated the failure without
        # being allowed to cause it would demonstrate nothing.
        time.sleep(0.5)  # noqa: ASYNC251

        after = passes[0]
        dispatcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dispatcher

        assert after == before, "a blocking call on the loop should have frozen the dispatcher"


@pytest.fixture
def a_review_that_only_moves_the_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the review, keep the state machine.

    These tests are about the path from a committed row to a worker, and that path is real
    here: a real database, a real Redis, the real dispatcher and the real task. What is
    replaced is the review itself, which would need a container, a model and GitHub -- all
    three of which the Docker tier exercises for real in `test_end_to_end.py`.

    The stand-in still makes the terminal transitions, because the durable state machine is
    part of what these tests check: a stub that returned without moving the row would let a
    broken transition pass as a successful dispatch.
    """

    async def _review(ports: Any, identity: Any, job_deadline: datetime) -> pipeline.Outcome:
        async with ports.database.transaction() as session:
            await repo.transition_job_state(
                session, identity.job_id, expected=JobState.RUNNING, target=JobState.PUBLISHING
            )
            await repo.transition_job_state(
                session,
                identity.job_id,
                expected=JobState.PUBLISHING,
                target=JobState.SUCCEEDED,
            )
        return pipeline.Outcome(
            state=JobState.SUCCEEDED,
            verdict="tests_passed",
            comment_id=77,
            patch_attempts=0,
            body_length=512,
        )

    def _ports(ctx: WorkerCtx) -> Any:
        return pipeline.Ports(
            settings=settings_of(ctx),
            database=database_of(ctx),
            redactor=redactor_of(ctx),
            github=None,  # type: ignore[arg-type]
            comments=None,  # type: ignore[arg-type]
            fetcher=None,  # type: ignore[arg-type]
            dependencies=None,  # type: ignore[arg-type]
            runner=None,  # type: ignore[arg-type]
            llm=None,  # type: ignore[arg-type]
        )

    monkeypatch.setattr(pipeline, "review", _review)
    monkeypatch.setattr(tasks, "ports_of", _ports)


class TestRunningADispatchedJob:
    @staticmethod
    def _worker_context(database: Database, config: Settings) -> WorkerCtx:
        return {
            SETTINGS_KEY: config,
            DATABASE_KEY: database,
            REDACTOR_KEY: Redactor(),
            CONTAINER_SLOT_KEY: asyncio.Semaphore(1),
        }

    @pytest.mark.usefixtures("a_review_that_only_moves_the_state")
    async def test_a_queued_job_runs_once_and_then_never_again(
        self, database: Database, queue: ArqRedis, reader: AsyncSession
    ) -> None:
        """Redelivery of a finished job costs nothing.

        Which is what lets the dispatcher be careless: its lease can expire, ARQ can hand the
        same job over twice, and the second arrival stops at the guard.
        """
        job_id = await a_committed_job(database, delivery="d-run", head_sha="1" * 40)
        config = settings_for(str(database.engine.url))
        await dispatch_once(database, queue, config)
        ctx = self._worker_context(database, config)

        first = await run_pr_job(ctx, str(job_id))
        second = await run_pr_job(ctx, str(job_id))

        assert first == OUTCOME_COMPLETED
        assert second == OUTCOME_ALREADY_FINISHED
        state = await reader.scalar(select(PRJob.state).where(PRJob.id == job_id))
        assert state is JobState.SUCCEEDED

    async def test_a_superseded_job_is_left_alone(
        self, database: Database, queue: ArqRedis, reader: AsyncSession
    ) -> None:
        job_id = await a_committed_job(database, delivery="d-old", head_sha="2" * 40)
        config = settings_for(str(database.engine.url))
        await dispatch_once(database, queue, config)

        newer = await a_committed_job(database, delivery="d-new", head_sha="3" * 40)
        async with database.transaction() as session:
            await repo.supersede_open_jobs(
                session,
                repository_full_name="acme/widgets",
                pr_number=7,
                keep_job_id=newer,
            )

        outcome = await run_pr_job(self._worker_context(database, config), str(job_id))

        assert outcome == OUTCOME_ALREADY_FINISHED
        state = await reader.scalar(select(PRJob.state).where(PRJob.id == job_id))
        assert state is JobState.SUPERSEDED


class TestThePhaseGate:
    @pytest.mark.usefixtures("a_review_that_only_moves_the_state")
    async def test_a_signed_webhook_ends_as_a_worker_log_naming_the_commit(
        self,
        dedicated_database: str,
        database: Database,
        queue: ArqRedis,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The gate for Phase 3, end to end.

        A signed delivery goes in at the HTTP edge; the outbox row comes out dispatched and
        the worker logs the exact commit it was handed. Everything between is real but the
        review itself, which needs a container, a model and GitHub -- the Docker tier runs
        that for real in `test_end_to_end.py`.
        """
        head_sha = "7e" + "4" * 38
        secret = "a-phase-three-webhook-secret"
        config = settings_for(dedicated_database, github_webhook_secret=secret)
        app = create_app(config)
        body = json.dumps(
            {
                "action": "opened",
                "repository": {"id": 42, "full_name": "acme/widgets"},
                "pull_request": {
                    "number": 11,
                    "draft": False,
                    "head": {"sha": head_sha, "repo": {"id": 42}},
                    "base": {"sha": "b" * 40},
                    "user": {"login": "dev", "type": "User"},
                },
            }
        ).encode()

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
                accepted = await client.post(
                    "/webhooks/github",
                    content=body,
                    headers={
                        "X-GitHub-Event": "pull_request",
                        "X-GitHub-Delivery": "d-gate",
                        SIGNATURE_HEADER: compute_signature(body, secret),
                    },
                )

        assert accepted.status_code == 202
        job_id = accepted.json()["job_id"]

        outcome = await dispatch_once(database, queue, config)
        assert outcome.dispatched == 1

        # The lifespan above configured logging, which replaces the root handlers and takes
        # caplog's with them. Putting it back is what makes this assertion possible at all.
        logging.getLogger().addHandler(caplog.handler)

        with caplog.at_level(logging.INFO):
            await run_pr_job(TestRunningADispatchedJob._worker_context(database, config), job_id)

        started = [r for r in caplog.records if r.message == "run started"]
        assert len(started) == 1
        assert started[0].head_sha == head_sha  # type: ignore[attr-defined]
