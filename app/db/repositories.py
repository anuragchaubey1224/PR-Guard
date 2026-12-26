"""Typed persistence operations and transactions.

Boundary: all SQL and every persistence invariant, kept out of routes, worker and graph
nodes. Provides atomic job-plus-outbox creation, delivery-id lookup, guarded job state
transitions that raise on an illegal move, supersession of open jobs for a pull request,
audit append, and outbox claim and dispatch marking using SELECT ... FOR UPDATE SKIP
LOCKED with per-event backoff.

**Nothing here commits.** Every function takes a session and participates in whatever
transaction the caller opened, which is what makes `create_job_with_outbox` atomic: the job
row and its outbox row are written in one unit of work, so a failure to insert the event
takes the job with it and the webhook is free to be redelivered. A repository that committed
on its own behalf would silently break that guarantee.

Time comes from the database (`now()`), not from the process, so lease and backoff
comparisons stay consistent if the host clock drifts.

Every bulk statement sets `synchronize_session=False`. These statements run over rows the
session does not hold, and they assign `now()`, which the ORM cannot evaluate in Python; left
to synchronize, it expires those attributes instead, and in async code the next attribute read
becomes blocking I/O from a context that cannot await it. Writes here are therefore
write-through: an entity loaded before one of these calls is stale, and a function that must
return fresh state re-reads it with `populate_existing=True`.
"""

import dataclasses
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

from sqlalchemy import Interval, delete, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import (
    ALLOWED_JOB_TRANSITIONS,
    TERMINAL_JOB_STATES,
    AgentRole,
    JobState,
    OutboxState,
    PublicationState,
    ReportVerdict,
    SandboxPhase,
    SkipReason,
)
from app.core.exceptions import (
    BudgetExhaustedError,
    DatabaseUnavailableError,
    FailureClass,
    IllegalStateTransitionError,
)
from app.core.redaction import Redactor
from app.db.models import (
    AgentRun,
    AuditEvent,
    OutboxEvent,
    PatchAttempt,
    PRJob,
    PRReport,
    SandboxRun,
    WorkerHeartbeat,
)

OUTBOX_BACKOFF_BASE_SECONDS: Final = 1.0
"""First retry delay. The cap is configurable; this is the shape of the curve."""

_MAX_BACKOFF_DOUBLINGS: Final = 32
"""Bounds the exponent so a long-dead event cannot ask for 2**attempts seconds."""


@dataclasses.dataclass(frozen=True, slots=True)
class NewJob:
    """The delivery facts a job row is built from, as parsed from a webhook."""

    delivery_id: str
    event: str
    action: str
    repository_full_name: str
    repository_id: int
    pr_number: int
    head_sha: str
    base_sha: str
    head_repository_id: int | None = None
    is_fork: bool = False
    is_draft: bool = False
    author_login: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class JobCreation:
    """A created job, or the one that already owned this delivery id.

    `created` is False for a redelivery, which the caller answers without queueing work.
    """

    job: PRJob
    created: bool


@dataclasses.dataclass(frozen=True, slots=True)
class ClaimedEvent:
    """One outbox event leased to this dispatcher."""

    event_id: UUID
    job_id: UUID
    attempts: int


def _interval(span: timedelta) -> object:
    """A bound INTERVAL, so arithmetic happens in the database's clock."""
    return literal(span, Interval)


def backoff_seconds(
    attempts: int, *, cap: float, base: float = OUTBOX_BACKOFF_BASE_SECONDS
) -> float:
    """Exponential backoff for an event that has been attempted `attempts` times.

    Deliberately without jitter: jitter exists to spread a herd of independent clients, and
    the outbox is drained by one dispatcher per process on a single host. Determinism is
    worth more here, because it is testable.
    """
    if attempts < 1:
        return base
    return min(cap, base * 2 ** min(attempts - 1, _MAX_BACKOFF_DOUBLINGS))


def _job_values(new_job: NewJob) -> dict[str, object]:
    return {
        "delivery_id": new_job.delivery_id,
        "event": new_job.event,
        "action": new_job.action,
        "repository_full_name": new_job.repository_full_name,
        "repository_id": new_job.repository_id,
        "pr_number": new_job.pr_number,
        "head_sha": new_job.head_sha,
        "base_sha": new_job.base_sha,
        "head_repository_id": new_job.head_repository_id,
        "is_fork": new_job.is_fork,
        "is_draft": new_job.is_draft,
        "author_login": new_job.author_login,
    }


