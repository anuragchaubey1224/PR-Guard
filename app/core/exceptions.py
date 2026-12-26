"""The PRGuard error taxonomy.

Boundary: distinguishes the four failure classes that drive every retry decision --
a deterministic test failure, an infrastructure failure, a policy rejection and a fatal
error -- and carries the `retryable` and `consumes_attempt` flags with the error itself.

Only a deterministic pytest failure may consume one of the three patch attempts;
infrastructure failures use a separate bounded counter and are never shown to the agents
as a code failure.

Two rules shape this module:

* The flags are derived from :class:`FailureClass`, never stored per exception, so no error
  can claim a combination the taxonomy forbids.
* ``DETERMINISTIC_TEST_FAILURE`` deliberately has **no** exception class. A failing test is
  an expected outcome that travels as data into the agent graph, not an error that
  propagates. Raising for it would spend an infrastructure retry on an ordinary red build.

Transport concerns stay out of this module: mapping an error to an HTTP status is the
API layer's job, not the taxonomy's.
"""

from collections.abc import Mapping
from enum import StrEnum, unique
from typing import ClassVar


@unique
class FailureClass(StrEnum):
    """How a failure must be treated.

    These values are persisted on `pr_jobs` and `audit_events`, so they are part of the
    schema: renaming one is a migration, not a refactor.
    """

    DETERMINISTIC_TEST_FAILURE = "deterministic_test_failure"
    INFRA_FAILURE = "infra_failure"
    POLICY_REJECTION = "policy_rejection"
    FATAL = "fatal"

    @property
    def retryable(self) -> bool:
        """Whether the identical work may be attempted again unchanged."""
        return self is FailureClass.INFRA_FAILURE

    @property
    def consumes_attempt(self) -> bool:
        """Whether this failure spends one of the three patch-verification attempts."""
        return self is FailureClass.DETERMINISTIC_TEST_FAILURE


class PRGuardError(Exception):
    """Base for every PRGuard error.

    Never raised directly: `failure_class` is intentionally left unset here so that an
    error without a declared class fails loudly instead of defaulting to a lenient policy.
    """

    failure_class: ClassVar[FailureClass]

    def __init__(
        self,
        message: str,
        *,
        job_id: str | None = None,
        delivery_id: str | None = None,
        context: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.job_id = job_id
        self.delivery_id = delivery_id
        self.context: Mapping[str, object] = dict(context or {})

    @property
    def retryable(self) -> bool:
        """Whether a bounded infrastructure retry may repeat this work."""
        return self.failure_class.retryable

    @property
    def consumes_attempt(self) -> bool:
        """Whether this error spends a patch attempt. False for every error class."""
        return self.failure_class.consumes_attempt

    def log_fields(self) -> dict[str, object]:
        """Structured fields for one log record.

        `context` is nested rather than flattened so a caller-supplied key cannot
        overwrite the taxonomy's own fields. It must never carry a credential: redaction
        is a safety net, not a licence.

        The message is published as `error_message`, not `message`: these fields are meant
        to be passed straight to `logging` as `extra=`, and the logging module refuses to
        let `extra` overwrite a record's own `message`.
        """
        fields: dict[str, object] = {
            "error": type(self).__name__,
            "failure_class": self.failure_class.value,
            "retryable": self.retryable,
            "consumes_attempt": self.consumes_attempt,
            "error_message": self.message,
        }
        if self.job_id is not None:
            fields["job_id"] = self.job_id
        if self.delivery_id is not None:
            fields["delivery_id"] = self.delivery_id
        if self.context:
            fields["context"] = dict(self.context)
        return fields


# --------------------------------------------------------------------------- infra ---


class InfrastructureError(PRGuardError):
    """Something PRGuard depends on misbehaved. Bounded retry, no patch attempt spent."""

    failure_class: ClassVar[FailureClass] = FailureClass.INFRA_FAILURE

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: float | None = None,
        job_id: str | None = None,
        delivery_id: str | None = None,
        context: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message, job_id=job_id, delivery_id=delivery_id, context=context)
        self.retry_after_seconds = retry_after_seconds

    def log_fields(self) -> dict[str, object]:
        fields = super().log_fields()
        if self.retry_after_seconds is not None:
            fields["retry_after_seconds"] = self.retry_after_seconds
        return fields


class DatabaseUnavailableError(InfrastructureError):
    """PostgreSQL could not be reached or a transaction failed for a transient reason."""


class QueueUnavailableError(InfrastructureError):
    """Redis could not be reached. Committed outbox events stay pending and are retried."""


