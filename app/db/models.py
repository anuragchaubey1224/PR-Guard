"""SQLAlchemy models, constraints and indexes.

Boundary: schema definition. PostgreSQL is the source of truth for accepted work, so the
invariants live here as constraints rather than as application care:

* `delivery_id` is unique and is the only uniqueness constraint; it is the idempotency key.
* `(repository_full_name, pr_number, head_sha)` is a non-unique index: a force-push can
  resend a SHA, two pull requests can share one, and a failed job must stay re-runnable.
* Overlapping work for one pull request is suppressed by superseding earlier non-terminal
  jobs, not by a constraint.

Tables: pr_jobs, outbox_events, patch_attempts, sandbox_runs, agent_runs, audit_events,
pr_reports. Text columns are bounded because disk is a budget on the target host.
"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.core.enums import (
    MAX_PATCH_ATTEMPTS,
    AgentRole,
    JobState,
    OutboxState,
    PublicationState,
    ReportVerdict,
    SandboxPhase,
    SkipReason,
)
from app.core.exceptions import FailureClass

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
"""Deterministic constraint names.

Without this, PostgreSQL invents names for unnamed constraints and a migration cannot drop
what it cannot name, which makes `downgrade` unreliable.
"""

SHA_LENGTH = 40
"""A git object id in hex. Checked in the database so a truncated SHA cannot be stored."""


def _checked_enum(enum_type: type[StrEnum], name: str) -> Enum:
    """A checked VARCHAR rather than a native PostgreSQL enum.

    A native enum needs `ALTER TYPE` to gain a value and is awkward to rename, which turns
    an ordinary schema change into a careful one. A checked string keeps the same guarantee
    with plain DDL.

    Two defaults have to be overridden for that claim to be true. `create_constraint` is
    False in SQLAlchemy 2.x, so a non-native enum would otherwise be a plain VARCHAR with no
    database-side guarantee at all. And by default SQLAlchemy stores enum *names*, while the
    values are what the rest of the system documents, logs and persists.
    """
    return Enum(
        enum_type,
        native_enum=False,
        create_constraint=True,
        validate_strings=True,
        name=name,
        values_callable=lambda enum: [member.value for member in enum],
    )


class Base(DeclarativeBase):
    """Declarative base carrying the naming convention."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _primary_key() -> Mapped[UUID]:
    """A UUID generated in Python, so a caller knows the id before the row is flushed."""
    return mapped_column(Uuid, primary_key=True, default=uuid4)


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PRJob(Base):
    """One accepted webhook delivery and everything known about its run."""

    __tablename__ = "pr_jobs"

    id: Mapped[UUID] = _primary_key()

    # ---- identity of the delivery -------------------------------------------------
    delivery_id: Mapped[str] = mapped_column(String(64), nullable=False)
    event: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)

    # ---- identity of the pull request ---------------------------------------------
    repository_full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # GitHub's numeric id survives a rename, which the full name does not.
    repository_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(String(SHA_LENGTH), nullable=False)
    base_sha: Mapped[str] = mapped_column(String(SHA_LENGTH), nullable=False)
    head_repository_id: Mapped[int | None] = mapped_column(BigInteger)
    is_fork: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_draft: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    author_login: Mapped[str | None] = mapped_column(String(255))

    # ---- lifecycle ------------------------------------------------------------------
    state: Mapped[JobState] = mapped_column(
        _checked_enum(JobState, "job_state"), nullable=False, default=JobState.ACCEPTED
    )
    failure_class: Mapped[FailureClass | None] = mapped_column(
        _checked_enum(FailureClass, "failure_class")
    )
    skip_reason: Mapped[SkipReason | None] = mapped_column(_checked_enum(SkipReason, "skip_reason"))
    error_message: Mapped[str | None] = mapped_column(String(1024))

    # Separate counters: an infrastructure failure must never be spent as a code-fix attempt.
    patch_attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    infra_retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # ---- timing ----------------------------------------------------------------------
    # Set when the worker starts, so a run that outlives its budget can publish an honest
    # partial report instead of being killed mid-flight.
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when a newer delivery for the same pull request arrives; checked again before
    # publishing so a stale revision is never reported on.
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    outbox_event: Mapped["OutboxEvent"] = relationship(
        back_populates="job", cascade="all, delete-orphan", lazy="raise", uselist=False
    )
    patch_attempts: Mapped[list["PatchAttempt"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", lazy="raise"
    )
    sandbox_runs: Mapped[list["SandboxRun"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", lazy="raise"
    )
    agent_runs: Mapped[list["AgentRun"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", lazy="raise"
    )
    audit_events: Mapped[list["AuditEvent"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", lazy="raise"
    )
    report: Mapped["PRReport | None"] = relationship(
        back_populates="job", cascade="all, delete-orphan", lazy="raise", uselist=False
    )

    __table_args__ = (
        # The delivery id is the idempotency key, and the only uniqueness in the schema.
        UniqueConstraint("delivery_id"),
        # Deliberately not unique: a force-push resends a SHA, two pull requests can share
        # one, and a failed job must stay re-runnable. Its leading columns also serve the
        # supersede lookup for a pull request.
        Index(
            "ix_pr_jobs_repository_full_name_pr_number_head_sha",
            "repository_full_name",
            "pr_number",
            "head_sha",
        ),
        Index("ix_pr_jobs_created_at", "created_at"),
        CheckConstraint(f"length(head_sha) = {SHA_LENGTH}", name="head_sha_length"),
        CheckConstraint(f"length(base_sha) = {SHA_LENGTH}", name="base_sha_length"),
        CheckConstraint(
            f"patch_attempt_count >= 0 AND patch_attempt_count <= {MAX_PATCH_ATTEMPTS}",
            name="patch_attempt_count_range",
        ),
        CheckConstraint("infra_retry_count >= 0", name="infra_retry_count_non_negative"),
    )


class OutboxEvent(Base):
    """The transactional outbox row committed with its job.

    Redis is a dispatch queue, not a durable record: a job that was committed but never
    enqueued is recovered from here.
    """

    __tablename__ = "outbox_events"

    id: Mapped[UUID] = _primary_key()
    job_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("pr_jobs.id", ondelete="CASCADE"), nullable=False
    )
    state: Mapped[OutboxState] = mapped_column(
        _checked_enum(OutboxState, "outbox_state"), nullable=False, default=OutboxState.PENDING
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(1024))
    created_at: Mapped[datetime] = _created_at()

    job: Mapped[PRJob] = relationship(back_populates="outbox_event", lazy="raise")

    __table_args__ = (
        # One event per job: the webhook creates exactly one, and a second would mean a
        # duplicate enqueue rather than recovery.
        UniqueConstraint("job_id"),
        # The dispatcher's claim query: pending rows whose backoff has elapsed.
        Index("ix_outbox_events_state_next_attempt_at", "state", "next_attempt_at"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
    )


class PatchAttempt(Base):
    """One validated patch submitted for verification.

    A row exists only once a diff passed validation and entered a fresh sandbox, which is
    exactly when the attempt counter moves.
    """

    __tablename__ = "patch_attempts"

    id: Mapped[UUID] = _primary_key()
    job_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("pr_jobs.id", ondelete="CASCADE"), nullable=False
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    analysis_summary: Mapped[str | None] = mapped_column(String(4096))
    # Bounded by the configured diff byte cap; a larger diff is rejected before it is stored.
    diff: Mapped[str | None] = mapped_column(String(65536))
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    rejection_reason: Mapped[str | None] = mapped_column(String(512))
    created_at: Mapped[datetime] = _created_at()

    job: Mapped[PRJob] = relationship(back_populates="patch_attempts", lazy="raise")

    __table_args__ = (
        UniqueConstraint("job_id", "attempt_number"),
        CheckConstraint(
            f"attempt_number >= 1 AND attempt_number <= {MAX_PATCH_ATTEMPTS}",
            name="attempt_number_range",
        ),
    )


class SandboxRun(Base):
    """One container execution, for metrics and for proving cleanup happened."""

    __tablename__ = "sandbox_runs"

    id: Mapped[UUID] = _primary_key()
    job_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("pr_jobs.id", ondelete="CASCADE"), nullable=False
    )
    phase: Mapped[SandboxPhase] = mapped_column(
        _checked_enum(SandboxPhase, "sandbox_phase"), nullable=False
    )
    image: Mapped[str] = mapped_column(String(255), nullable=False)
    container_id: Mapped[str | None] = mapped_column(String(64))
    exit_code: Mapped[int | None] = mapped_column(Integer)
    timed_out: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    oom_killed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    removed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    # A tail for audit only. The full captured output is bounded in code and held in memory
    # for the agents; persisting all of it would spend disk that the host does not have.
    output_tail: Mapped[str | None] = mapped_column(String(16384))
    created_at: Mapped[datetime] = _created_at()

    job: Mapped[PRJob] = relationship(back_populates="sandbox_runs", lazy="raise")

    __table_args__ = (
        Index("ix_sandbox_runs_job_id_phase", "job_id", "phase"),
        Index("ix_sandbox_runs_created_at", "created_at"),
        CheckConstraint("duration_ms IS NULL OR duration_ms >= 0", name="duration_non_negative"),
    )


class AgentRun(Base):
    """One model call. Tokens and model id are stored; cost is computed when read, because
    provider prices change and a stored number would quietly become wrong."""

    __tablename__ = "agent_runs"

    id: Mapped[UUID] = _primary_key()
    job_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("pr_jobs.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[AgentRole] = mapped_column(_checked_enum(AgentRole, "agent_role"), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    succeeded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    failure_class: Mapped[FailureClass | None] = mapped_column(
        _checked_enum(FailureClass, "failure_class")
    )
    created_at: Mapped[datetime] = _created_at()

    job: Mapped[PRJob] = relationship(back_populates="agent_runs", lazy="raise")

    __table_args__ = (
        Index("ix_agent_runs_job_id_role", "job_id", "role"),
        Index("ix_agent_runs_created_at", "created_at"),
        CheckConstraint(
            "prompt_tokens >= 0 AND completion_tokens >= 0", name="token_counts_non_negative"
        ),
    )


class AuditEvent(Base):
    """An append-only record of what happened, used to reconstruct a run after the fact."""

    __tablename__ = "audit_events"

    id: Mapped[UUID] = _primary_key()
    job_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("pr_jobs.id", ondelete="CASCADE"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    # Redacted and size-bounded by the writer; never a raw payload or a credential.
    payload: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()

    job: Mapped[PRJob] = relationship(back_populates="audit_events", lazy="raise")

    __table_args__ = (
        Index("ix_audit_events_job_id_created_at", "job_id", "created_at"),
        Index("ix_audit_events_created_at", "created_at"),
    )


class WorkerHeartbeat(Base):
    """When a worker process last reported, and whether its dispatcher was still running.

    In PostgreSQL rather than Redis on purpose. Readiness on the API verifies PostgreSQL
    only, and a liveness signal kept in Redis could not be read during the outage it most
    needs to be read in -- the one where the dispatcher has stopped draining the outbox.

    One row per worker name, rewritten in place. The history of a heartbeat is noise; the only
    question anyone asks of it is how long ago the last one was.
    """

    __tablename__ = "worker_heartbeats"

    id: Mapped[UUID] = _primary_key()
    worker_name: Mapped[str] = mapped_column(String(64), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # False while the task is being restarted or has died, which is the condition that stops
    # committed work from ever reaching the queue.
    dispatcher_alive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    __table_args__ = (UniqueConstraint("worker_name"),)


class PRReport(Base):
    """The published comment and its publication state.

    One report per job, located on GitHub by marker and bot authorship so a retry updates
    the existing comment instead of posting a second one.
    """

    __tablename__ = "pr_reports"

    id: Mapped[UUID] = _primary_key()
    job_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("pr_jobs.id", ondelete="CASCADE"), nullable=False
    )
    verdict: Mapped[ReportVerdict] = mapped_column(
        _checked_enum(ReportVerdict, "report_verdict"), nullable=False
    )
    # GitHub refuses a comment body over 65536 characters; the configured cap is lower.
    body: Mapped[str] = mapped_column(String(65536), nullable=False)
    patch_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    comment_id: Mapped[int | None] = mapped_column(BigInteger)
    publication_state: Mapped[PublicationState] = mapped_column(
        _checked_enum(PublicationState, "publication_state"),
        nullable=False,
        default=PublicationState.PENDING,
    )
    publication_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(1024))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    job: Mapped[PRJob] = relationship(back_populates="report", lazy="raise")

    __table_args__ = (
        UniqueConstraint("job_id"),
        Index("ix_pr_reports_created_at", "created_at"),
        CheckConstraint("publication_attempts >= 0", name="publication_attempts_non_negative"),
    )
