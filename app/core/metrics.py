"""Counters and timers, emitted as structured log records.

Boundary: observability, with no dependency on anything that observes. Every metric this
system promises is a named member of `Metric` and is emitted through `count` or `observe`,
which write one JSON record each.

There is no time-series database, and that is a decision rather than an omission. §4 gives
this host 705 MB for the control plane; Prometheus and its scrape target would take a tenth
of it to answer questions about a system that processes a few dozen jobs a day. A structured
log line carries the same information, costs nothing when nobody is reading, and is already
redacted on the way out -- the formatter this writes through is the one the secrets are
registered with.

What a log line cannot do is answer "how deep is the queue right now", because that is a
property of the database rather than of anything that just happened. Those are gauges, read
on demand by `app.worker.observability`, not counted here.
"""

import logging
import time
import types
from enum import StrEnum, unique
from typing import Final, Self

logger = logging.getLogger("prguard.metrics")

METRIC_FIELD: Final = "metric"
VALUE_FIELD: Final = "value"
UNIT_FIELD: Final = "unit"


@unique
class Metric(StrEnum):
    """Every metric this system promises, named once.

    The names are the contract a dashboard is built against, so they are written here rather
    than passed as strings at each call site: a typo in a string literal is a metric that
    silently stops existing, and the one place it would show up is a graph nobody is looking
    at yet.
    """

    # The edge.
    WEBHOOK_ACCEPTED = "webhook.accepted"
    WEBHOOK_REJECTED = "webhook.rejected"

    # The queue. These five are gauges: read from the database on an interval by the
    # worker's heartbeat, because "how deep is the queue right now" is not a property of
    # anything that just happened.
    QUEUE_UNDISPATCHED = "queue.undispatched_events"
    QUEUE_OLDEST_EVENT_AGE = "queue.oldest_event_age_seconds"
    QUEUE_DEPTH = "queue.depth"
    QUEUE_OLDEST_JOB_AGE = "queue.oldest_job_age_seconds"
    JOBS_RUNNING = "queue.running_jobs"
    JOBS_STUCK_PAST_DEADLINE = "queue.stuck_past_deadline"

    JOB_ENQUEUED = "job.enqueued"
    JOB_SUPERSEDED = "job.superseded"
    JOB_DURATION = "job.duration_seconds"
    JOB_DEADLINE_EXCEEDED = "job.deadline_exceeded"
    JOB_INFRASTRUCTURE_RETRY = "job.infrastructure_retry"

    # The sandbox.
    SANDBOX_DURATION = "sandbox.duration_seconds"
    SANDBOX_FORCED_REMOVAL = "sandbox.forced_removal"
    SANDBOX_OUT_OF_MEMORY = "sandbox.out_of_memory"
    SANDBOX_TIMED_OUT = "sandbox.timed_out"
    DOCKER_UNAVAILABLE = "sandbox.docker_unavailable"

    # The suite and the repair loop.
    INITIAL_TEST_PASSED = "suite.initial_passed"
    INITIAL_TEST_FAILED = "suite.initial_failed"
    PATCH_PROPOSED = "patch.proposed"
    PATCH_REFUSED = "patch.refused"
    PATCH_VERIFIED = "patch.verified"
    PATCH_UNVERIFIED = "patch.unverified"
    PATCH_ATTEMPTS = "patch.attempts"

    # The model.
    LLM_LATENCY = "llm.latency_seconds"
    LLM_TOKENS = "llm.tokens"
    LLM_BUDGET_EXHAUSTED = "llm.budget_exhausted"

    # Publication.
    COMMENT_PUBLISHED = "comment.published"
    COMMENT_FAILED = "comment.failed"


def count(metric: Metric, value: int = 1, **fields: object) -> None:
    """Record that something happened, `value` times.

    At INFO, deliberately. A counter at DEBUG is a counter that is off in production, which
    is the only place it would have mattered.
    """
    logger.info(
        str(metric),
        extra={METRIC_FIELD: str(metric), VALUE_FIELD: value, UNIT_FIELD: "count", **fields},
    )


def observe(metric: Metric, value: float, unit: str = "seconds", **fields: object) -> None:
    """Record a measurement -- a duration, a token count, a size."""
    logger.info(
        str(metric),
        extra={
            METRIC_FIELD: str(metric),
            VALUE_FIELD: round(value, 4) if unit == "seconds" else value,
            UNIT_FIELD: unit,
            **fields,
        },
    )


class Stopwatch:
    """Time a block and emit the duration, however the block ends.

    A context manager rather than a decorator: the things worth timing here are sections of
    functions -- the container, the model call -- not whole functions, and a decorator would
    time the bookkeeping around them too.

    The measurement is emitted on the way out even when an exception is propagating, because
    a failed call's latency is the interesting one: a model request that times out after
    thirty seconds and one that is refused in fifty milliseconds are different problems, and
    a timer that only recorded successes would show neither.
    """

    __slots__ = ("_fields", "_metric", "_started", "elapsed")

    def __init__(self, metric: Metric, **fields: object) -> None:
        self._metric = metric
        self._fields = fields
        self._started = 0.0
        self.elapsed = 0.0

    def __enter__(self) -> Self:
        # Monotonic, not wall clock: an NTP correction mid-run would otherwise produce a
        # negative duration, and the one place that shows up is a percentile nobody trusts
        # afterwards.
        self._started = time.monotonic()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: types.TracebackType | None,
    ) -> None:
        self.elapsed = time.monotonic() - self._started
        # `unit` passed positionally, because `**self._fields` is `dict[str, object]` and a
        # keyword of that type cannot satisfy a `str` parameter -- the checker is right: a
        # field named `unit` would otherwise collide silently.
        observe(
            self._metric,
            self.elapsed,
            "seconds",
            outcome="error" if exc_type is not None else "ok",
            **self._fields,
        )
