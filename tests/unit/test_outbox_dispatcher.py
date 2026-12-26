"""The dispatcher's control flow.

The claim and mark statements are asserted against real PostgreSQL in the integration tier.
What is asserted here is the part no database can show: that one event's failure does not
take its siblings down, that a shutdown leaves unsent events claimable rather than failed,
and above all that the loop does not end. A dispatcher that exits leaves every committed job
in the outbox while the API goes on answering `202` -- a total outage that looks healthy.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest

import app.worker.outbox_dispatcher as dispatcher_module
from app.core.config import Settings
from app.core.enums import OutboxState
from app.db import repositories
from app.db.repositories import ClaimedEvent
from app.worker.outbox_dispatcher import (
    CLAIM_BATCH,
    PR_JOB_TASK,
    DispatchOutcome,
    dispatch_once,
    run_dispatcher,
)

pytestmark = pytest.mark.unit


class FakeDatabase:
    """Hands out a session nothing in these tests looks at."""

    def __init__(self) -> None:
        self.transactions = 0

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[object]:
        self.transactions += 1
        yield object()


class FakeQueue:
    """Records enqueues, and fails the ones it is told to."""

    def __init__(self, *, fail_for: set[str] | None = None) -> None:
        self.calls: list[tuple[str, tuple[object, ...], str | None]] = []
        self.fail_for = fail_for or set()

    async def enqueue_job(
        self, function: str, *args: object, _job_id: str | None = None
    ) -> object | None:
        if _job_id in self.fail_for:
            raise ConnectionError("redis is not answering")
        self.calls.append((function, args, _job_id))
        return object()


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


def an_event(attempts: int = 0, job_id: UUID | None = None) -> ClaimedEvent:
    return ClaimedEvent(event_id=uuid4(), job_id=job_id or uuid4(), attempts=attempts)


@pytest.fixture
def repo_stub(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stand in for the four repository calls, recording what each was asked to do."""
    recorded: dict[str, Any] = {
        "claimed": [],
        "dispatched": [],
        "failed": [],
        "queued": [],
        "next_state": None,
        "still_waiting": True,
    }

    async def claim(_session: object, *, limit: int, lease_seconds: float) -> list[ClaimedEvent]:
        recorded["limit"] = limit
        recorded["lease_seconds"] = lease_seconds
        batch: list[ClaimedEvent] = recorded["claimed"]
        return batch

    async def dispatched(_session: object, event_id: UUID) -> None:
        recorded["dispatched"].append(event_id)

    async def failed(_session: object, event_id: UUID, **kwargs: Any) -> OutboxState:
        recorded["failed"].append((event_id, kwargs))
        state: OutboxState = recorded["next_state"] or OutboxState.PENDING
        return state

    async def queued(_session: object, job_id: UUID) -> bool:
        recorded["queued"].append(job_id)
        waiting: bool = recorded["still_waiting"]
        return waiting

    monkeypatch.setattr(repositories, "claim_outbox_events", claim)
    monkeypatch.setattr(repositories, "mark_job_queued", queued)
    monkeypatch.setattr(repositories, "mark_outbox_dispatched", dispatched)
    monkeypatch.setattr(repositories, "mark_outbox_failed", failed)
    return recorded


