"""What the composed review does, with every port replaced.

The parts each have their own tests; this file is about the composition. Three things it
asserts that nothing else can: that the resources are released on every path, that the report
is stored before the comment is posted, and that a failure reaches the queue as the right kind
of failure.

A fake per port rather than a mock library: each one records what it was asked, so a test
reads as a claim about the flow rather than as a list of call assertions.
"""

import asyncio
import dataclasses
import json
import pathlib
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.core.config import Settings
from app.core.enums import JobState, PublicationState, ReportVerdict, SandboxPhase, SuiteOutcome
from app.core.exceptions import (
    DockerUnavailableError,
    GitHubUnavailableError,
    RepositoryTooLargeError,
)
from app.core.ports import (
    Checkout,
    Completion,
    MaterializedDependencies,
    PullRequestDetails,
    TokenUsage,
)
from app.core.redaction import Redactor
from app.db import repositories as repo
from app.worker import pipeline

pytestmark = pytest.mark.unit

JOB_ID = UUID("11111111-2222-3333-4444-555555555555")
HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
NOW = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)

GREEN_DIFF = """--- a/src/app.py
+++ b/src/app.py
@@ -1,2 +1,2 @@
 def total(values):
-    return sum(values) - 1
+    return sum(values)
"""


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, sandbox_image="prguard/sandbox:test", **overrides)


# ----------------------------------------------------------- the fake ports ---


class FakeDatabase:
    """A transaction that hands out nothing, and counts how often it was opened.

    The repository calls are stubbed in these tests, so the session is never used. What is
    worth asserting is that the boundaries open and close where the code puts them.
    """

    def __init__(self) -> None:
        self.opened = 0

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[object]:
        self.opened += 1
        yield object()


class FakeGitHub:
    def __init__(self, *, title: str = "Fix the total", body: str = "") -> None:
        self._title = title
        self._body = body
        self.comments: list[tuple[int | None, str]] = []
        self.fail_with: Exception | None = None

    async def get_pull_request(self, repository: str, number: int) -> PullRequestDetails:
        return PullRequestDetails(
            number=number,
            title=self._title,
            body=self._body,
            state="open",
            draft=False,
            head_sha=HEAD_SHA,
            base_sha=BASE_SHA,
            changed_files=1,
            additions=1,
            deletions=1,
        )

    async def list_issue_comments(self, repository: str, number: int) -> list[Any]:
        return []

    async def create_issue_comment(self, repository: str, number: int, body: str) -> int:
        if self.fail_with is not None:
            raise self.fail_with
        self.comments.append((None, body))
        return 9001

    async def update_issue_comment(self, repository: str, comment_id: int, body: str) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.comments.append((comment_id, body))


class FakeFetcher:
    """Exports a two-file repository, and records whether it was cleaned up."""

    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self.fail_with = fail_with
        self.paths: list[str] = []

    @asynccontextmanager
    async def checkout(self, *, repository: str, sha: str, job_id: str) -> AsyncIterator[Checkout]:
        if self.fail_with is not None:
            raise self.fail_with
        root = pathlib.Path(tempfile.mkdtemp(prefix="prguard-test-export-"))
        (root / "src").mkdir()
        (root / "src" / "app.py").write_text("def total(values):\n    return sum(values) - 1\n")
        self.paths.append(str(root))
        try:
            yield Checkout(export_path=str(root), commit_sha=sha, file_count=1, total_bytes=48)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    @property
    def everything_was_removed(self) -> bool:
        return not any(pathlib.Path(path).exists() for path in self.paths)


class FakeDependencies:
    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self.fail_with = fail_with
        self.paths: list[str] = []

    @asynccontextmanager
    async def materialize(
        self, *, export_root: str, job_id: str
    ) -> AsyncIterator[MaterializedDependencies]:
        if self.fail_with is not None:
            raise self.fail_with
        root = tempfile.mkdtemp(prefix="prguard-test-deps-")
        self.paths.append(root)
        try:
            yield MaterializedDependencies(deps_path=root, package_count=0, total_bytes=0)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    @property
    def everything_was_removed(self) -> bool:
        return not any(pathlib.Path(path).exists() for path in self.paths)


