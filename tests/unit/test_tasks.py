"""The job entry point.

Mostly about the three guards that run before any work. They are what lets everything
upstream be careless: the dispatcher may enqueue a duplicate, GitHub may redeliver, and a
second push may supersede a revision while its event is in flight. Each of those arrives here
and must cost nothing.

The last test is the phase gate: the exact head SHA appears in the worker's log.
"""

import contextlib
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.core.config import Settings
from app.core.enums import TERMINAL_JOB_STATES, JobState
from app.core.redaction import Redactor
from app.db import repositories
from app.db.models import PRJob
from app.db.session import Database
from app.worker.arq_worker import (
    CONTAINER_SLOT_KEY,
    DATABASE_KEY,
    REDACTOR_KEY,
    SETTINGS_KEY,
    WorkerCtx,
    settings_of,
)
from app.worker.outbox_dispatcher import PR_JOB_TASK
from app.worker.tasks import (
    OUTCOME_ALREADY_FINISHED,
    OUTCOME_COMPLETED,
    OUTCOME_UNKNOWN_JOB,
    run_pr_job,
)

pytestmark = pytest.mark.unit

HEAD_SHA = "9f" + "0" * 38
BASE_SHA = "ab" + "1" * 38


def a_job(state: JobState = JobState.QUEUED, job_id: UUID | None = None) -> PRJob:
    """A row as the worker would find it, built without a session."""
    job = PRJob()
    job.id = job_id or uuid4()
    job.state = state
    job.repository_full_name = "acme/widgets"
    job.pr_number = 7
    job.head_sha = HEAD_SHA
    job.base_sha = BASE_SHA
    return job


def context(**overrides: Any) -> WorkerCtx:
    """A worker context holding a real `Database`, whose transactions these tests replace.

    Real because the accessors check the type, and that check is worth keeping: a duck-typed
    stand-in would also let a genuine wiring mistake through. No connection is opened -- the
    engine is built lazily and `transaction` is patched out by the fixture below.
    """
    config = Settings(_env_file=None, **overrides)
    return {
        SETTINGS_KEY: config,
        DATABASE_KEY: Database.create(config, application_name="task-test"),
        REDACTOR_KEY: Redactor(),
        CONTAINER_SLOT_KEY: None,
    }


@pytest.fixture(autouse=True)
def _transactions_without_a_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hand out a session nothing in this file looks at.

    The repository calls are stubbed, so the session is never used; what matters is that the
    transaction boundaries still open and close exactly where the code puts them.
    """

    @contextlib.asynccontextmanager
    async def transaction(_self: Database) -> AsyncIterator[object]:
        yield object()

    monkeypatch.setattr(Database, "transaction", transaction)


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stand in for the repository, recording every transition and audit event."""
    state: dict[str, Any] = {"job": None, "transitions": [], "audits": []}

    async def get_job(_session: object, job_id: UUID) -> PRJob | None:
        found: PRJob | None = state["job"]
        return found

    async def transition(_session: object, job_id: UUID, **kwargs: Any) -> PRJob:
        state["transitions"].append(
            (kwargs["expected"], kwargs["target"], kwargs.get("deadline_at"))
        )
        return a_job(kwargs["target"], job_id)

    async def audit(_session: object, **kwargs: Any) -> None:
        state["audits"].append(kwargs)

    monkeypatch.setattr(repositories, "get_job", get_job)
    monkeypatch.setattr(repositories, "transition_job_state", transition)
    monkeypatch.setattr(repositories, "append_audit_event", audit)
    return state