async def _insert_job(
    session: AsyncSession,
    new_job: NewJob,
    *,
    state: JobState,
    skip_reason: SkipReason | None = None,
) -> UUID | None:
    """Insert a job, or return None if its delivery id is already taken.

    `ON CONFLICT DO NOTHING` rather than a look-before-insert: two deliveries of the same
    event can race, and a check followed by an insert has a window between them where both
    callers believe they are first.
    """
    values = _job_values(new_job) | {"state": state, "skip_reason": skip_reason}
    if state in TERMINAL_JOB_STATES:
        values["finished_at"] = func.now()
    statement = (
        insert(PRJob)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["delivery_id"])
        .returning(PRJob.id)
    )
    result = await session.execute(statement)
    return result.scalar_one_or_none()


async def _existing_delivery(session: AsyncSession, delivery_id: str) -> PRJob:
    job = await get_job_by_delivery_id(session, delivery_id)
    if job is None:  # pragma: no cover - the conflict proves the row is committed
        raise IllegalStateTransitionError(
            "delivery id conflicted but no job row was found",
            delivery_id=delivery_id,
        )
    return job


async def create_job_with_outbox(session: AsyncSession, new_job: NewJob) -> JobCreation:
    """Record an accepted delivery and the event that will queue it, atomically.

    Both rows are written in the caller's transaction. If the outbox insert fails, the job
    row goes with it, so there is no accepted-but-never-queued job and GitHub's redelivery
    can be treated as a fresh one.
    """
    job_id = await _insert_job(session, new_job, state=JobState.ACCEPTED)
    if job_id is None:
        return JobCreation(
            job=await _existing_delivery(session, new_job.delivery_id), created=False
        )

    await session.execute(
        insert(OutboxEvent)
        .values(job_id=job_id, state=OutboxState.PENDING, attempts=0)
        .on_conflict_do_nothing(index_elements=["job_id"])
    )
    job = await session.get(PRJob, job_id)
    assert job is not None  # noqa: S101 - just inserted in this transaction
    return JobCreation(job=job, created=True)


async def create_skipped_job(
    session: AsyncSession, new_job: NewJob, *, reason: SkipReason
) -> JobCreation:
    """Record a delivery that will never be executed, with no outbox event.

    A skipped job still gets a row, because "we saw this and chose not to spend anything on
    it" is the answer to a later question. Writing no event is what keeps it free.
    """
    state = JobState.SKIPPED_FORK if reason is SkipReason.FORK else JobState.SKIPPED_POLICY
    job_id = await _insert_job(session, new_job, state=state, skip_reason=reason)
    if job_id is None:
        return JobCreation(
            job=await _existing_delivery(session, new_job.delivery_id), created=False
        )
    job = await session.get(PRJob, job_id)
    assert job is not None  # noqa: S101 - just inserted in this transaction
    return JobCreation(job=job, created=True)


async def get_job_by_delivery_id(session: AsyncSession, delivery_id: str) -> PRJob | None:
    """The job owning a delivery id, which is the idempotency lookup."""
    result = await session.execute(select(PRJob).where(PRJob.delivery_id == delivery_id))
    return result.scalar_one_or_none()


async def get_job(session: AsyncSession, job_id: UUID) -> PRJob | None:
    return await session.get(PRJob, job_id)


