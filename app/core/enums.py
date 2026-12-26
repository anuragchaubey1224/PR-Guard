"""Domain vocabulary shared across layers.

Boundary: enums and architectural constants only, standard library imports only. These names appear in the
database schema, in queue payloads, in log records and in reports, so they live in the
bottom layer where any other layer may use them. Keeping them here is what lets the sandbox
runner name the phase it is executing without importing the ORM.

Every value is persisted, so renaming one is a migration rather than a refactor.

`FailureClass` is not here: it belongs to the error taxonomy in `app.core.exceptions`,
where its retry and attempt flags are derived.
"""

from enum import StrEnum, unique
from typing import Final

MAX_PATCH_ATTEMPTS: Final = 3
"""The architectural ceiling on patch-verification attempts.

Not a tuning knob: the graph's attempt accounting, the configured upper bound and the
database check constraint all read this one value, and the report wording assumes it.
"""


@unique
class JobState(StrEnum):
    """The durable lifecycle of one accepted delivery.

    This is the database's state machine, distinct from the agent graph that runs inside a
    single job. Terminal states are final: a duplicate delivery must not restart one.
    """

    ACCEPTED = "accepted"
    QUEUED = "queued"
    RUNNING = "running"
    REVIEWING = "reviewing"
    REPAIRING = "repairing"
    PUBLISHING = "publishing"

    SUCCEEDED = "succeeded"
    FAILED_TESTS = "failed_tests"
    FAILED_UNVERIFIED = "failed_unverified"
    FAILED_INFRA = "failed_infra"
    SKIPPED_FORK = "skipped_fork"
    SKIPPED_POLICY = "skipped_policy"
    SUPERSEDED = "superseded"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    DEAD_LETTER = "dead_letter"

    @property
    def is_terminal(self) -> bool:
        """Whether no further transition is permitted."""
        return self in TERMINAL_JOB_STATES


TERMINAL_JOB_STATES: frozenset[JobState] = frozenset(
    {
        JobState.SUCCEEDED,
        JobState.FAILED_TESTS,
        JobState.FAILED_UNVERIFIED,
        JobState.FAILED_INFRA,
        JobState.SKIPPED_FORK,
        JobState.SKIPPED_POLICY,
        JobState.SUPERSEDED,
        JobState.DEADLINE_EXCEEDED,
        JobState.DEAD_LETTER,
    }
)
"""States from which a job never moves again."""


@unique
class SkipReason(StrEnum):
    """Why a delivery was acknowledged but never executed.

    Each costs nothing: no checkout, no container and no model spend.
    """

    FORK = "fork"
    DRAFT = "draft"
    BOT_AUTHOR = "bot_author"


@unique
class OutboxState(StrEnum):
    """Dispatch state of a committed job, owned by the in-process dispatcher."""

    PENDING = "pending"
    DISPATCHED = "dispatched"
    DEAD_LETTER = "dead_letter"


@unique
class SandboxPhase(StrEnum):
    """Which step of a run a container was created for.

    Dependency materialization is two containers, not one: the download stage has network
    and executes no package code, the install stage executes none either and has no network.
    """

    DEPENDENCY_DOWNLOAD = "dependency_download"
    DEPENDENCY_INSTALL = "dependency_install"
    INITIAL_TEST = "initial_test"
    PATCH_VERIFICATION = "patch_verification"


@unique
class AgentRole(StrEnum):
    """Which agent made a model call, for per-role token accounting."""

    ANALYZER = "analyzer"
    PATCH_GENERATOR = "patch_generator"
    VERIFIER = "verifier"
    CODE_REVIEWER = "code_reviewer"


@unique
class ReportVerdict(StrEnum):
    """What the published comment says happened.

    A report always states whether a patch was verified, so these are distinct values
    rather than a boolean plus prose.
    """

    TESTS_PASSED = "tests_passed"
    REPAIRED_AND_VERIFIED = "repaired_and_verified"
    UNVERIFIED_AFTER_ATTEMPTS = "unverified_after_attempts"
    NO_SAFE_PATCH = "no_safe_patch"
    INFRA_DEGRADED = "infra_degraded"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    SKIPPED = "skipped"


@unique
class PublicationState(StrEnum):
    """Whether the single PRGuard comment reached GitHub."""

    PENDING = "pending"
    PUBLISHED = "published"
    FAILED = "failed"
