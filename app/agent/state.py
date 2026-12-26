"""The typed LangGraph state.

Boundary: the shape of one job's in-memory execution -- immutable pull-request identity and
head SHA, the test result, the validated patch attempt count, the separate infrastructure
retry count, candidate and verified diffs, findings, token usage and the deadline.

Keeping the two counters distinct is what stops an infrastructure failure from being spent
as a code-fix attempt.
"""

import dataclasses
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from app.core.enums import SuiteOutcome
from app.core.ports import TokenUsage

MAX_PATCH_ATTEMPTS: Final = 3
"""Three validated patch attempts, and the number lives here rather than in the routing.

A cap written into the branch that reads it is a cap that can be raised by editing one
`if`. Here it is one constant the graph and its tests both read, and the test that no
scripted sequence exceeds it compares against this name rather than against a literal.
"""

MAX_INFRASTRUCTURE_RETRIES: Final = 2


@dataclasses.dataclass(frozen=True, slots=True)
class PullRequest:
    """What the job is about, fixed for its whole life.

    Frozen because a webhook for the same pull request at a later SHA is a different job: if
    this could change mid-run, a report could be published against a commit the suite never
    saw.
    """

    job_id: UUID
    repository: str
    number: int
    head_sha: str
    base_sha: str
    title: str = ""
    body: str = ""


@dataclasses.dataclass(frozen=True, slots=True)
class SuiteResult:
    """What a sandbox run concluded."""

    outcome: SuiteOutcome
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0
    duration_seconds: float = 0.0

    @property
    def passed(self) -> bool:
        return self.outcome is SuiteOutcome.PASSED

    @property
    def worth_repairing(self) -> bool:
        """A deterministic failure in the code, as opposed to anything else.

        Only this consumes a patch attempt. A suite killed for memory, a suite that collected
        nothing, a suite that could not start -- none of those describe a defect an edit to
        the pull request could fix.
        """
        return self.outcome is SuiteOutcome.FAILED


@dataclasses.dataclass(frozen=True, slots=True)
class Analysis:
    """The analyzer's reading of a failure."""

    summary: str
    suspected_files: tuple[str, ...] = ()
    repairable: bool = True
    reason: str = ""


@dataclasses.dataclass(frozen=True, slots=True)
class Finding:
    """One thing the reviewer wants said, in the report."""

    title: str
    detail: str
    severity: str = "note"


@dataclasses.dataclass(frozen=True, slots=True)
class GraphState:
    """One job's in-memory execution.

    Frozen, and every node returns a new one. A mutable state shared across nodes is how an
    attempt counter comes to be incremented twice for one attempt, or not at all: with this
    shape, every change to the count is a visible `dataclasses.replace` that a test can point
    at.

    The two counters are deliberately separate. A Docker daemon that was restarting is not a
    bug in the pull request, and spending a patch attempt on it would mean a real defect got
    two tries instead of three.
    """

    pull_request: PullRequest
    deadline_at: datetime

    initial_result: SuiteResult | None = None
    latest_result: SuiteResult | None = None
    analysis: Analysis | None = None

    candidate_diff: str | None = None
    verified_diff: str | None = None

    patch_attempts: int = 0
    infrastructure_retries: int = 0

    findings: tuple[Finding, ...] = ()
    usage: TokenUsage = dataclasses.field(default_factory=TokenUsage)
    terminal_reason: str = ""

    def with_(self, **changes: object) -> "GraphState":
        """A narrower `dataclasses.replace`, so every mutation site reads the same."""
        return dataclasses.replace(self, **changes)  # type: ignore[arg-type]

    @property
    def attempts_remain(self) -> bool:
        return self.patch_attempts < MAX_PATCH_ATTEMPTS

    @property
    def infrastructure_retries_remain(self) -> bool:
        return self.infrastructure_retries < MAX_INFRASTRUCTURE_RETRIES

    def past_deadline(self, now: datetime | None = None) -> bool:
        """Whether there is still time to do anything useful.

        Checked against a passed-in clock so a test can state the time rather than wait for
        it, and compared in UTC because the deadline was stored that way.
        """
        moment = now if now is not None else datetime.now(UTC)
        return moment >= self.deadline_at

    @property
    def has_a_verified_fix(self) -> bool:
        return self.verified_diff is not None
