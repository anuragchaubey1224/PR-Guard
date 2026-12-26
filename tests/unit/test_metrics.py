"""What is measured, and that every promised measurement is actually taken.

Two kinds of test. The first is about the mechanism: a counter emits one record with a known
shape, a timer measures the block including the paths that raise. The second is the one worth
having -- it reads the application's own source and asserts that every metric named in
`Metric` is emitted somewhere, and that every metric the design promises is named.

A metric that exists only as an enum member is worse than one that does not exist: it appears
on a dashboard as a flat line, and a flat line reads as "this never happens".
"""

import logging
import re

import pytest

from app.core.metrics import (
    METRIC_FIELD,
    UNIT_FIELD,
    VALUE_FIELD,
    Metric,
    Stopwatch,
    count,
    observe,
)
from tests.conftest import PROJECT_ROOT

pytestmark = pytest.mark.unit

SOURCE = PROJECT_ROOT / "app"


def application_source() -> str:
    """Every line of the application, except the metrics module itself.

    Excluded because that module names every member in its own definition, which would make
    the "is it emitted" test pass for all of them trivially.
    """
    return "\n".join(
        path.read_text() for path in sorted(SOURCE.rglob("*.py")) if path.name != "metrics.py"
    )


class TestACounterEmitsOneRecord:
    def test_the_record_carries_the_name_the_value_and_the_unit(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="prguard.metrics"):
            count(Metric.WEBHOOK_ACCEPTED, event="pull_request")

        assert len(caplog.records) == 1
        record = caplog.records[0]
        assert getattr(record, METRIC_FIELD) == "webhook.accepted"
        assert getattr(record, VALUE_FIELD) == 1
        assert getattr(record, UNIT_FIELD) == "count"
        assert record.event == "pull_request"  # type: ignore[attr-defined]

    def test_it_is_emitted_at_info(self, caplog: pytest.LogCaptureFixture) -> None:
        """A counter at DEBUG is a counter that is off in production, which is the only place
        it would have mattered."""
        with caplog.at_level(logging.DEBUG, logger="prguard.metrics"):
            count(Metric.JOB_ENQUEUED)

        assert caplog.records[0].levelno == logging.INFO

    def test_a_count_can_be_more_than_one(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO, logger="prguard.metrics"):
            count(Metric.JOB_SUPERSEDED, 3)

        assert getattr(caplog.records[0], VALUE_FIELD) == 3


class TestAMeasurementCarriesItsUnit:
    def test_seconds_are_rounded_rather_than_reported_to_the_nanosecond(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="prguard.metrics"):
            observe(Metric.SANDBOX_DURATION, 1.23456789)

        assert getattr(caplog.records[0], VALUE_FIELD) == 1.2346

    def test_a_token_count_is_not_rounded(self, caplog: pytest.LogCaptureFixture) -> None:
        """Rounding a count would be rounding an integer for no reason, and the seconds rule
        exists only to keep a float from reporting fifteen meaningless digits."""
        with caplog.at_level(logging.INFO, logger="prguard.metrics"):
            observe(Metric.LLM_TOKENS, 12_345, unit="tokens")

        assert getattr(caplog.records[0], VALUE_FIELD) == 12_345
        assert getattr(caplog.records[0], UNIT_FIELD) == "tokens"


class TestTheStopwatchMeasuresEveryExit:
    def test_it_reports_a_successful_block(self, caplog: pytest.LogCaptureFixture) -> None:
        with (
            caplog.at_level(logging.INFO, logger="prguard.metrics"),
            Stopwatch(Metric.JOB_DURATION, repository="acme/widgets") as watch,
        ):
            pass

        assert watch.elapsed >= 0
        record = caplog.records[0]
        assert getattr(record, METRIC_FIELD) == "job.duration_seconds"
        assert record.outcome == "ok"  # type: ignore[attr-defined]
        assert record.repository == "acme/widgets"  # type: ignore[attr-defined]

    def test_it_reports_a_block_that_raised(self, caplog: pytest.LogCaptureFixture) -> None:
        """A failed call's latency is the interesting one.

        A model request that times out after thirty seconds and one refused in fifty
        milliseconds are different problems, and a timer that recorded only successes would
        show neither.
        """
        with (
            caplog.at_level(logging.INFO, logger="prguard.metrics"),
            pytest.raises(RuntimeError),
            Stopwatch(Metric.LLM_LATENCY, role="analyzer"),
        ):
            raise RuntimeError("the provider hung up")

        assert len(caplog.records) == 1
        assert caplog.records[0].outcome == "error"  # type: ignore[attr-defined]

    def test_it_does_not_swallow_the_exception(self) -> None:
        with pytest.raises(ValueError, match="still raised"), Stopwatch(Metric.JOB_DURATION):
            raise ValueError("still raised")

    def test_it_uses_a_monotonic_clock(self) -> None:
        """An NTP correction mid-run would otherwise produce a negative duration, and the one
        place that shows up is a percentile nobody trusts afterwards."""
        source = (SOURCE / "core" / "metrics.py").read_text()

        assert "time.monotonic()" in source
        assert "time.time()" not in source