async def transition_job_state(
    session: AsyncSession,
    job_id: UUID,
    *,
    expected: JobState | Sequence[JobState],
    target: JobState,
    failure_class: FailureClass | None = None,
    skip_reason: SkipReason | None = None,
    error_message: str | None = None,
    deadline_at: datetime | None = None,
) -> PRJob:
    """Move a job to `target`, but only from a state the machine allows.

    Two separate guards, because they catch different mistakes:

    * The move itself is checked against `ALLOWED_JOB_TRANSITIONS` before any SQL runs, so a
      transition the design forbids is a programming error with a clear message.
    * The UPDATE carries `WHERE state IN (expected)`, so if another process moved the job
      first, no row matches and the lost update is raised instead of overwritten.

    Timestamps are not the caller's business: entering `RUNNING` sets `started_at` and any
    terminal state sets `finished_at`, because "a finished job has a finish time" is an
    invariant rather than a decision at each call site.
    """
    expected_states = frozenset([expected] if isinstance(expected, JobState) else expected)
    if not expected_states:
        raise IllegalStateTransitionError(
            "a transition needs at least one expected state", job_id=str(job_id)
        )

    forbidden = sorted(
        state.value for state in expected_states if target not in ALLOWED_JOB_TRANSITIONS[state]
    )
    if forbidden:
        raise IllegalStateTransitionError(
            f"the state machine does not allow a move to {target.value}",
            job_id=str(job_id),
            context={"target": target.value, "from": forbidden},
        )

    values: dict[str, object] = {"state": target}
    if failure_class is not None:
        values["failure_class"] = failure_class
    if skip_reason is not None:
        values["skip_reason"] = skip_reason
    if error_message is not None:
        values["error_message"] = error_message
    if deadline_at is not None:
        values["deadline_at"] = deadline_at
    if target is JobState.RUNNING:
        values["started_at"] = func.now()
    if target in TERMINAL_JOB_STATES:
        values["finished_at"] = func.now()
    if target is JobState.SUPERSEDED:
        values["superseded_at"] = func.now()

    result = await session.execute(
        update(PRJob)
        .where(PRJob.id == job_id, PRJob.state.in_(expected_states))
        .values(**values)
        .returning(PRJob.id)
        .execution_options(synchronize_session=False)
    )
    if result.scalar_one_or_none() is None:
        await _raise_transition_conflict(session, job_id, expected_states, target)

    job = await session.get(PRJob, job_id, populate_existing=True)
    assert job is not None  # noqa: S101 - the UPDATE matched it
    return job


async def mark_job_queued(session: AsyncSession, job_id: UUID) -> bool:
    """Record that the job reached the queue, reporting whether it was still waiting to.

    `ACCEPTED -> QUEUED` happens in the same transaction as the outbox event being marked
    dispatched, because "the event is in Redis" and "the job is queued" are one fact.

    A value rather than `transition_job_state`'s exception, and that is the whole reason this
    exists. A job superseded between acceptance and dispatch is an ordinary race -- a second
    push arrived while the first event was still in flight -- and reporting it as the fatal
    error a lost update deserves would turn the normal case into an alert. The `WHERE` clause
    is the same guard either way, so nothing is weakened.
    """
    result = await session.execute(
        update(PRJob)
        .where(PRJob.id == job_id, PRJob.state == JobState.ACCEPTED)
        .values(state=JobState.QUEUED)
        .returning(PRJob.id)
        .execution_options(synchronize_session=False)
    )
    return result.scalar_one_or_none() is not None


async def _raise_transition_conflict(
    session: AsyncSession,
    job_id: UUID,
    expected: frozenset[JobState],
    target: JobState,
) -> None:
    """Explain which of the two failures happened, rather than reporting 'no rows'."""
    actual = await session.scalar(select(PRJob.state).where(PRJob.id == job_id))
    if actual is None:
        raise IllegalStateTransitionError("no such job", job_id=str(job_id))
    raise IllegalStateTransitionError(
        "the job was not in an expected state; another process moved it first",
        job_id=str(job_id),
        context={
            "target": target.value,
            "actual": actual.value,
            "expected": sorted(state.value for state in expected),
        },
    )


async def supersede_open_jobs(
    session: AsyncSession,
    *,
    repository_full_name: str,
    pr_number: int,
    keep_job_id: UUID,
) -> list[UUID]:
    """Retire this pull request's other unfinished jobs, and report which ones.

    A force-push makes earlier revisions irrelevant, and reviewing a superseded revision is
    worse than reviewing nothing: the comment would describe code that no longer exists.

    The state-machine guard is in the predicate rather than in `transition_job_state`: one
    statement retires every sibling, and `state NOT IN (terminal)` is exactly the rule that
    `SUPERSEDED` is reachable from any unfinished state and from no finished one.

    Returns ids rather than rows: this is a write-through statement, so any entity the caller
    already holds for one of these jobs is now stale and must be re-read.
    """
    result = await session.execute(
        update(PRJob)
        .where(
            PRJob.repository_full_name == repository_full_name,
            PRJob.pr_number == pr_number,
            PRJob.id != keep_job_id,
            PRJob.state.not_in(TERMINAL_JOB_STATES),
        )
        .values(state=JobState.SUPERSEDED, superseded_at=func.now(), finished_at=func.now())
        .returning(PRJob.id)
        .execution_options(synchronize_session=False)
    )
    return list(result.scalars().all())


