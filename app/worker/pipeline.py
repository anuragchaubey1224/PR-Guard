"""The whole review, composed from the parts.

Boundary: the one place the flow is written down -- supersede check, checkout, dependency
materialization, the initial test run, the agent graph, the report, publication, terminal
state -- with every port injected and every resource released in a `finally`.

Nothing here decides policy. The sandbox decides isolation, the validator decides which diffs
may be applied, the formatter decides what a report says and the graph decides where to go
next. This module's only job is to hold them in the right order and to write down what
happened as it goes, so a run can be reconstructed from the database afterwards.
"""

import dataclasses
import logging
import pathlib
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Final
from uuid import UUID

from app.agent import graph, nodes
from app.agent.state import GraphState, PullRequest, SuiteResult
from app.core.config import Settings
from app.core.enums import (
    AgentRole,
    JobState,
    PublicationState,
    ReportVerdict,
    SandboxPhase,
    SkipReason,
    SuiteOutcome,
)
from app.core.exceptions import (
    InfrastructureError,
    PolicyRejectionError,
    PRGuardError,
)
from app.core.metrics import Metric, Stopwatch, count, observe
from app.core.ports import (
    Checkout,
    DependencyMaterializer,
    GitHubGateway,
    LLMGateway,
    MaterializedDependencies,
    SourceFetcher,
)
from app.core.redaction import Redactor
from app.db import repositories as repo
from app.db.session import Database
from app.sandbox import patch_applier
from app.sandbox.docker_runner import DockerRunner
from app.sandbox.pytest_run import classify, pytest_spec
from app.services import publisher, report_formatter
from app.services.publisher import CommentGateway

logger = logging.getLogger(__name__)

SOURCE_READ_MAX_BYTES: Final = 200_000
"""How much of one file a node may be shown.

Bounded here as well as in the prompt's truncation, because this is the read that touches the
disk: a repository containing a hundred-megabyte fixture should cost a bounded read, not a
bounded prompt built from an unbounded one.
"""


@dataclasses.dataclass(frozen=True, slots=True)
class Ports:
    """Everything the pipeline is allowed to touch.

    Built once at worker startup and passed in. Constructed here instead, each would be
    created per job -- a new HTTP pool and a new Docker client every time -- and none of them
    could be replaced in a test without patching an import.
    """

    settings: Settings
    database: Database
    redactor: Redactor
    github: GitHubGateway
    comments: CommentGateway
    fetcher: SourceFetcher
    dependencies: DependencyMaterializer
    runner: DockerRunner
    llm: LLMGateway


@dataclasses.dataclass(frozen=True, slots=True)
class Identity:
    """What the run needs from the job row."""

    job_id: UUID
    repository: str
    pr_number: int
    head_sha: str
    base_sha: str


@dataclasses.dataclass(frozen=True, slots=True)
class Outcome:
    """What happened, for the task to return and for the tests to read."""

    state: JobState
    verdict: str
    comment_id: int | None
    patch_attempts: int
    body_length: int


class _Validator:
    """The patch validator, as the nodes see it.

    A wrapper rather than the module, so a node holds something that answers a question and
    not a function that writes files. `apply_patch` is reached from the suite runner below,
    which is the one place a write is wanted.
    """

    def __init__(self, settings: Settings, export_root: str) -> None:
        self._settings = settings
        self._root = pathlib.Path(export_root)

    def validate(self, diff: str) -> tuple[str, ...]:
        parsed = patch_applier.parse_patch(diff, self._settings)
        for file_patch in parsed.files:
            patch_applier.check_path(file_patch.path, self._root)
        return parsed.paths


class _SourceReader:
    """Read a file out of the trusted export, bounded.

    The path has already been past the validator by the time this is called; this reads it and
    nothing more. Kept separate from the validator so neither can be mistaken for the other.
    """

    def __init__(self, export_root: str) -> None:
        self._root = pathlib.Path(export_root)

    async def read(self, path: str) -> str:
        import asyncio

        def _read() -> str:
            target = self._root / path
            if not target.is_file():
                raise OSError(f"{path} is not a file")
            with target.open("r", encoding="utf-8", errors="replace") as handle:
                return handle.read(SOURCE_READ_MAX_BYTES)

        return await asyncio.to_thread(_read)