class TestOnePass:
    async def test_an_empty_outbox_touches_the_queue_not_at_all(
        self, repo_stub: dict[str, Any]
    ) -> None:
        queue = FakeQueue()

        outcome = await dispatch_once(FakeDatabase(), queue, settings())  # type: ignore[arg-type]

        assert outcome == DispatchOutcome()
        assert queue.calls == []

    async def test_a_due_event_reaches_the_queue_and_is_recorded(
        self, repo_stub: dict[str, Any]
    ) -> None:
        event = an_event()
        repo_stub["claimed"] = [event]
        queue = FakeQueue()

        outcome = await dispatch_once(FakeDatabase(), queue, settings())  # type: ignore[arg-type]

        assert outcome.dispatched == 1
        assert queue.calls == [(PR_JOB_TASK, (str(event.job_id),), str(event.job_id))]
        assert repo_stub["dispatched"] == [event.event_id]

    async def test_the_queue_key_is_the_job_id(self, repo_stub: dict[str, Any]) -> None:
        # Enqueuing the same id twice collapses to one job, which is the second line of
        # defence behind the unique delivery id in the database.
        event = an_event()
        repo_stub["claimed"] = [event]
        queue = FakeQueue()

        await dispatch_once(FakeDatabase(), queue, settings())  # type: ignore[arg-type]

        _function, args, job_key = queue.calls[0]
        assert job_key == str(event.job_id) == args[0]

    async def test_a_failed_enqueue_is_deferred_with_its_attempt_count(
        self, repo_stub: dict[str, Any]
    ) -> None:
        event = an_event(attempts=2)
        repo_stub["claimed"] = [event]
        queue = FakeQueue(fail_for={str(event.job_id)})

        outcome = await dispatch_once(FakeDatabase(), queue, settings())  # type: ignore[arg-type]

        assert outcome == DispatchOutcome(claimed=1, deferred=1)
        recorded_id, kwargs = repo_stub["failed"][0]
        assert recorded_id == event.event_id
        assert kwargs["attempts"] == 2
        assert "ConnectionError" in kwargs["error"]

    async def test_a_spent_event_is_counted_as_dead_lettered(
        self, repo_stub: dict[str, Any]
    ) -> None:
        event = an_event(attempts=9)
        repo_stub["claimed"] = [event]
        repo_stub["next_state"] = OutboxState.DEAD_LETTER
        queue = FakeQueue(fail_for={str(event.job_id)})

        outcome = await dispatch_once(FakeDatabase(), queue, settings())  # type: ignore[arg-type]

        assert outcome == DispatchOutcome(claimed=1, dead_lettered=1)

    async def test_one_failure_does_not_stop_the_rest(self, repo_stub: dict[str, Any]) -> None:
        # Each event is recorded in its own transaction for exactly this reason.
        doomed, fine = an_event(), an_event()
        repo_stub["claimed"] = [doomed, fine]
        queue = FakeQueue(fail_for={str(doomed.job_id)})

        outcome = await dispatch_once(FakeDatabase(), queue, settings())  # type: ignore[arg-type]

        assert outcome == DispatchOutcome(claimed=2, dispatched=1, deferred=1)
        assert repo_stub["dispatched"] == [fine.event_id]

    async def test_the_caps_come_from_configuration(self, repo_stub: dict[str, Any]) -> None:
        event = an_event()
        repo_stub["claimed"] = [event]
        queue = FakeQueue(fail_for={str(event.job_id)})
        config = settings(outbox_max_attempts=4, outbox_backoff_cap_seconds=12.0)

        await dispatch_once(FakeDatabase(), queue, config)  # type: ignore[arg-type]

        _recorded_id, kwargs = repo_stub["failed"][0]
        assert kwargs["max_attempts"] == 4
        assert kwargs["backoff_cap_seconds"] == 12.0

    async def test_the_claim_is_bounded_and_leased(self, repo_stub: dict[str, Any]) -> None:
        await dispatch_once(FakeDatabase(), FakeQueue(), settings())  # type: ignore[arg-type]

        assert repo_stub["limit"] == CLAIM_BATCH
        assert repo_stub["lease_seconds"] > 0


class TestShutdownDuringDispatch:
    async def test_a_cancelled_enqueue_leaves_the_rest_claimed(
        self, repo_stub: dict[str, Any]
    ) -> None:
        """A shutdown must not mark unsent events as failed.

        They keep their lease and the next process claims them. Spending an attempt on a
        shutdown would walk an event towards the dead-letter state for something that was
        never its fault.
        """
        first, second = an_event(), an_event()
        repo_stub["claimed"] = [first, second]

        class CancellingQueue:
            async def enqueue_job(
                self, function: str, *args: object, _job_id: str | None = None
            ) -> object | None:
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await dispatch_once(FakeDatabase(), CancellingQueue(), settings())  # type: ignore[arg-type]

        assert repo_stub["failed"] == []
        assert repo_stub["dispatched"] == []


