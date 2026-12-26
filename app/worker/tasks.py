"""ARQ job entry points and run orchestration.

Boundary: queue adapter to business flow. Loads the persisted job, refuses to re-run terminal
or superseded work, and drives checkout, dependency materialization, the initial test run,
the agent graph, report formatting and publication, recording each transition.

Every job carries a global wall-clock deadline: on breach it publishes an honest partial
report instead of being killed mid-run and retried. Blocking Docker and git work never runs
on the event loop.

This is the walking skeleton. It takes a dispatched job as far as a terminal state and logs
the pull request it was handed, so the whole path from a signed webhook to a worker can be
seen end to end before any of the expensive parts exist. The phases that follow replace the
middle; the guards at the top of `run_pr_job` are not scaffolding and stay.
"""

import dataclasses
import logging
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

from app.core.enums import JobState
from app.core.logging import log_context
from app.core.redaction import Redactor
from app.db import repositories as repo
from app.db.session import Database
from app.worker.arq_worker import WorkerCtx, database_of, redactor_of, settings_of

logger = logging.getLogger(__name__)

OUTCOME_COMPLETED: Final = "completed"
OUTCOME_UNKNOWN_JOB: Final = "unknown job"
OUTCOME_ALREADY_FINISHED: Final = "already finished"
"""What the task returns.

Strings because ARQ stores the result, and a human reading the queue should be able to tell a
no-op from a run without looking anything up.
"""


@dataclasses.dataclass(frozen=True, slots=True)
class JobIdentity:
    """What the run needs from the row, copied out while the session is still open.

    A plain snapshot rather than the entity: every relationship is `lazy="raise"`, and reading
    an unloaded attribute after the transaction closes is I/O from a place that cannot await
    it.
    """

    job_id: UUID
    repository_full_name: str
    pr_number: int
    head_sha: str
    base_sha: str

    def log_fields(self) -> dict[str, object]:
        return {
            "repository": self.repository_full_name,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "base_sha": self.base_sha,
        }


async def run_pr_job(ctx: WorkerCtx, job_id: str) -> str:
    """Run one pull request review.

    The name matters: ARQ registers a function under `__name__`, and the dispatcher enqueues
    by that string. They are asserted equal in the tests, because a mismatch would leave
    events marked dispatched and nothing ever running them.

    Three guards before any work, in this order:

    * No such job. The event was dispatched for a row that is gone. Retrying cannot help, so
      this reports rather than raises -- raising would have ARQ try it again five times.
    * Already terminal. A redelivery, or a duplicate enqueue. Doing nothing is the correct
      response and is what lets the dispatcher be careless about duplicates.
    * Superseded. Terminal too, so the same guard covers it: a newer push arrived and this
      revision's review would describe code that no longer exists.
    """
    database = database_of(ctx)
    settings = settings_of(ctx)
    redactor = redactor_of(ctx)
    identifier = UUID(job_id)

    with log_context(job_id=job_id):
        async with database.transaction() as session:
            job = await repo.get_job(session, identifier)
            if job is None:
                logger.error("dispatched job no longer exists")
                return OUTCOME_UNKNOWN_JOB
            if job.state.is_terminal:
                logger.info("job already finished", extra={"state": job.state.value})
                return OUTCOME_ALREADY_FINISHED

            identity = JobIdentity(
                job_id=job.id,
                repository_full_name=job.repository_full_name,
                pr_number=job.pr_number,
                head_sha=job.head_sha,
                base_sha=job.base_sha,
            )

        # The worker's own clock, not the database's. The worker is what enforces the deadline,
        # and a budget measured against a clock the enforcer cannot read would be decorative.
        deadline = datetime.now(UTC) + timedelta(seconds=settings.job_deadline_seconds)

        async with database.transaction() as session:
            await repo.transition_job_state(
                session,
                identifier,
                expected=JobState.QUEUED,
                target=JobState.RUNNING,
                deadline_at=deadline,
            )

        logger.info(
            "run started",
            extra={**identity.log_fields(), "deadline_at": deadline.isoformat()},
        )

        await _finish_without_reviewing(database, identity, redactor)
        return OUTCOME_COMPLETED


async def _finish_without_reviewing(
    database: Database, identity: JobIdentity, redactor: Redactor
) -> None:
    """Take the job to a terminal state without doing any of the work.

    The placeholder, and the only part of this module the later phases remove. It records an
    audit event saying plainly that nothing was reviewed, so the row cannot be mistaken for a
    real result by anything reading the database later -- the state alone would claim a review
    that never happened.
    """
    async with database.transaction() as session:
        await repo.transition_job_state(
            session, identity.job_id, expected=JobState.RUNNING, target=JobState.PUBLISHING
        )
        await repo.append_audit_event(
            session,
            job_id=identity.job_id,
            event_type="skeleton_run_completed",
            payload={
                **identity.log_fields(),
                "note": "walking skeleton: no checkout, no sandbox, no review was performed",
            },
            redactor=redactor,
        )
        await repo.transition_job_state(
            session, identity.job_id, expected=JobState.PUBLISHING, target=JobState.SUCCEEDED
        )

    logger.info("run finished without reviewing", extra=identity.log_fields())