class _SuiteRunner:
    """Run the suite, against the export or against a disposable copy of it plus a patch.

    The copy is made here, on the host, and thrown away afterwards. Applying the patch inside
    the sandbox would mean handing a container write access to the tree it is testing, and the
    whole isolation argument rests on it not having that.
    """

    def __init__(self, ports: Ports, identity: Identity, checkout: Checkout, deps: str) -> None:
        self._ports = ports
        self._identity = identity
        self._checkout = checkout
        self._deps = deps
        self.runs: list[tuple[SandboxPhase, SuiteResult]] = []

    async def run_suite(self, diff: str | None) -> SuiteResult:
        phase = SandboxPhase.INITIAL_TEST if diff is None else SandboxPhase.PATCH_VERIFICATION
        if diff is None:
            result = await self._run_against(self._checkout.export_path, phase)
            self.runs.append((phase, result))
            return result

        async with self._patched_copy(diff) as patched:
            result = await self._run_against(patched, phase)
        self.runs.append((phase, result))
        return result

    async def _run_against(self, root: str, phase: SandboxPhase) -> SuiteResult:
        spec = pytest_spec(
            self._ports.settings,
            job_id=str(self._identity.job_id),
            export_path=root,
            deps_path=self._deps,
            phase=phase,
        )
        with Stopwatch(Metric.SANDBOX_DURATION, phase=str(phase)) as watch:
            run = classify(await self._ports.runner.run(spec))

        if run.outcome is SuiteOutcome.OUT_OF_MEMORY:
            count(Metric.SANDBOX_OUT_OF_MEMORY, phase=str(phase))
        elif run.outcome is SuiteOutcome.TIMED_OUT:
            count(Metric.SANDBOX_TIMED_OUT, phase=str(phase), after_seconds=watch.elapsed)
        if phase is SandboxPhase.INITIAL_TEST:
            count(
                Metric.INITIAL_TEST_PASSED
                if run.outcome is SuiteOutcome.PASSED
                else Metric.INITIAL_TEST_FAILED
            )
        elif phase is SandboxPhase.PATCH_VERIFICATION:
            count(
                Metric.PATCH_VERIFIED
                if run.outcome is SuiteOutcome.PASSED
                else Metric.PATCH_UNVERIFIED
            )

        return SuiteResult(
            outcome=run.outcome,
            stdout=run.stdout,
            stderr=run.stderr,
            exit_code=run.exit_code,
            duration_seconds=run.duration_seconds,
        )

    @asynccontextmanager
    async def _patched_copy(self, diff: str) -> AsyncIterator[str]:
        """A throwaway tree with the patch applied, removed whatever happens.

        A fresh copy per attempt rather than one reused tree: attempt two must not be testing
        attempt one's edits on top of its own.
        """
        import asyncio

        target = tempfile.mkdtemp(prefix=f"prguard-patched-{self._identity.job_id}-")
        try:
            await asyncio.to_thread(
                patch_applier.apply_patch,
                diff,
                self._checkout.export_path,
                target,
                self._ports.settings,
            )
            yield target
        finally:
            await asyncio.to_thread(shutil.rmtree, target, True)


TERMINAL_STATE_FOR_VERDICT: Final = {
    ReportVerdict.TESTS_PASSED: JobState.SUCCEEDED,
    ReportVerdict.REPAIRED_AND_VERIFIED: JobState.SUCCEEDED,
    ReportVerdict.UNVERIFIED_AFTER_ATTEMPTS: JobState.FAILED_UNVERIFIED,
    ReportVerdict.NO_SAFE_PATCH: JobState.FAILED_UNVERIFIED,
    ReportVerdict.INFRA_DEGRADED: JobState.FAILED_INFRA,
    ReportVerdict.DEADLINE_EXCEEDED: JobState.DEADLINE_EXCEEDED,
    ReportVerdict.SKIPPED: JobState.SKIPPED_POLICY,
}
"""What the published verdict means for the durable state.

`SUCCEEDED` is about the job, not about the code: a review that ran, reached a conclusion and
posted it has succeeded even when the conclusion is that the suite fails. The states that
mean failure here are the ones where *this system* could not do its job -- it could not verify
a fix, the sandbox would not work, or time ran out.

Separating those is what makes the table worth querying. "How often does PRGuard fail?" and
"how often do these tests fail?" are different questions and a single `FAILED` would conflate
them.
"""


async def review(ports: Ports, identity: Identity, deadline: datetime) -> Outcome:
    """Run one pull request review end to end.

    Every expensive resource is acquired inside a context manager, so the checkout, the wheel
    cache, the installed tree and every container are gone by the time this returns -- on the
    happy path, on a refusal and on a crash alike. The host has one gigabyte of memory and a
    small disk; a leaked directory here is a job that fails tomorrow for a reason nobody can
    trace to today.

    A failure is classified before it is recorded: an infrastructure failure must reach the
    queue as a retry, a policy rejection must not, and both must publish a comment that says
    which it was.
    """
    pull_request = await _describe(ports, identity)
    state = GraphState(pull_request=pull_request, deadline_at=deadline)

    with Stopwatch(Metric.JOB_DURATION, repository=identity.repository):
        return await _reviewed(ports, identity, state)