class TestTheOutcome:
    def test_a_short_batch_means_the_outbox_is_drained(self) -> None:
        assert DispatchOutcome(claimed=CLAIM_BATCH - 1).drained is True

    def test_a_full_batch_means_there_is_probably_more(self) -> None:
        # A backlog drained at one batch per poll interval would take minutes to clear.
        assert DispatchOutcome(claimed=CLAIM_BATCH).drained is False


class TestTheLoop:
    async def _run_passes(
        self, monkeypatch: pytest.MonkeyPatch, passes: list[Any], *, interval: float = 0.001
    ) -> int:
        calls = 0

        async def fake_pass(*_args: object) -> DispatchOutcome:
            nonlocal calls
            result = passes[min(calls, len(passes) - 1)]
            calls += 1
            if isinstance(result, Exception):
                raise result
            outcome: DispatchOutcome = result
            return outcome

        monkeypatch.setattr(dispatcher_module, "dispatch_once", fake_pass)
        task = asyncio.create_task(
            run_dispatcher(
                FakeDatabase(),  # type: ignore[arg-type]
                FakeQueue(),
                settings(outbox_poll_interval_seconds=interval),
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return calls

    async def test_an_unexpected_error_does_not_end_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The property the whole design rests on.

        If this loop exits, every job committed from then on sits in the outbox and nothing
        runs it, while the API keeps answering `202`. The outage is total and looks healthy.
        """
        calls = await self._run_passes(
            monkeypatch, [RuntimeError("something unforeseen"), DispatchOutcome()]
        )

        assert calls > 1

    async def test_a_database_outage_does_not_end_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = await self._run_passes(monkeypatch, [OSError("no route to host")])

        assert calls > 1

    async def test_cancellation_stops_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Asserted by `_run_passes` itself, which cancels and expects the error to surface
        # rather than be swallowed into a silent exit.
        assert await self._run_passes(monkeypatch, [DispatchOutcome()]) >= 1

    async def test_a_full_batch_is_followed_immediately(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # With a long poll interval, only a pass that skips the sleep can run many times.
        calls = await self._run_passes(
            monkeypatch,
            [DispatchOutcome(claimed=CLAIM_BATCH, dispatched=CLAIM_BATCH)],
            interval=30.0,
        )

        assert calls > 5

    async def test_a_drained_outbox_waits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = await self._run_passes(monkeypatch, [DispatchOutcome()], interval=30.0)

        assert calls == 1


class TestTheJobIsMarkedQueued:
    async def test_a_dispatched_event_also_queues_its_job(self, repo_stub: dict[str, Any]) -> None:
        # "The event is in Redis" and "the job is queued" are one fact, so they are one
        # transaction. The task's own guard expects to find the job in `queued`.
        event = an_event()
        repo_stub["claimed"] = [event]

        await dispatch_once(FakeDatabase(), FakeQueue(), settings())  # type: ignore[arg-type]

        assert repo_stub["queued"] == [event.job_id]

    async def test_a_job_that_moved_on_is_not_an_error(self, repo_stub: dict[str, Any]) -> None:
        """An ordinary race, not a lost update.

        A second push can supersede this revision while its event is still in flight. The
        dispatch still counts as done -- the task it enqueued will see the terminal state and
        do nothing.
        """
        event = an_event()
        repo_stub["claimed"] = [event]
        repo_stub["still_waiting"] = False

        outcome = await dispatch_once(FakeDatabase(), FakeQueue(), settings())  # type: ignore[arg-type]

        assert outcome == DispatchOutcome(claimed=1, dispatched=1)

    async def test_a_failed_enqueue_does_not_queue_the_job(self, repo_stub: dict[str, Any]) -> None:
        event = an_event()
        repo_stub["claimed"] = [event]
        queue = FakeQueue(fail_for={str(event.job_id)})

        await dispatch_once(FakeDatabase(), queue, settings())  # type: ignore[arg-type]

        assert repo_stub["queued"] == []