class FakeRunner:
    """Answers each container request from a script, and remembers the roots it saw."""

    def __init__(self, *outcomes: SuiteOutcome) -> None:
        self._outcomes = list(outcomes)
        self.specs: list[Any] = []

    async def run(self, spec: Any) -> Any:
        self.specs.append(spec)
        outcome = self._outcomes.pop(0) if self._outcomes else SuiteOutcome.PASSED
        return _result_for(outcome)

    @property
    def source_roots(self) -> list[str]:
        return [spec.mounts[0].source for spec in self.specs]


@dataclasses.dataclass(frozen=True)
class _RunResult:
    """What `classify` is given. Only the fields it reads.

    Built from an outcome rather than carrying one, because `classify` derives the outcome
    from the exit code and the two kill flags. A fake that carried the answer would let a
    change to that mapping pass unnoticed here.
    """

    exit_code: int
    timed_out: bool = False
    oom_killed: bool = False
    stdout: str = "collected 1 item"
    stderr: str = ""
    duration_seconds: float = 1.5
    truncated: bool = False
    container_id: str | None = "c0ffee"


def _result_for(outcome: SuiteOutcome) -> _RunResult:
    if outcome is SuiteOutcome.TIMED_OUT:
        return _RunResult(exit_code=-1, timed_out=True)
    if outcome is SuiteOutcome.OUT_OF_MEMORY:
        return _RunResult(exit_code=137, oom_killed=True)
    codes = {
        SuiteOutcome.PASSED: 0,
        SuiteOutcome.FAILED: 1,
        SuiteOutcome.NO_TESTS: 5,
        SuiteOutcome.INFRASTRUCTURE: 3,
    }
    return _RunResult(exit_code=codes[outcome])


class ScriptedLLM:
    """Answers each role from a script, so the graph takes a known path."""

    def __init__(self, *answers: str) -> None:
        self._answers = list(answers)
        self.asked: list[str] = []

    async def complete(
        self,
        *,
        role: str,
        system: str,
        user: str,
        max_output_tokens: int,
        schema: dict[str, object] | None = None,
    ) -> Completion:
        self.asked.append(role)
        text = self._answers.pop(0) if self._answers else "{}"
        return Completion(
            text=text,
            usage=TokenUsage(input_tokens=100, output_tokens=20),
            model="test-model",
            stop_reason="end_turn",
        )


ANALYSIS = json.dumps(
    {
        "summary": "the total is off by one",
        "suspected_files": ["src/app.py"],
        "repairable": True,
        "reason": "an unnecessary subtraction in total()",
    }
)
UNREPAIRABLE = json.dumps(
    {
        "summary": "the suite expects a network service",
        "suspected_files": [],
        "repairable": False,
        "reason": "no edit to this repository would make it pass",
    }
)
PATCH = json.dumps({"diff": GREEN_DIFF, "explanation": "drop the subtraction", "confident": True})
REVIEW = json.dumps({"findings": [], "overall": "the fix is minimal and correct"})


def ports(
    *,
    runner: FakeRunner | None = None,
    llm: ScriptedLLM | None = None,
    github: FakeGitHub | None = None,
    fetcher: FakeFetcher | None = None,
    dependencies: FakeDependencies | None = None,
    config: Settings | None = None,
) -> pipeline.Ports:
    gateway = github or FakeGitHub()
    return pipeline.Ports(
        settings=config or settings(),
        database=FakeDatabase(),  # type: ignore[arg-type]
        redactor=Redactor(),
        github=gateway,  # type: ignore[arg-type]
        comments=gateway,  # type: ignore[arg-type]
        fetcher=fetcher or FakeFetcher(),
        dependencies=dependencies or FakeDependencies(),
        runner=runner or FakeRunner(),  # type: ignore[arg-type]
        llm=llm or ScriptedLLM(),
    )


def identity() -> pipeline.Identity:
    return pipeline.Identity(
        job_id=JOB_ID,
        repository="acme/widgets",
        pr_number=7,
        head_sha=HEAD_SHA,
        base_sha=BASE_SHA,
    )