async def _reviewed(ports: Ports, identity: Identity, state: GraphState) -> Outcome:
    """The body of `review`, so the timer wraps every exit including the raised ones."""
    try:
        async with ports.fetcher.checkout(
            repository=identity.repository, sha=identity.head_sha, job_id=str(identity.job_id)
        ) as checkout:
            await _record_checkout(ports, identity, checkout)

            async with ports.dependencies.materialize(
                export_root=checkout.export_path, job_id=str(identity.job_id)
            ) as materialized:
                await _record_dependencies(ports, identity, materialized)
                state = await _run_the_graph(ports, identity, state, checkout, materialized)
    except PolicyRejectionError as refusal:
        # Terminal and honestly reported. The job did start, so this is not a skip: the
        # comment says what stopped it rather than why it never began.
        logger.info(
            "the job was refused by policy",
            extra={"reason": type(refusal).__name__, **refusal.context},
        )
        return await _publish(ports, identity, state, policy_note=str(refusal.message))
    except InfrastructureError:
        # Published before re-raising, so a reader is told the run could not finish rather
        # than left watching a check that never reports. The raise is what makes ARQ retry.
        count(Metric.JOB_INFRASTRUCTURE_RETRY, repository=identity.repository)
        await _publish(ports, identity, state.with_(terminal_reason=graph.INFRASTRUCTURE_REASON))
        raise

    return await _publish(ports, identity, state)


async def _describe(ports: Ports, identity: Identity) -> PullRequest:
    """Ask GitHub what the pull request says about itself.

    Its title and body are shown to the model as data, so this is the first untrusted input
    the run takes in -- and the only one the fences in `prompts` exist for.
    """
    details = await ports.github.get_pull_request(identity.repository, identity.pr_number)
    return PullRequest(
        job_id=identity.job_id,
        repository=identity.repository,
        number=identity.pr_number,
        head_sha=identity.head_sha,
        base_sha=identity.base_sha,
        title=details.title,
        body=details.body,
    )


async def _run_the_graph(
    ports: Ports,
    identity: Identity,
    state: GraphState,
    checkout: Checkout,
    materialized: MaterializedDependencies,
) -> GraphState:
    """Hand the graph its ports and let it decide what happens.

    The suite runner is built per job and closes over this checkout, so the graph cannot run a
    suite against anything else -- not a different commit, and not a tree it chose itself.
    """
    runner = _SuiteRunner(ports, identity, checkout, materialized.deps_path)
    dependencies = nodes.Dependencies(
        llm=ports.llm,
        validator=_Validator(ports.settings, checkout.export_path),
        runner=runner,
        source=_SourceReader(checkout.export_path),
    )

    final = await graph.run(state, dependencies)

    for phase, result in runner.runs:
        await _record_sandbox_run(ports, identity, phase, result)
    if final.verified_diff is not None:
        await _record_patch_attempt(ports, identity, final)
    await _record_model_usage(ports, identity, final)
    return final


async def _publish(
    ports: Ports,
    identity: Identity,
    state: GraphState,
    *,
    skip_reason: SkipReason | None = None,
    policy_note: str | None = None,
) -> Outcome:
    """Render the report, post it, and take the job to its terminal state.

    The body is rendered and stored before the call to GitHub, and the comment id is written
    immediately after it. That order is what makes a retry safe: a crash between the two
    leaves a row that knows what it meant to say, and the next attempt finds the comment by
    its marker rather than posting a second one.
    """
    body, verdict = report_formatter.render(
        state,
        ports.settings,
        redactor=ports.redactor,
        skip_reason=skip_reason,
        policy_note=policy_note,
    )

    async with ports.database.transaction() as session:
        await repo.transition_job_state(
            session, identity.job_id, expected=JobState.RUNNING, target=JobState.PUBLISHING
        )
        await repo.upsert_report(
            session,
            job_id=identity.job_id,
            verdict=verdict,
            body=body,
            patch_verified=state.verified_diff is not None,
        )

    comment_id: int | None = None
    try:
        comment_id, publication = await publisher.publish(
            ports.comments,
            repository=identity.repository,
            number=identity.pr_number,
            body=body,
            app_login=ports.settings.github_app_slug,
            known_comment_id=await _recorded_comment_id(ports, identity),
        )
    except PRGuardError as error:
        # A finished review that could not be posted is still a finished review, and the row
        # says so. Raising here would have the whole job retried, and the second run would
        # spend another sandbox and another model budget to reach the same report.
        logger.warning("could not publish the report", extra={"error": type(error).__name__})
        count(Metric.COMMENT_FAILED, error=type(error).__name__)
        await _record_publication(ports, identity, None, PublicationState.FAILED, error)
        # `FAILED_INFRA`, because the review itself is intact: what failed was reaching
        # GitHub, and calling that an unverified patch would misattribute it.
        await _finish(ports, identity, JobState.FAILED_INFRA)
        return Outcome(JobState.FAILED_INFRA, str(verdict), None, state.patch_attempts, len(body))

    await _record_publication(ports, identity, comment_id, publication, None)
    count(Metric.COMMENT_PUBLISHED, repository=identity.repository, state=str(publication))
    if state.patch_attempts:
        observe(Metric.PATCH_ATTEMPTS, state.patch_attempts, unit="count")
    terminal = TERMINAL_STATE_FOR_VERDICT[verdict]
    await _finish(ports, identity, terminal)
    return Outcome(terminal, str(verdict), comment_id, state.patch_attempts, len(body))