async def record_heartbeat(
    session: AsyncSession, *, worker_name: str, dispatcher_alive: bool
) -> None:
    """Report that this worker is alive, rewriting its single row.

    An upsert rather than an insert: the question asked of a heartbeat is only ever how long
    ago the last one was, so keeping the history would grow a table nobody reads.

    Deliberately carries no "last dispatched" time. Every outbox event already records its own
    `dispatched_at`, and a column here that only the heartbeat could fill would have stayed
    null forever.
    """
    statement = insert(WorkerHeartbeat).values(
        worker_name=worker_name,
        last_seen_at=func.now(),
        dispatcher_alive=dispatcher_alive,
    )
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=["worker_name"],
            set_={"last_seen_at": func.now(), "dispatcher_alive": dispatcher_alive},
        )
    )


async def get_heartbeat(session: AsyncSession, worker_name: str) -> WorkerHeartbeat | None:
    """The last report from a named worker, for a health endpoint to judge."""
    result = await session.execute(
        select(WorkerHeartbeat).where(WorkerHeartbeat.worker_name == worker_name)
    )
    return result.scalar_one_or_none()


async def append_audit_event(
    session: AsyncSession,
    *,
    job_id: UUID,
    event_type: str,
    payload: Mapping[str, object],
    redactor: Redactor,
) -> None:
    """Append one audit record, with its payload redacted on the way in.

    The redactor is a required argument rather than an optional one: the audit table is the
    place a webhook body or a token is most likely to be written by accident, and a
    parameter that can be omitted eventually is.
    """
    await session.execute(
        insert(AuditEvent).values(
            job_id=job_id,
            event_type=event_type,
            payload=redactor.mapping(payload),
        )
    )


async def claim_outbox_events(
    session: AsyncSession, *, limit: int, lease_seconds: float
) -> list[ClaimedEvent]:
    """Lease up to `limit` due events for dispatch.

    `FOR UPDATE SKIP LOCKED` lets a second dispatcher take different rows instead of
    blocking on the same ones. The claim pushes `next_attempt_at` forward by the lease and
    commits with the caller's transaction, so the row is released before the enqueue is
    attempted: holding a database lock across a Redis call would turn a slow queue into a
    stalled database. A dispatcher that dies mid-enqueue therefore loses nothing -- the
    lease expires and the event comes back, which is why the worker must be idempotent.
    """
    due = (
        select(OutboxEvent.id)
        .where(
            OutboxEvent.state == OutboxState.PENDING,
            OutboxEvent.next_attempt_at <= func.now(),
        )
        .order_by(OutboxEvent.next_attempt_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    result = await session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id.in_(due))
        .values(
            attempts=OutboxEvent.attempts + 1,
            next_attempt_at=func.now() + _interval(timedelta(seconds=lease_seconds)),
        )
        .returning(OutboxEvent.id, OutboxEvent.job_id, OutboxEvent.attempts)
        .execution_options(synchronize_session=False)
    )
    return [
        ClaimedEvent(event_id=row.id, job_id=row.job_id, attempts=row.attempts)
        for row in result.all()
    ]


async def mark_outbox_dispatched(session: AsyncSession, event_id: UUID) -> None:
    """Record that the job reached the queue. The event is then never claimed again."""
    await session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id == event_id)
        .values(
            state=OutboxState.DISPATCHED,
            dispatched_at=func.now(),
            last_error=None,
        )
        .execution_options(synchronize_session=False)
    )


async def mark_outbox_failed(
    session: AsyncSession,
    event_id: UUID,
    *,
    attempts: int,
    error: str,
    max_attempts: int,
    backoff_cap_seconds: float,
) -> OutboxState:
    """Schedule a retry, or dead-letter the event once its attempts are spent.

    Returns the state it settled in, so the dispatcher can log and alert on the difference
    without a second query. A dead-lettered event means an accepted job that never reached
    the queue, which needs a human.
    """
    exhausted = attempts >= max_attempts
    values: dict[str, object] = {"last_error": error}
    if exhausted:
        values["state"] = OutboxState.DEAD_LETTER
    else:
        values["next_attempt_at"] = func.now() + _interval(
            timedelta(seconds=backoff_seconds(attempts, cap=backoff_cap_seconds))
        )
    await session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id == event_id)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return OutboxState.DEAD_LETTER if exhausted else OutboxState.PENDING