class TestEveryPromisedMetricExists:
    """The design's list, bound to the enum.

    From §9 of the design: webhook acceptance and rejection, queue depth and age, worker job
    duration, sandbox duration and forced removals, initial test pass/fail, retry
    distribution, patch verification pass/fail, model latency and tokens, publication
    success/failure, and resource exhaustion events.

    Depth and age are absent here on purpose: they are gauges read from the database, not
    events, and `read_queue_gauges` is what answers them.
    """

    @pytest.mark.parametrize(
        "promised",
        [
            "webhook.accepted",
            "webhook.rejected",
            "job.duration_seconds",
            "job.deadline_exceeded",
            "job.superseded",
            "job.infrastructure_retry",
            "sandbox.duration_seconds",
            "sandbox.forced_removal",
            "sandbox.out_of_memory",
            "sandbox.docker_unavailable",
            "suite.initial_passed",
            "suite.initial_failed",
            "patch.verified",
            "patch.unverified",
            "patch.attempts",
            "llm.latency_seconds",
            "llm.tokens",
            "comment.published",
            "comment.failed",
        ],
    )
    def test_the_design_names_it_and_so_does_the_code(self, promised: str) -> None:
        assert promised in {str(metric) for metric in Metric}

    def test_the_gauges_answer_depth_and_age(self) -> None:
        from app.db.repositories import QueueGauges

        fields = set(QueueGauges.__dataclass_fields__)

        assert "undispatched_events" in fields
        assert "oldest_event_age_seconds" in fields
        assert "queued_jobs" in fields
        assert "oldest_queued_age_seconds" in fields


class TestNoMetricIsDeclaredAndNeverEmitted:
    """A flat line on a dashboard reads as "this never happens".

    Which is indistinguishable from "nobody wired it up", and the second is far more likely.
    This reads the application's source and insists every member is referenced somewhere
    outside its own definition.
    """

    @pytest.mark.parametrize("metric", list(Metric), ids=lambda m: str(m))
    def test_something_emits_it(self, metric: Metric) -> None:
        reference = f"Metric.{metric.name}"

        assert reference in application_source(), f"{metric} is declared but never emitted"

    def test_every_emission_goes_through_the_two_functions(self) -> None:
        """Not `logger.info("some.metric")` by hand.

        One shape, enforced in one place: a hand-rolled record would be missing the unit, the
        value, or both, and whatever reads these would silently skip it.
        """
        for path in sorted(SOURCE.rglob("*.py")):
            for line in path.read_text().splitlines():
                if METRIC_FIELD in line and "logger." in line:
                    pytest.fail(f"{path.name} emits a metric record by hand: {line.strip()}")


class TestNothingSensitiveIsMeasured:
    def test_no_metric_name_suggests_a_payload_or_a_prompt(self) -> None:
        """The design is explicit: no raw payloads, no complete prompts. A metric field is
        the easiest place for one to end up, because a field looks like metadata."""
        for metric in Metric:
            lowered = str(metric).lower()
            assert not any(
                word in lowered
                for word in ("payload", "prompt", "body", "secret", "token_value", "header")
            ), f"{metric} names something that should not be measured"

    def test_the_token_metric_counts_rather_than_captures(self) -> None:
        """`llm.tokens` is a count. A metric carrying prompt text would pass every other test
        in this file."""
        emission = re.search(
            r"observe\(\s*Metric\.LLM_TOKENS,\s*([^,]+),",
            (SOURCE / "agent/llm_client.py").read_text(),
        )

        assert emission is not None
        assert "usage" in emission.group(1)
        assert "text" not in emission.group(1)
