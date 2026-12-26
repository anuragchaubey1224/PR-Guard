"""Moves committed outbox events into the ARQ queue.

Boundary: dispatch only, as an async task inside the worker process rather than a separate
container. Claims pending rows, enqueues the job id keyed by delivery id so a duplicate
collapses to one queued job, marks the event dispatched, and retries with exponential
backoff up to an attempt cap before dead-lettering.

Redis is a dispatch queue, not a durable record: an event that was committed but not yet
enqueued is recovered here, and workers must tolerate duplicate delivery.

The claim commits before the enqueue is attempted. Holding a row lock across a Redis call
would turn a slow queue into a stalled database, and the lease means a dispatcher that dies
mid-enqueue loses nothing -- the event simply comes back.
"""

import asyncio
import dataclasses
import logging
from typing import Final
from uuid import UUID

from app.core.config import Settings
from app.core.enums import OutboxState
from app.core.ports import JobQueue
from app.db import repositories as repo
from app.db.session import Database

logger = logging.getLogger(__name__)

PR_JOB_TASK: Final = "run_pr_job"
"""The registered name of the task a dispatched event starts.

A string because that is what a queue takes. Step 3.4 registers the function under exactly
this name; a mismatch would leave events dispatched and nothing ever running them.
"""

CLAIM_BATCH: Final = 10
"""How many events one pass may lease.

Enough to drain a short backlog in one pass without holding a long transaction. The worker
runs one job at a time, so a large batch would only queue work that waits anyway.
"""

CLAIM_LEASE_SECONDS: Final = 30.0
"""How long a claimed event stays invisible to other passes.

Long enough that a slow Redis call cannot see the row released and claimed again underneath
it; short enough that a dispatcher killed mid-enqueue has its events back within half a
minute rather than at the next deploy.
"""


@dataclasses.dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """What one pass did, for the caller's logs and for tests."""

    claimed: int = 0
    dispatched: int = 0
    deferred: int = 0
    dead_lettered: int = 0

    @property
    def drained(self) -> bool:
        """Whether this pass emptied the queue of due events.

        A full batch means there is probably more waiting, and the next pass should start at
        once rather than after the poll interval.
        """
        return self.claimed < CLAIM_BATCH


async def _record_dispatched(database: Database, event_id: UUID, job_id: UUID) -> None:
    """One transaction for both halves of the same fact: the event went out, the job is queued.

    `mark_job_queued` may report that the job had already moved on. That is an ordinary race
    -- a second push superseded this revision while its event was in flight -- and the task
    this enqueued will see the terminal state and do nothing.
    """
    async with database.transaction() as session:
        await repo.mark_outbox_dispatched(session, event_id)
        still_waiting = await repo.mark_job_queued(session, job_id)

    if not still_waiting:
        logger.info("dispatched a job that had already moved on", extra={"job_id": str(job_id)})


async def dispatch_once(database: Database, queue: JobQueue, settings: Settings) -> DispatchOutcome:
    """Claim what is due, try to enqueue each, and record the result.

    One transaction to claim, then one per event to record. Separate on purpose: the claim
    has to be visible to no one else before the enqueue begins, and an enqueue that fails
    must not roll back the claim of its siblings.
    """
    async with database.transaction() as session:
        claimed = await repo.claim_outbox_events(
            session, limit=CLAIM_BATCH, lease_seconds=CLAIM_LEASE_SECONDS
        )

    if not claimed:
        return DispatchOutcome()

    dispatched = 0
    deferred = 0
    dead_lettered = 0

    for event in claimed:
        try:
            # The job id is the queue-level key as well as the argument. One job per pull
            # request revision, whatever happens upstream of here.
            await queue.enqueue_job(PR_JOB_TASK, str(event.job_id), _job_id=str(event.job_id))
        except asyncio.CancelledError:
            # The worker is shutting down. The remaining events keep their lease and are
            # claimed again by the next process; nothing is lost, which is the whole point of
            # committing the claim separately.
            logger.info(
                "dispatch cancelled", extra={"job_id": str(event.job_id), "pending": len(claimed)}
            )
            raise
        # Every failure mode of an enqueue is the same thing here: an event that did not
        # reach the queue and must be tried again.
        except Exception as error:
            async with database.transaction() as session:
                state = await repo.mark_outbox_failed(
                    session,
                    event.event_id,
                    attempts=event.attempts,
                    error=f"{type(error).__name__}: {error}",
                    max_attempts=settings.outbox_max_attempts,
                    backoff_cap_seconds=settings.outbox_backoff_cap_seconds,
                )
            if state is OutboxState.DEAD_LETTER:
                dead_lettered += 1
                # Nothing retries this again. It is the one outcome that needs a human.
                logger.error(
                    "outbox event dead-lettered",
                    extra={
                        "job_id": str(event.job_id),
                        "attempts": event.attempts + 1,
                        "error": type(error).__name__,
                    },
                )
            else:
                deferred += 1
                logger.warning(
                    "dispatch deferred",
                    extra={
                        "job_id": str(event.job_id),
                        "attempts": event.attempts + 1,
                        "error": type(error).__name__,
                    },
                )
        else:
            await _record_dispatched(database, event.event_id, event.job_id)
            dispatched += 1
            logger.info("job dispatched", extra={"job_id": str(event.job_id)})

    return DispatchOutcome(
        claimed=len(claimed),
        dispatched=dispatched,
        deferred=deferred,
        dead_lettered=dead_lettered,
    )


async def run_dispatcher(
    database: Database,
    queue: JobQueue,
    settings: Settings,
    draining: asyncio.Event | None = None,
) -> None:
    """Poll until cancelled, or until the process is asked to stop claiming.

    This loop must not end for any reason but cancellation. If it exits, every job committed
    from then on sits in the outbox and nothing ever runs it, while the API goes on answering
    `202` -- a silent, total outage that looks healthy from outside. So an unexpected error
    is logged and the next pass goes ahead.

    A pass that filled its batch does not sleep: a backlog drained at one event per poll
    interval would take minutes to clear after Redis came back.

    `draining` is set the moment the process is asked to shut down, which is well before ARQ
    calls `on_shutdown` -- it waits for the running job first. Without it this loop would go
    on marking outbox rows dispatched for a worker that is on its way out, and each one would
    sit in Redis with its row already claimed, invisible to the next pass of any worker.
    Claiming stops here; the job already running is left to finish.
    """
    logger.info(
        "dispatcher started",
        extra={"poll_interval_seconds": settings.outbox_poll_interval_seconds},
    )
    try:
        while True:
            if draining is not None and draining.is_set():
                logger.info("dispatcher stopped claiming; the worker is draining")
                return
            try:
                outcome = await dispatch_once(database, queue, settings)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Including a database outage. The events are still committed; the next pass
                # will find them.
                logger.exception("dispatch pass failed")
                outcome = DispatchOutcome()

            if outcome.drained:
                await asyncio.sleep(settings.outbox_poll_interval_seconds)
            else:
                # Yield anyway. Skipping the wait is what drains a backlog quickly, but a
                # pass that happened to do no awaiting of its own would then hold the loop
                # for as long as the backlog lasted -- starving the ARQ heartbeat and the
                # running job, which is the exact failure the no-blocking rule exists to
                # prevent. One yield per pass costs nothing and removes the possibility.
                await asyncio.sleep(0)
    except asyncio.CancelledError:
        logger.info("dispatcher stopped")
        raise