# ------------------------------------------------------------------- retention ---
#
# Each of these deletes one bounded batch and, like everything else here, commits nothing.
# The loop and its per-batch transactions belong to `app.db.retention`, because a janitor
# that holds one transaction over months of rows is how a 1 GB host runs out of disk to
# write its WAL to.


async def delete_expired_audit_events(
    session: AsyncSession, *, older_than_days: int, limit: int
) -> int:
    """Remove up to `limit` audit rows past their retention, oldest first."""
    doomed = (
        select(AuditEvent.id)
        .where(AuditEvent.created_at < func.now() - _interval(timedelta(days=older_than_days)))
        .order_by(AuditEvent.created_at)
        .limit(limit)
    )
    result = await session.execute(
        delete(AuditEvent)
        .where(AuditEvent.id.in_(doomed))
        .returning(AuditEvent.id)
        .execution_options(synchronize_session=False)
    )
    return len(result.all())


async def delete_expired_sandbox_runs(
    session: AsyncSession, *, older_than_days: int, limit: int
) -> int:
    """Remove up to `limit` sandbox rows past their retention, oldest first.

    These share the audit retention rather than the job's: each carries a tail of container
    output, and four containers per job at that size is the one row here that grows disk.
    """
    doomed = (
        select(SandboxRun.id)
        .where(SandboxRun.created_at < func.now() - _interval(timedelta(days=older_than_days)))
        .order_by(SandboxRun.created_at)
        .limit(limit)
    )
    result = await session.execute(
        delete(SandboxRun)
        .where(SandboxRun.id.in_(doomed))
        .returning(SandboxRun.id)
        .execution_options(synchronize_session=False)
    )
    return len(result.all())


async def delete_expired_jobs(session: AsyncSession, *, older_than_days: int, limit: int) -> int:
    """Remove up to `limit` finished jobs past their retention, and everything under them.

    Only finished jobs. A job still in flight after the retention window is a bug worth
    seeing, and deleting it would destroy the evidence while a worker may still be holding
    its id. Children go with it through the schema's cascades, so the report, the attempts
    and the remaining audit rows need no separate sweep.
    """
    doomed = (
        select(PRJob.id)
        .where(
            PRJob.created_at < func.now() - _interval(timedelta(days=older_than_days)),
            PRJob.state.in_(TERMINAL_JOB_STATES),
        )
        .order_by(PRJob.created_at)
        .limit(limit)
    )
    result = await session.execute(
        delete(PRJob)
        .where(PRJob.id.in_(doomed))
        .returning(PRJob.id)
        .execution_options(synchronize_session=False)
    )
    return len(result.all())


class DailyLedger:
    """A token ceiling that spans jobs, and therefore spans worker restarts.

    Kept in the database rather than in memory or Redis. In memory it resets whenever the
    worker does, which is exactly when a crash loop would otherwise burn a month's spend in
    an afternoon; in Redis it resets on a restart too, because section 4 disables persistence
    there so the control plane fits in a gigabyte. Postgres is the durable record, so this is
    the one place a daily figure can honestly live.

    Reads go through the caller's session, so a breach and the job state it belongs to commit
    or roll back together.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit

    async def spent_today(self, session: AsyncSession, now: datetime) -> int:
        """Tokens recorded for calls made since midnight UTC.

        UTC, not a local day: a boundary that moves with a host's timezone is a boundary
        nobody can reason about, and this one decides whether work stops.
        """
        start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        total = await session.scalar(
            select(
                func.coalesce(func.sum(AgentRun.prompt_tokens + AgentRun.completion_tokens), 0)
            ).where(AgentRun.created_at >= start)
        )
        return int(total or 0)

    async def check(self, session: AsyncSession, now: datetime) -> None:
        spent = await self.spent_today(session, now)
        if spent >= self._limit:
            raise BudgetExhaustedError(
                "the daily token budget is spent",
                context={"spent_today": spent, "limit": self._limit},
            )


# ------------------------------------------------------- what a run produced ---


SANDBOX_OUTPUT_TAIL: Final = 16_384
"""How much of a container's output is kept.