async def _finish(ports: Ports, identity: Identity, target: JobState) -> None:
    async with ports.database.transaction() as session:
        await repo.transition_job_state(
            session, identity.job_id, expected=JobState.PUBLISHING, target=target
        )


# ------------------------------------------------- writing down what happened ---


async def _record_checkout(ports: Ports, identity: Identity, checkout: Checkout) -> None:
    async with ports.database.transaction() as session:
        await repo.append_audit_event(
            session,
            job_id=identity.job_id,
            event_type="checkout_exported",
            payload={
                "commit_sha": checkout.commit_sha,
                "file_count": checkout.file_count,
                "total_bytes": checkout.total_bytes,
            },
            redactor=ports.redactor,
        )


async def _record_dependencies(
    ports: Ports, identity: Identity, materialized: MaterializedDependencies
) -> None:
    async with ports.database.transaction() as session:
        await repo.append_audit_event(
            session,
            job_id=identity.job_id,
            event_type="dependencies_materialized",
            payload={
                "package_count": materialized.package_count,
                "total_bytes": materialized.total_bytes,
            },
            redactor=ports.redactor,
        )


async def _record_sandbox_run(
    ports: Ports, identity: Identity, phase: SandboxPhase, result: SuiteResult
) -> None:
    async with ports.database.transaction() as session:
        await repo.record_sandbox_run(
            session,
            job_id=identity.job_id,
            phase=phase,
            image=ports.settings.sandbox_image or "",
            exit_code=result.exit_code,
            timed_out=result.outcome is SuiteOutcome.TIMED_OUT,
            oom_killed=result.outcome is SuiteOutcome.OUT_OF_MEMORY,
            duration_ms=int(result.duration_seconds * 1000),
            output=f"{result.stdout}\n{result.stderr}",
            redactor=ports.redactor,
        )


async def _record_patch_attempt(ports: Ports, identity: Identity, state: GraphState) -> None:
    """Record the attempt that produced the verified diff.

    Only the verified one gets a row with its diff: the earlier attempts are recorded by
    their sandbox runs, and storing three rejected diffs per job would fill the one table a
    person actually reads with text nobody will act on.
    """
    async with ports.database.transaction() as session:
        await repo.record_patch_attempt(
            session,
            job_id=identity.job_id,
            attempt_number=state.patch_attempts,
            diff=state.verified_diff,
            analysis_summary=state.analysis.summary if state.analysis else None,
            verified=True,
            redactor=ports.redactor,
        )


async def _record_model_usage(ports: Ports, identity: Identity, state: GraphState) -> None:
    """One row for the job's model spend.

    Aggregated rather than per call, because the per-call figures are already in the logs and
    the daily ledger only needs the totals. A row per call would be the more faithful record
    and the more expensive one, on a host where the database has 140 MB.
    """
    if state.usage.total == 0:
        return
    async with ports.database.transaction() as session:
        await repo.record_agent_run(
            session,
            job_id=identity.job_id,
            role=AgentRole.ANALYZER,
            provider=ports.settings.llm_provider,
            model=ports.settings.llm_model or llm_default_model(),
            prompt_tokens=state.usage.input_tokens + state.usage.cache_read_tokens,
            completion_tokens=state.usage.output_tokens,
            latency_ms=None,
            succeeded=True,
        )


async def _recorded_comment_id(ports: Ports, identity: Identity) -> int | None:
    async with ports.database.transaction() as session:
        return await repo.recorded_comment_id(session, identity.job_id)


async def _record_publication(
    ports: Ports,
    identity: Identity,
    comment_id: int | None,
    state: PublicationState,
    error: PRGuardError | None,
) -> None:
    async with ports.database.transaction() as session:
        await repo.record_publication(
            session,
            job_id=identity.job_id,
            comment_id=comment_id,
            state=state,
            error=type(error).__name__ if error is not None else None,
        )


def llm_default_model() -> str:
    """The adapter's default, imported lazily.

    Lazily because importing the client pulls in the provider SDK, and this module is loaded
    by the worker whether or not a job ever needs a model.
    """
    from app.agent.llm_client import DEFAULT_MODEL

    return DEFAULT_MODEL