class TestTheGuards:
    async def test_a_job_that_no_longer_exists_is_reported_not_retried(
        self, recorded: dict[str, Any]
    ) -> None:
        # Raising would have ARQ try it again, and no number of retries brings a deleted row
        # back.
        recorded["job"] = None

        outcome = await run_pr_job(context(), str(uuid4()))

        assert outcome == OUTCOME_UNKNOWN_JOB
        assert recorded["transitions"] == []

    @pytest.mark.parametrize("state", sorted(TERMINAL_JOB_STATES, key=lambda s: s.value))
    async def test_a_finished_job_is_left_alone(
        self, recorded: dict[str, Any], state: JobState
    ) -> None:
        # Every terminal state, not a chosen few: this guard is what makes a duplicate
        # enqueue and a redelivery free.
        recorded["job"] = a_job(state)

        outcome = await run_pr_job(context(), str(recorded["job"].id))

        assert outcome == OUTCOME_ALREADY_FINISHED
        assert recorded["transitions"] == []

    async def test_a_superseded_job_does_no_work(self, recorded: dict[str, Any]) -> None:
        # Its review would describe code that no longer exists, which is worse than no review.
        recorded["job"] = a_job(JobState.SUPERSEDED)

        assert await run_pr_job(context(), str(recorded["job"].id)) == OUTCOME_ALREADY_FINISHED


class TestTheRun:
    async def test_a_queued_job_runs_to_a_terminal_state(self, recorded: dict[str, Any]) -> None:
        recorded["job"] = a_job(JobState.QUEUED)

        outcome = await run_pr_job(context(), str(recorded["job"].id))

        assert outcome == OUTCOME_COMPLETED
        moves = [(expected, target) for expected, target, _deadline in recorded["transitions"]]
        assert moves == [
            (JobState.QUEUED, JobState.RUNNING),
            (JobState.RUNNING, JobState.PUBLISHING),
            (JobState.PUBLISHING, JobState.SUCCEEDED),
        ]

    async def test_the_deadline_is_stamped_when_the_run_starts(
        self, recorded: dict[str, Any]
    ) -> None:
        # Stamped on entry to RUNNING so a run that outlives its budget can publish an honest
        # partial report rather than being killed mid-flight.
        recorded["job"] = a_job(JobState.QUEUED)
        ctx = context()
        budget = settings_of(ctx).job_deadline_seconds
        before = datetime.now(UTC)

        await run_pr_job(ctx, str(recorded["job"].id))

        _expected, target, deadline = recorded["transitions"][0]
        assert target is JobState.RUNNING
        assert deadline is not None
        # The budget from configuration, measured from the moment the run began.
        assert (
            before + timedelta(seconds=budget)
            <= deadline
            <= datetime.now(UTC) + timedelta(seconds=budget)
        )

    async def test_the_record_says_plainly_that_nothing_was_reviewed(
        self, recorded: dict[str, Any]
    ) -> None:
        # The state alone would claim a review that never happened, so the audit row says
        # otherwise for anything reading the database later.
        recorded["job"] = a_job(JobState.QUEUED)

        await run_pr_job(context(), str(recorded["job"].id))

        audit = recorded["audits"][0]
        assert audit["event_type"] == "skeleton_run_completed"
        assert "no review was performed" in str(audit["payload"]["note"])

    async def test_the_audit_writer_is_given_the_redactor(self, recorded: dict[str, Any]) -> None:
        recorded["job"] = a_job(JobState.QUEUED)

        await run_pr_job(context(), str(recorded["job"].id))

        assert isinstance(recorded["audits"][0]["redactor"], Redactor)


class TestTheQueueContract:
    def test_the_registered_name_is_the_one_the_dispatcher_enqueues(self) -> None:
        # A mismatch would leave events marked dispatched and nothing ever running them.
        assert run_pr_job.__name__ == PR_JOB_TASK


class TestThePhaseGate:
    async def test_the_worker_logs_the_exact_head_sha(
        self, recorded: dict[str, Any], caplog: pytest.LogCaptureFixture
    ) -> None:
        """The gate for this phase.

        A signed webhook has to come out the other end as a worker log line naming the commit
        it was handed. Anything less and the path is not demonstrably connected.
        """
        recorded["job"] = a_job(JobState.QUEUED)

        with caplog.at_level(logging.INFO):
            await run_pr_job(context(), str(recorded["job"].id))

        started = [r for r in caplog.records if r.message == "run started"]
        assert len(started) == 1
        assert started[0].head_sha == HEAD_SHA  # type: ignore[attr-defined]
        assert started[0].repository == "acme/widgets"  # type: ignore[attr-defined]
        assert started[0].pr_number == 7  # type: ignore[attr-defined]
