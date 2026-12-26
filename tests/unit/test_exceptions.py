"""The failure taxonomy is a policy, so its flags are tested as a policy.

These tests exist to stop a future error class from quietly granting itself a retry or a
patch attempt it is not entitled to.
"""

import pytest

from app.core.exceptions import (
    FailureClass,
    FatalError,
    GitHubRateLimitedError,
    InfrastructureError,
    PolicyRejectionError,
    PRGuardError,
    UnsafePatchError,
)

pytestmark = pytest.mark.unit


def _all_error_classes() -> list[type[PRGuardError]]:
    """Every class below PRGuardError, however deeply nested."""
    found: list[type[PRGuardError]] = []
    stack: list[type[PRGuardError]] = [PRGuardError]
    while stack:
        for sub in stack.pop().__subclasses__():
            found.append(sub)
            stack.append(sub)
    return found


ERROR_CLASSES = _all_error_classes()


class TestFailureClass:
    @pytest.mark.parametrize(
        ("failure_class", "retryable", "consumes_attempt"),
        [
            (FailureClass.DETERMINISTIC_TEST_FAILURE, False, True),
            (FailureClass.INFRA_FAILURE, True, False),
            (FailureClass.POLICY_REJECTION, False, False),
            (FailureClass.FATAL, False, False),
        ],
    )
    def test_flags(
        self, failure_class: FailureClass, retryable: bool, consumes_attempt: bool
    ) -> None:
        assert failure_class.retryable is retryable
        assert failure_class.consumes_attempt is consumes_attempt

    def test_only_infrastructure_is_retryable(self) -> None:
        retryable = {c for c in FailureClass if c.retryable}
        assert retryable == {FailureClass.INFRA_FAILURE}

    def test_only_a_deterministic_test_failure_spends_an_attempt(self) -> None:
        spending = {c for c in FailureClass if c.consumes_attempt}
        assert spending == {FailureClass.DETERMINISTIC_TEST_FAILURE}

    def test_values_are_schema(self) -> None:
        # Persisted on pr_jobs and audit_events: renaming one is a migration.
        assert [c.value for c in FailureClass] == [
            "deterministic_test_failure",
            "infra_failure",
            "policy_rejection",
            "fatal",
        ]


class TestErrorHierarchy:
    def test_the_base_declares_no_class(self) -> None:
        # PRGuardError is never raised directly; an error without a declared class must
        # fail loudly rather than inherit a lenient default.
        with pytest.raises(AttributeError):
            _ = PRGuardError("boom").failure_class

    @pytest.mark.parametrize("error_class", ERROR_CLASSES, ids=lambda c: c.__name__)
    def test_every_error_declares_a_class(self, error_class: type[PRGuardError]) -> None:
        assert isinstance(error_class.failure_class, FailureClass)

    @pytest.mark.parametrize("error_class", ERROR_CLASSES, ids=lambda c: c.__name__)
    def test_no_error_class_spends_a_patch_attempt(self, error_class: type[PRGuardError]) -> None:
        # A failing test is an outcome carried as data into the graph, not an exception.
        # If an error class ever claims DETERMINISTIC_TEST_FAILURE, a red build would be
        # routed through the infrastructure path instead.
        assert error_class.failure_class is not FailureClass.DETERMINISTIC_TEST_FAILURE
        assert error_class.failure_class.consumes_attempt is False

    @pytest.mark.parametrize("error_class", ERROR_CLASSES, ids=lambda c: c.__name__)
    def test_retry_and_attempt_are_mutually_exclusive(
        self, error_class: type[PRGuardError]
    ) -> None:
        flags = error_class.failure_class
        assert not (flags.retryable and flags.consumes_attempt)

    def test_the_three_category_bases_cover_every_error(self) -> None:
        bases = (InfrastructureError, PolicyRejectionError, FatalError)
        uncategorised = [
            c.__name__ for c in ERROR_CLASSES if c not in bases and not issubclass(c, bases)
        ]
        assert uncategorised == []


class TestLogFields:
    def test_carries_identity_and_taxonomy(self) -> None:
        error = UnsafePatchError(
            "diff touches a denylisted path",
            job_id="job-1",
            delivery_id="delivery-1",
            context={"path": ".github/workflows/deploy.yml"},
        )
        fields = error.log_fields()
        assert fields["error"] == "UnsafePatchError"
        assert fields["failure_class"] == "policy_rejection"
        assert fields["retryable"] is False
        assert fields["consumes_attempt"] is False
        assert fields["job_id"] == "job-1"
        assert fields["delivery_id"] == "delivery-1"
        assert fields["error_message"] == "diff touches a denylisted path"
        assert fields["context"] == {"path": ".github/workflows/deploy.yml"}

    def test_fields_are_safe_as_logging_extra(self) -> None:
        # `logging` raises if `extra` carries a reserved record key, so the obvious usage
        # -- logger.error(msg, extra=error.log_fields()) -- must not crash.
        reserved = {"message", "asctime", "name", "levelname", "args", "exc_info"}
        fields = UnsafePatchError("x", job_id="j").log_fields()
        assert reserved.isdisjoint(fields)

    def test_omits_absent_identity(self) -> None:
        fields = UnsafePatchError("no identity yet").log_fields()
        assert "job_id" not in fields
        assert "delivery_id" not in fields
        assert "context" not in fields

    def test_context_cannot_overwrite_taxonomy_fields(self) -> None:
        # Context is nested, so a caller-supplied key cannot rewrite the verdict.
        error = UnsafePatchError("x", context={"failure_class": "fatal", "retryable": True})
        fields = error.log_fields()
        assert fields["failure_class"] == "policy_rejection"
        assert fields["retryable"] is False

    def test_infrastructure_errors_carry_a_retry_hint(self) -> None:
        error = GitHubRateLimitedError("secondary rate limit", retry_after_seconds=42.5)
        assert error.retryable is True
        assert error.log_fields()["retry_after_seconds"] == 42.5

    def test_retry_hint_is_optional(self) -> None:
        assert "retry_after_seconds" not in GitHubRateLimitedError("no hint").log_fields()

    def test_message_survives_str(self) -> None:
        assert str(UnsafePatchError("oversized diff")) == "oversized diff"