A tail, for audit. The full capture is bounded in code and held in memory for the agents;
persisting all of it for every run would spend disk this host does not have, and the part
worth reading afterwards is the end.
"""


async def record_sandbox_run(
    session: AsyncSession,
    *,
    job_id: UUID,
    phase: SandboxPhase,
    image: str,
    exit_code: int | None,
    timed_out: bool,
    oom_killed: bool,
    duration_ms: int,
    output: str,
    redactor: Redactor,
) -> UUID:
    """Write down that a container ran, and how it ended.

    Redacted on the way in, not on the way out. Output that reached a row unredacted has
    already been written to disk, and every later reader -- a report, a log, an operator with
    `psql` -- sees it.
    """
    run = SandboxRun(
        job_id=job_id,
        phase=phase,
        image=image,
        exit_code=exit_code,
        timed_out=timed_out,
        oom_killed=oom_killed,
        removed=True,
        duration_ms=max(0, duration_ms),
        output_tail=redactor.text(output)[-SANDBOX_OUTPUT_TAIL:] or None,
    )
    session.add(run)
    await session.flush()
    return run.id


async def record_patch_attempt(
    session: AsyncSession,
    *,
    job_id: UUID,
    attempt_number: int,
    diff: str | None,
    analysis_summary: str | None,
    verified: bool,
    rejection_reason: str | None = None,
    redactor: Redactor,
) -> UUID:
    """Write down one validated patch and what became of it.

    A row exists only for a diff that passed validation and entered a sandbox, which is
    exactly when the attempt counter moves. A refused diff leaves no row here, because it was
    never an attempt -- it is recorded as an audit event instead.
    """
    attempt = PatchAttempt(
        job_id=job_id,
        attempt_number=attempt_number,
        analysis_summary=_bounded(redactor.text(analysis_summary or ""), 4_096) or None,
        diff=_bounded(diff or "", 65_536) or None,
        verified=verified,
        rejection_reason=_bounded(redactor.text(rejection_reason or ""), 512) or None,
    )
    session.add(attempt)
    await session.flush()
    return attempt.id


async def record_agent_run(
    session: AsyncSession,
    *,
    job_id: UUID,
    role: AgentRole,
    provider: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    latency_ms: int | None,
    succeeded: bool,
    failure_class: FailureClass | None = None,
) -> UUID:
    """Write down one model call's tokens and model id.

    Tokens and the model, never a price. Providers change their prices, and a stored cost
    would quietly become wrong in a table nobody thinks to migrate.
    """
    run = AgentRun(
        job_id=job_id,
        role=role,
        provider=provider,
        model=model,
        prompt_tokens=max(0, prompt_tokens),
        completion_tokens=max(0, completion_tokens),
        latency_ms=latency_ms,
        succeeded=succeeded,
        failure_class=failure_class,
    )
    session.add(run)
    await session.flush()
    return run.id


async def upsert_report(
    session: AsyncSession,
    *,
    job_id: UUID,
    verdict: ReportVerdict,
    body: str,
    patch_verified: bool,
) -> UUID:
    """Store the comment body before it is posted.

    Before, deliberately. A crash between rendering and posting leaves a row that knows what
    it meant to say, so the next attempt republishes the same text rather than re-deriving it
    from a state the graph no longer holds.

    One row per job, so a retry updates rather than inserts: the unique constraint on
    `job_id` is what makes that true rather than hoped for.
    """
    statement = (
        insert(PRReport)
        .values(
            job_id=job_id,
            verdict=verdict,
            body=body[:65_536],
            patch_verified=patch_verified,
            publication_state=PublicationState.PENDING,
        )
        .on_conflict_do_update(
            index_elements=[PRReport.job_id],
            set_={
                "verdict": verdict,
                "body": body[:65_536],
                "patch_verified": patch_verified,
            },
        )
        .returning(PRReport.id)
    )
    identifier = await session.scalar(statement)
    if identifier is None:  # pragma: no cover -- RETURNING always yields on an upsert
        raise DatabaseUnavailableError("the report row could not be written")
    return identifier


async def recorded_comment_id(session: AsyncSession, job_id: UUID) -> int | None:
    """The comment this job posted last time, if it posted one."""
    return await session.scalar(select(PRReport.comment_id).where(PRReport.job_id == job_id))


async def record_publication(
    session: AsyncSession,
    *,
    job_id: UUID,
    comment_id: int | None,
    state: PublicationState,
    error: str | None = None,
) -> None:
    """Write down which comment carries this job's report, and whether it got there.

    The attempt count is incremented here rather than set, so a row that has been through
    three failures says three -- the number is the point, and overwriting it would lose
    exactly the signal that distinguishes a flaky minute from a broken installation.
    """
    await session.execute(
        update(PRReport)
        .where(PRReport.job_id == job_id)
        .values(
            comment_id=comment_id,
            publication_state=state,
            publication_attempts=PRReport.publication_attempts + 1,
            published_at=func.now() if state is PublicationState.PUBLISHED else None,
            last_error=(error or None) if error is None else error[:1_024],
        )
        # The session holds no PRReport for this job, and if it ever did, an in-Python sync
        # pass would read rows this statement just changed. Every bulk update here opts out
        # for the same reason, and a test asserts that none forgets.
        .execution_options(synchronize_session=False)
    )


def _bounded(text: str, limit: int) -> str:
    return text[:limit]


# ------------------------------------------------------------------ gauges ---


@dataclasses.dataclass(frozen=True, slots=True)
class QueueGauges:
    """How much work is waiting, and how long the oldest piece has waited.

    Depth alone says nothing: twenty queued jobs that arrived a second ago is a busy minute,
    and one queued job that arrived an hour ago is an outage. Age is the number that
    distinguishes them, which is why both are read in the same pass.
    """

    undispatched_events: int
    oldest_event_age_seconds: float
    queued_jobs: int
    oldest_queued_age_seconds: float
    running_jobs: int
    jobs_past_deadline: int


async def read_queue_gauges(session: AsyncSession) -> QueueGauges:
    """One pass over both queues: the outbox and the job table.

    Gauges rather than counters, so they are read on demand rather than emitted: "how deep is
    the queue" is a property of the database at this instant, and a counter in a worker that
    has just restarted would answer it with zero.

    One statement rather than six. Six would be six round trips on a connection from a pool
    of five, every time a readiness probe fired.
    """
    now = func.now()
    # Expressed as scalar subqueries, because the two tables have no join that means
    # anything: they are counted independently and reported together.
    pending_events = (
        select(func.count())
        .select_from(OutboxEvent)
        .where(OutboxEvent.state == OutboxState.PENDING)
        .scalar_subquery()
    )
    oldest_event = (
        select(func.min(OutboxEvent.created_at))
        .where(OutboxEvent.state == OutboxState.PENDING)
        .scalar_subquery()
    )
    queued = (
        select(func.count())
        .select_from(PRJob)
        .where(PRJob.state == JobState.QUEUED)
        .scalar_subquery()
    )
    oldest_queued = (
        select(func.min(PRJob.created_at)).where(PRJob.state == JobState.QUEUED).scalar_subquery()
    )
    running = (
        select(func.count())
        .select_from(PRJob)
        .where(PRJob.state == JobState.RUNNING)
        .scalar_subquery()
    )
    # A job past its deadline that is still running is the signal that something is stuck:
    # the worker that owns it should have published a partial report and stopped.
    overdue = (
        select(func.count())
        .select_from(PRJob)
        .where(PRJob.state == JobState.RUNNING, PRJob.deadline_at < now)
        .scalar_subquery()
    )

    statement = select(
        pending_events.label("undispatched_events"),
        oldest_event.label("oldest_event"),
        queued.label("queued_jobs"),
        oldest_queued.label("oldest_queued"),
        running.label("running_jobs"),
        overdue.label("jobs_past_deadline"),
        now.label("server_now"),
    )
    row = (await session.execute(statement)).one()

    return QueueGauges(
        undispatched_events=int(row.undispatched_events),
        oldest_event_age_seconds=_age(row.oldest_event, row.server_now),
        queued_jobs=int(row.queued_jobs),
        oldest_queued_age_seconds=_age(row.oldest_queued, row.server_now),
        running_jobs=int(row.running_jobs),
        jobs_past_deadline=int(row.jobs_past_deadline),
    )


def _age(created: datetime | None, server_now: datetime) -> float:
    """Seconds between two instants the server reported, or zero when there is nothing.

    Both clocks are the database's. Comparing a database timestamp against the worker's
    `datetime.now()` is how a few seconds of clock drift becomes a queue that appears to
    contain work from the future.
    """
    if created is None:
        return 0.0
    return max(0.0, (server_now - created).total_seconds())