@pytest.fixture(autouse=True)
def recorded(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace every persistence call, and record what it was given.

    The repository functions have their own integration tests against a real PostgreSQL; what
    this file asserts is which of them the flow calls, with what, and in what order.
    """
    seen: dict[str, Any] = {"order": [], "publications": [], "sandboxes": [], "reports": []}

    async def _transition(session: Any, job_id: UUID, **kwargs: Any) -> None:
        seen["order"].append(("transition", kwargs["expected"], kwargs["target"]))

    async def _audit(session: Any, **kwargs: Any) -> None:
        seen["order"].append(("audit", kwargs["event_type"]))

    async def _report(session: Any, **kwargs: Any) -> UUID:
        seen["order"].append(("report", kwargs["verdict"]))
        seen["reports"].append(kwargs)
        return uuid4()

    async def _publication(session: Any, **kwargs: Any) -> None:
        seen["order"].append(("publication", kwargs["state"]))
        seen["publications"].append(kwargs)

    async def _sandbox(session: Any, **kwargs: Any) -> UUID:
        seen["sandboxes"].append(kwargs)
        return uuid4()

    async def _attempt(session: Any, **kwargs: Any) -> UUID:
        seen["order"].append(("attempt", kwargs["attempt_number"]))
        return uuid4()

    async def _agent_run(session: Any, **kwargs: Any) -> UUID:
        seen["order"].append(("agent_run", kwargs["prompt_tokens"]))
        return uuid4()

    async def _known(session: Any, job_id: UUID) -> int | None:
        return seen.get("known_comment_id")

    for name, stub in (
        ("transition_job_state", _transition),
        ("append_audit_event", _audit),
        ("upsert_report", _report),
        ("record_publication", _publication),
        ("record_sandbox_run", _sandbox),
        ("record_patch_attempt", _attempt),
        ("record_agent_run", _agent_run),
        ("recorded_comment_id", _known),
    ):
        monkeypatch.setattr(repo, name, stub)
    return seen


# ----------------------------------------------------------------- the flow ---


def deadline(seconds: float = 1_200.0) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


class TestAPassingPullRequest:
    async def test_it_runs_one_container_and_publishes(self, recorded: dict[str, Any]) -> None:
        runner = FakeRunner(SuiteOutcome.PASSED)
        github = FakeGitHub()

        outcome = await pipeline.review(ports(runner=runner, github=github), identity(), deadline())

        assert outcome.state is JobState.SUCCEEDED
        assert outcome.comment_id == 9001
        assert outcome.patch_attempts == 0
        assert len(runner.specs) == 1
        assert len(github.comments) == 1

    async def test_nothing_is_analyzed_or_patched(self) -> None:
        """A green suite is reviewed, not repaired.

        One container and one model call: the code reviewer. No analyzer and no patch
        generator, because there is no failure to explain and nothing to fix. A graph that
        analyzed first and checked the suite afterwards would pass every test except this.
        """
        llm = ScriptedLLM(REVIEW)

        await pipeline.review(
            ports(runner=FakeRunner(SuiteOutcome.PASSED), llm=llm), identity(), deadline()
        )

        assert [str(role) for role in llm.asked] == ["code_reviewer"]

    async def test_the_suite_runs_against_the_export_itself(self) -> None:
        runner = FakeRunner(SuiteOutcome.PASSED)
        fetcher = FakeFetcher()

        await pipeline.review(ports(runner=runner, fetcher=fetcher), identity(), deadline())

        assert runner.source_roots == [fetcher.paths[0]]


class TestARepairedPullRequest:
    async def test_the_patch_is_tested_on_a_copy_not_the_export(self) -> None:
        """The export is mounted read-only, and stays byte-identical.

        This is the guarantee the whole patch design rests on: the agent proposes, the host
        applies to a throwaway tree, and the reviewed commit is never modified. A container
        with write access to its own source could rewrite the tests it is being judged by.
        """
        runner = FakeRunner(SuiteOutcome.FAILED, SuiteOutcome.PASSED)
        fetcher = FakeFetcher()
        llm = ScriptedLLM(ANALYSIS, PATCH, REVIEW)

        outcome = await pipeline.review(
            ports(runner=runner, fetcher=fetcher, llm=llm), identity(), deadline()
        )

        assert outcome.state is JobState.SUCCEEDED
        assert outcome.patch_attempts == 1
        export = fetcher.paths[0]
        assert runner.source_roots[0] == export
        assert runner.source_roots[1] != export

    async def test_the_copy_is_removed_afterwards(self) -> None:
        runner = FakeRunner(SuiteOutcome.FAILED, SuiteOutcome.PASSED)
        llm = ScriptedLLM(ANALYSIS, PATCH, REVIEW)

        await pipeline.review(ports(runner=runner, llm=llm), identity(), deadline())

        gone = await asyncio.to_thread(lambda: not pathlib.Path(runner.source_roots[1]).exists())
        assert gone

    async def test_the_verified_patch_is_recorded_with_its_attempt_number(
        self, recorded: dict[str, Any]
    ) -> None:
        runner = FakeRunner(SuiteOutcome.FAILED, SuiteOutcome.PASSED)
        llm = ScriptedLLM(ANALYSIS, PATCH, REVIEW)

        await pipeline.review(ports(runner=runner, llm=llm), identity(), deadline())

        assert ("attempt", 1) in recorded["order"]

    async def test_both_container_runs_are_recorded_with_their_phases(
        self, recorded: dict[str, Any]
    ) -> None:
        runner = FakeRunner(SuiteOutcome.FAILED, SuiteOutcome.PASSED)
        llm = ScriptedLLM(ANALYSIS, PATCH, REVIEW)

        await pipeline.review(ports(runner=runner, llm=llm), identity(), deadline())

        phases = [row["phase"] for row in recorded["sandboxes"]]
        assert phases == [SandboxPhase.INITIAL_TEST, SandboxPhase.PATCH_VERIFICATION]


class TestWhatIsPublished:
    async def test_the_report_is_stored_before_the_comment_is_posted(
        self, recorded: dict[str, Any]
    ) -> None:
        """The order a retry depends on.

        A crash between the two leaves a row that knows what it meant to say, so the next
        attempt republishes that text rather than re-deriving it from a graph state it no
        longer has. Reversed, a crash would leave a comment nobody can match to a job.
        """
        github = FakeGitHub()
        order = recorded["order"]

        await pipeline.review(ports(github=github), identity(), deadline())

        kinds = [row[0] for row in order]
        assert kinds.index("report") < kinds.index("publication")
        assert len(github.comments) == 1

    async def test_the_comment_id_is_written_down(self, recorded: dict[str, Any]) -> None:
        await pipeline.review(ports(), identity(), deadline())

        recorded = recorded["publications"][-1]
        assert recorded["comment_id"] == 9001
        assert recorded["state"] is PublicationState.PUBLISHED

    async def test_a_recorded_id_is_edited_rather_than_posted_again(
        self, recorded: dict[str, Any]
    ) -> None:
        """What makes a retried job leave one comment rather than two."""
        recorded["known_comment_id"] = 555
        github = FakeGitHub()

        await pipeline.review(ports(github=github), identity(), deadline())

        assert github.comments == [(555, github.comments[0][1])]

    async def test_the_job_state_follows_the_verdict(self, recorded: dict[str, Any]) -> None:
        """Every verdict has a state, and the mapping is the only thing that decides.

        A missing entry would be a `KeyError` at the end of a job that had already spent its
        containers and its model budget, so the table is asserted total.
        """
        assert set(pipeline.TERMINAL_STATE_FOR_VERDICT) == set(ReportVerdict)

    async def test_a_failing_suite_that_cannot_be_repaired_is_not_called_a_success(
        self,
    ) -> None:
        llm = ScriptedLLM(UNREPAIRABLE, REVIEW)

        outcome = await pipeline.review(
            ports(runner=FakeRunner(SuiteOutcome.FAILED), llm=llm), identity(), deadline()
        )

        assert outcome.state is JobState.FAILED_UNVERIFIED
        assert outcome.patch_attempts == 0


class TestWhenSomethingBreaks:
    async def test_a_policy_refusal_is_published_rather_than_raised(self) -> None:
        """Honestly reported, and terminal.

        A refused job has to say so on the pull request. Raising instead would leave a check
        that never reports, and ARQ would retry a decision that will not change.
        """
        fetcher = FakeFetcher(fail_with=RepositoryTooLargeError("the repository is too large"))
        github = FakeGitHub()

        outcome = await pipeline.review(
            ports(fetcher=fetcher, github=github), identity(), deadline()
        )

        assert outcome.state is JobState.SKIPPED_POLICY
        assert len(github.comments) == 1

    async def test_an_infrastructure_failure_is_published_and_then_raised(self) -> None:
        """Published so a reader is told; raised so the queue retries it.

        Both halves matter. Without the publish, the pull request shows a check that never
        reports; without the raise, a transient Docker outage becomes a permanent verdict.
        """
        dependencies = FakeDependencies(fail_with=DockerUnavailableError("no daemon"))
        github = FakeGitHub()

        with pytest.raises(DockerUnavailableError):
            await pipeline.review(
                ports(dependencies=dependencies, github=github), identity(), deadline()
            )

        assert len(github.comments) == 1

    async def test_a_report_that_cannot_be_posted_does_not_retry_the_whole_job(
        self, recorded: dict[str, Any]
    ) -> None:
        """A finished review that GitHub would not take is still finished.

        Raising here would have the whole job retried, and the second run would spend another
        container and another model budget to reach the same report.
        """
        github = FakeGitHub()
        github.fail_with = GitHubUnavailableError("502 from GitHub")

        outcome = await pipeline.review(ports(github=github), identity(), deadline())

        assert outcome.state is JobState.FAILED_INFRA
        assert outcome.comment_id is None
        recorded = recorded["publications"][-1]
        assert recorded["state"] is PublicationState.FAILED
        assert recorded["error"] == "GitHubUnavailableError"


class TestNothingIsLeftBehind:
    """The guarantee a 1 GB host depends on.

    A leaked directory is a job that fails tomorrow for a reason nobody can trace to today,
    so every exit path is asserted, not just the happy one.
    """

    async def test_the_export_and_the_deps_are_gone_after_a_green_run(self) -> None:
        fetcher = FakeFetcher()
        dependencies = FakeDependencies()

        await pipeline.review(
            ports(fetcher=fetcher, dependencies=dependencies), identity(), deadline()
        )

        assert fetcher.everything_was_removed
        assert dependencies.everything_was_removed

    async def test_they_are_gone_after_a_repair(self) -> None:
        fetcher = FakeFetcher()
        dependencies = FakeDependencies()
        llm = ScriptedLLM(ANALYSIS, PATCH, REVIEW)

        await pipeline.review(
            ports(
                fetcher=fetcher,
                dependencies=dependencies,
                runner=FakeRunner(SuiteOutcome.FAILED, SuiteOutcome.PASSED),
                llm=llm,
            ),
            identity(),
            deadline(),
        )

        assert fetcher.everything_was_removed
        assert dependencies.everything_was_removed

    async def test_they_are_gone_after_an_infrastructure_failure(self) -> None:
        fetcher = FakeFetcher()

        with pytest.raises(DockerUnavailableError):
            await pipeline.review(
                ports(
                    fetcher=fetcher,
                    dependencies=FakeDependencies(fail_with=DockerUnavailableError("no daemon")),
                ),
                identity(),
                deadline(),
            )

        assert fetcher.everything_was_removed

    async def test_they_are_gone_after_an_unexpected_crash(self) -> None:
        """Including a bug in this system's own code.

        `review` catches the two failure classes it knows how to report. Anything else --
        a `KeyError`, an assertion -- escapes, and the cleanup still has to happen, because
        the context managers are what hold it rather than any handler.
        """
        fetcher = FakeFetcher()

        class Exploding(FakeRunner):
            async def run(self, spec: Any) -> Any:
                raise RuntimeError("a bug in PRGuard itself")

        with pytest.raises(RuntimeError):
            await pipeline.review(
                ports(fetcher=fetcher, runner=Exploding()), identity(), deadline()
            )

        assert fetcher.everything_was_removed