class DockerUnavailableError(InfrastructureError):
    """The Docker Engine could not be reached or refused a container operation."""


class SandboxExecutionError(InfrastructureError):
    """A sandbox failed for a runtime reason rather than because the tests failed."""


class SandboxTimeoutError(InfrastructureError):
    """A sandbox exceeded its wall-clock limit and was killed."""


class SandboxOutOfMemoryError(InfrastructureError):
    """A sandbox was OOM-killed at its memory cap. Reported, never fixed by raising it."""


class SourceFetchError(InfrastructureError):
    """Fetching the exact head SHA failed for a transient reason."""


class DependencyMaterializationError(InfrastructureError):
    """The wheel download or the offline install failed for an infrastructure reason."""


class GitHubUnavailableError(InfrastructureError):
    """GitHub returned a server error or the request could not be completed."""


class GitHubRateLimitedError(InfrastructureError):
    """GitHub rate-limited the request; `retry_after_seconds` carries its hint."""


class LLMUnavailableError(InfrastructureError):
    """The model provider failed transiently. Never a test failure."""


class LLMRateLimitedError(InfrastructureError):
    """The model provider rate-limited the request; retry within the bounded policy."""


# -------------------------------------------------------------------------- policy ---


class PolicyRejectionError(PRGuardError):
    """A configured limit or rule refuses this work.

    Terminal and honestly reported: no retry, and no patch attempt spent. A budget or
    deadline breach belongs here too -- it is a limit refusing the work, and repeating it
    unchanged would breach the same limit again.
    """

    failure_class: ClassVar[FailureClass] = FailureClass.POLICY_REJECTION


class InvalidSignatureError(PolicyRejectionError):
    """`X-Hub-Signature-256` was missing, malformed, or did not match the raw body."""


class MalformedPayloadError(PolicyRejectionError):
    """The delivery was authentic but its payload did not match the expected shape."""


class PayloadTooLargeError(PolicyRejectionError):
    """The request body exceeded the configured ingestion cap."""


class UnsupportedEventError(PolicyRejectionError):
    """The event or action is outside the handled set and is acknowledged, not processed."""


class RepositoryTooLargeError(PolicyRejectionError):
    """The checkout exceeded the configured size or file-count cap."""


class PullRequestTooLargeError(PolicyRejectionError):
    """The pull request changes more files, hunks or bytes than the review caps allow.

    Separate from `RepositoryTooLargeError`, which is about a checkout too big to fetch. A
    small repository can hold a pull request nobody should hand to a model, and a huge
    repository can hold a two-line change that is perfectly reviewable.
    """


class RevisionUnavailableError(PolicyRejectionError):
    """The commit to review is no longer on the remote, usually after a force-push.

    Placed with the policy rejections rather than the infrastructure failures after some
    thought. Nothing is broken and nothing is misconfigured, so it is neither fatal nor
    retryable: a commit that is gone stays gone, and classing it as infrastructure would
    spend every retry proving that. What this class means operationally -- terminal, honestly
    reported, no work spent -- is exactly right, even though no configured limit refused it.
    """


class UnsupportedEcosystemError(PolicyRejectionError):
    """The repository is not a Python/pytest project as scoped for this version."""


class UnsupportedRequirementError(PolicyRejectionError):
    """A requirement names a VCS, URL, local path or editable install, which is refused."""


class WheelUnavailableError(PolicyRejectionError):
    """A dependency publishes no wheel, so it cannot be installed offline."""


class UnsafePatchError(PolicyRejectionError):
    """A generated diff failed validation and was discarded without being applied."""


class BudgetExhaustedError(PolicyRejectionError):
    """A per-job or daily token, call or spend ceiling was reached."""


class DeadlineExceededError(PolicyRejectionError):
    """The global per-job wall clock ran out; publish a labelled partial report."""


# --------------------------------------------------------------------------- fatal ---


class FatalError(PRGuardError):
    """PRGuard itself is misconfigured or unauthorised. Terminal, and worth an alert."""

    failure_class: ClassVar[FailureClass] = FailureClass.FATAL


class ConfigurationError(FatalError):
    """Settings are missing or contradictory; the process must not continue."""


class AuthenticationError(FatalError):
    """Credentials were rejected. Retrying with the same credentials cannot succeed."""


class IllegalStateTransitionError(FatalError):
    """A job was asked to move somewhere its state machine does not allow.

    Fatal rather than a policy rejection: nothing about the pull request caused it. Either
    the code attempted a move that is not in `ALLOWED_JOB_TRANSITIONS`, or another process
    had already moved the job, which means a lost update. Both are bugs, and both are worth
    failing loudly over.
    """
