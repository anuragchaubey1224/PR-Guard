"""Two whole runs, against a real database and a real Docker daemon.

The tier gate for Phase 10. Every other test in this project replaces something: the unit
tier replaces the database, the sandbox and the model; the integration tier replaces Docker.
This file replaces only what cannot be real -- GitHub, which would need credentials and a
network, and the model, which would need money and would not be deterministic.

Everything else is itself. The job row is a row. The containers are containers. The patch is
applied by the real applier to a real export, and the suite that judges it is pytest running
inside the sandbox with no network. What the tests assert is what is left behind: the rows,
the comment, and the fact that the host is exactly as it was before.
"""

import asyncio
import json
import pathlib
import shutil
import subprocess
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.core.enums import JobState, PublicationState, SandboxPhase
from app.core.ports import (
    Checkout,
    Completion,
    MaterializedDependencies,
    PullRequestDetails,
    TokenUsage,
)
from app.core.redaction import Redactor
from app.db import repositories as repo
from app.db.models import PRJob, PRReport, SandboxRun
from app.db.session import Database
from app.sandbox.docker_runner import LABEL_NAMESPACE, OWNER_LABEL, DockerRunner
from app.worker import pipeline
from tests.docker.conftest import SANDBOX_IMAGE

pytestmark = pytest.mark.anyio

GREEN_TEST = """def test_total():
    from app import total

    assert total([1, 2, 3]) == 6
"""

BROKEN_SOURCE = """def total(values):
    return sum(values) - 1
"""

FIXED_SOURCE = """def total(values):
    return sum(values)
"""

THE_FIX = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,2 @@
 def total(values):
-    return sum(values) - 1
+    return sum(values)
"""


class FakeGitHub:
    """The only thing that cannot be real: it would need credentials and a network."""

    def __init__(self) -> None:
        self.posted: list[str] = []

    async def get_pull_request(self, repository: str, number: int) -> PullRequestDetails:
        return PullRequestDetails(
            number=number,
            title="Fix the total",
            body="The running total is short by one.",
            state="open",
            draft=False,
            head_sha="a" * 40,
            base_sha="b" * 40,
            changed_files=1,
            additions=1,
            deletions=1,
        )

    async def list_issue_comments(self, repository: str, number: int) -> list[Any]:
        return []

    async def create_issue_comment(self, repository: str, number: int, body: str) -> int:
        self.posted.append(body)
        return 4242

    async def update_issue_comment(self, repository: str, comment_id: int, body: str) -> None:
        self.posted.append(body)


class FakeLLM:
    """A script, so the run is deterministic and costs nothing.

    The answers are the real JSON shapes the nodes parse, not stand-ins: a change to a schema
    should break this file, because this file is what claims the whole path works.
    """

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
        self.asked.append(str(role))
        text = self._answers.pop(0) if self._answers else "{}"
        return Completion(
            text=text,
            usage=TokenUsage(input_tokens=1_200, output_tokens=300),
            model="fake-model",
            stop_reason="end_turn",
        )


ANALYSIS = json.dumps(
    {
        "summary": "total() subtracts one from the sum",
        "suspected_files": ["app.py"],
        "repairable": True,
        "reason": "the subtraction is unconditional and wrong",
    }
)
PATCH = json.dumps({"diff": THE_FIX, "explanation": "drop the subtraction", "confident": True})
REVIEW = json.dumps({"findings": [], "overall": "the fix is minimal"})


def _entries(root: pathlib.Path) -> set[pathlib.Path]:
    """What the workspace root holds, or nothing if it does not exist yet."""
    return set(root.iterdir()) if root.exists() else set()


def _measure(root: pathlib.Path) -> tuple[int, int]:
    """How much was exported. On a thread, because it walks a directory."""
    files = [path for path in root.rglob("*") if path.is_file()]
    return len(files), sum(path.stat().st_size for path in files)


class RealDirectoryFetcher:
    """A checkout that is a real directory, removed the real way.

    Not the real `GitCheckout`: that would clone from GitHub. What matters downstream is a
    clean export on disk with no `.git`, which this is.
    """

    def __init__(self, source: pathlib.Path) -> None:
        self._source = source
        self.paths: list[pathlib.Path] = []

    @asynccontextmanager
    async def checkout(self, *, repository: str, sha: str, job_id: str) -> AsyncIterator[Checkout]:
        root = pathlib.Path(tempfile.mkdtemp(prefix=f"prguard-e2e-export-{job_id}-"))
        await asyncio.to_thread(shutil.copytree, self._source, root, dirs_exist_ok=True)
        self.paths.append(root)
        files, total = await asyncio.to_thread(_measure, root)
        try:
            yield Checkout(
                export_path=str(root),
                commit_sha=sha,
                file_count=files,
                total_bytes=total,
            )
        finally:
            await asyncio.to_thread(shutil.rmtree, root, True)


class EmptyDependencies:
    """An empty tree on `PYTHONPATH`.

    The fixtures declare nothing, and materializing nothing offline is what the real stage
    does in that case. Using the real stage here would add a container per run to prove
    something Phase 4 already proves.
    """

    def __init__(self) -> None:
        self.paths: list[pathlib.Path] = []

    @asynccontextmanager
    async def materialize(
        self, *, export_root: str, job_id: str
    ) -> AsyncIterator[MaterializedDependencies]:
        root = pathlib.Path(tempfile.mkdtemp(prefix=f"prguard-e2e-deps-{job_id}-"))
        self.paths.append(root)
        try:
            yield MaterializedDependencies(deps_path=str(root), package_count=0, total_bytes=0)
        finally:
            await asyncio.to_thread(shutil.rmtree, root, True)


# ------------------------------------------------------------- the two repos ---


def a_green_repository(root: pathlib.Path) -> pathlib.Path:
    export = root / "green"
    export.mkdir()
    (export / "app.py").write_text(FIXED_SOURCE)
    (export / "test_app.py").write_text(GREEN_TEST)
    return export


def a_broken_repository(root: pathlib.Path) -> pathlib.Path:
    """Broken in the source, not in the test.

    The distinction is the whole point of the repair path: the suite is correct and the code
    is wrong, so the only patch that makes it pass is one that fixes the code. A fixture
    broken the other way would be passed by an agent that edited the test, and this file
    would call that a success.
    """
    export = root / "broken"
    export.mkdir()
    (export / "app.py").write_text(BROKEN_SOURCE)
    (export / "test_app.py").write_text(GREEN_TEST)
    return export


async def a_job_row(database: Database, repository: str) -> UUID:
    async with database.transaction() as session:
        created = await repo.create_job_with_outbox(
            session,
            repo.NewJob(
                delivery_id=f"e2e-{repository}-{datetime.now(UTC).timestamp()}",
                event="pull_request",
                action="synchronize",
                repository_full_name=repository,
                repository_id=99,
                pr_number=7,
                head_sha="a" * 40,
                base_sha="b" * 40,
                author_login="a-person",
            ),
        )
        job_id = created.job.id
        await repo.transition_job_state(
            session, job_id, expected=JobState.ACCEPTED, target=JobState.QUEUED
        )
        await repo.transition_job_state(
            session, job_id, expected=JobState.QUEUED, target=JobState.RUNNING
        )
    return job_id


def real_ports(
    database: Database,
    export: pathlib.Path,
    *,
    github: FakeGitHub,
    llm: FakeLLM,
    fetcher: RealDirectoryFetcher,
    dependencies: EmptyDependencies,
    runner: DockerRunner,
    config: Settings,
) -> pipeline.Ports:
    return pipeline.Ports(
        settings=config,
        database=database,
        redactor=Redactor(),
        github=github,  # type: ignore[arg-type]
        comments=github,  # type: ignore[arg-type]
        fetcher=fetcher,
        dependencies=dependencies,
        runner=runner,
        llm=llm,
    )


def our_containers() -> set[str]:
    """Every container carrying our label, running or not.

    Through the CLI rather than the SDK, deliberately: the thing being checked is whether the
    code that creates containers also removes them, and asking that same code would be asking
    the suspect.
    """
    result = subprocess.run(  # noqa: S603
        ["docker", "ps", "-aq", "--filter", f"label={OWNER_LABEL}={LABEL_NAMESPACE}"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return set(result.stdout.split())


@pytest.fixture
def config() -> Settings:
    """Configuration naming the image the sandbox tier builds."""
    return Settings(_env_file=None, sandbox_image=SANDBOX_IMAGE)


@pytest.fixture
def runner(config: Settings) -> DockerRunner:
    return DockerRunner(config, Redactor(), asyncio.Semaphore(1))


# ---------------------------------------------------------------- the gate ---


async def run_against(
    database: Database,
    runner: DockerRunner,
    config: Settings,
    source: pathlib.Path,
    *,
    llm: FakeLLM,
) -> tuple[pipeline.Outcome, FakeGitHub, RealDirectoryFetcher, EmptyDependencies, UUID]:
    """One whole run, and everything a test might want to ask about afterwards."""
    job_id = await a_job_row(database, "acme/widgets")
    github = FakeGitHub()
    fetcher = RealDirectoryFetcher(source)
    dependencies = EmptyDependencies()

    outcome = await pipeline.review(
        real_ports(
            database,
            source,
            github=github,
            llm=llm,
            fetcher=fetcher,
            dependencies=dependencies,
            runner=runner,
            config=config,
        ),
        pipeline.Identity(
            job_id=job_id,
            repository="acme/widgets",
            pr_number=7,
            head_sha="a" * 40,
            base_sha="b" * 40,
        ),
        datetime.now(UTC) + timedelta(seconds=config.job_deadline_seconds),
    )
    return outcome, github, fetcher, dependencies, job_id


class TestAPullRequestWhoseTestsPass:
    async def test_it_reaches_a_terminal_state_and_leaves_a_comment(
        self, database: Database, runner: DockerRunner, config: Settings, tmp_path: pathlib.Path
    ) -> None:
        before = our_containers()

        outcome, github, fetcher, dependencies, _job_id = await run_against(
            database, runner, config, a_green_repository(tmp_path), llm=FakeLLM(REVIEW)
        )
        await runner.aclose()

        assert outcome.state is JobState.SUCCEEDED
        assert outcome.comment_id == 4242
        assert len(github.posted) == 1
        assert our_containers() == before
        assert not any(path.exists() for path in fetcher.paths)
        assert not any(path.exists() for path in dependencies.paths)

    async def test_the_rows_say_what_happened(
        self,
        database: Database,
        runner: DockerRunner,
        config: Settings,
        tmp_path: pathlib.Path,
    ) -> None:
        """Reconstructable from the database alone.

        A run nobody watched has to be answerable afterwards: what state it ended in, what it
        said, and which container it ran. That is the difference between an audit trail and a
        log line that has rolled off.
        """
        _outcome, _github, _fetcher, _deps, job_id = await run_against(
            database, runner, config, a_green_repository(tmp_path), llm=FakeLLM(REVIEW)
        )
        await runner.aclose()

        async with database.transaction() as session:
            job = await session.get(PRJob, job_id)
            assert job is not None
            assert job.state is JobState.SUCCEEDED

            report = await session.scalar(select(PRReport).where(PRReport.job_id == job_id))
            assert report is not None
            assert report.comment_id == 4242
            assert report.publication_state is PublicationState.PUBLISHED
            assert report.patch_verified is False
            assert "prguard:report" in report.body

            runs = (
                await session.scalars(select(SandboxRun).where(SandboxRun.job_id == job_id))
            ).all()
            assert [run.phase for run in runs] == [SandboxPhase.INITIAL_TEST]
            assert runs[0].exit_code == 0
            assert runs[0].removed is True


class TestAPullRequestThatIsRepaired:
    async def test_the_fix_is_verified_by_a_second_container(
        self, database: Database, runner: DockerRunner, config: Settings, tmp_path: pathlib.Path
    ) -> None:
        """The scenario the whole system exists for.

        A red suite, an analysis, a patch applied on the host, and a second container that
        says the patch works. Nothing is asserted about the model's wording -- only that the
        suite which failed now passes, on a tree built by the real applier.
        """
        before = our_containers()
        llm = FakeLLM(ANALYSIS, PATCH, REVIEW)

        outcome, _github, fetcher, dependencies, _job_id = await run_against(
            database, runner, config, a_broken_repository(tmp_path), llm=llm
        )
        await runner.aclose()

        assert outcome.state is JobState.SUCCEEDED
        assert outcome.patch_attempts == 1
        assert llm.asked == ["analyzer", "patch_generator", "code_reviewer"]
        assert our_containers() == before
        assert not any(path.exists() for path in fetcher.paths)
        assert not any(path.exists() for path in dependencies.paths)

    async def test_the_comment_carries_the_diff_and_says_it_was_not_pushed(
        self, database: Database, runner: DockerRunner, config: Settings, tmp_path: pathlib.Path
    ) -> None:
        """What a reviewer actually sees.

        The diff, because a patch nobody can read is not a suggestion; and the sentence
        saying nothing was pushed, because a comment that showed a verified fix without it
        would read as a report of a commit this system never makes.
        """
        _outcome, github, _fetcher, _deps, _job = await run_against(
            database,
            runner,
            config,
            a_broken_repository(tmp_path),
            llm=FakeLLM(ANALYSIS, PATCH, REVIEW),
        )
        await runner.aclose()

        body = github.posted[0]
        assert "return sum(values)" in body
        assert "not pushed" in body.lower()

    async def test_both_runs_are_recorded_and_the_patch_is_stored(
        self,
        database: Database,
        runner: DockerRunner,
        config: Settings,
        tmp_path: pathlib.Path,
    ) -> None:
        _outcome, _github, _fetcher, _deps, job_id = await run_against(
            database,
            runner,
            config,
            a_broken_repository(tmp_path),
            llm=FakeLLM(ANALYSIS, PATCH, REVIEW),
        )
        await runner.aclose()

        async with database.transaction() as session:
            runs = (
                await session.scalars(
                    select(SandboxRun)
                    .where(SandboxRun.job_id == job_id)
                    .order_by(SandboxRun.created_at)
                )
            ).all()
            assert [run.phase for run in runs] == [
                SandboxPhase.INITIAL_TEST,
                SandboxPhase.PATCH_VERIFICATION,
            ]
            assert runs[0].exit_code == 1
            assert runs[1].exit_code == 0

            report = await session.scalar(select(PRReport).where(PRReport.job_id == job_id))
            assert report is not None
            assert report.patch_verified is True


class TestTheHostIsLeftAsItWasFound:
    """The Phase 10 gate, stated as one assertion over both scenarios.

    Containers and directories, counted before and after. A system that leaks either of them
    works perfectly in a test suite and fills a 1 GB host in a week.
    """

    async def test_nothing_accumulates_across_consecutive_runs(
        self, database: Database, runner: DockerRunner, config: Settings, tmp_path: pathlib.Path
    ) -> None:
        containers_before = our_containers()
        workspaces = pathlib.Path(config.workspace_root)
        before = await asyncio.to_thread(_entries, workspaces)

        green = a_green_repository(tmp_path)
        broken = a_broken_repository(tmp_path)
        for source, llm in (
            (green, FakeLLM(REVIEW)),
            (broken, FakeLLM(ANALYSIS, PATCH, REVIEW)),
            (green, FakeLLM(REVIEW)),
        ):
            _outcome, _github, fetcher, deps, _job = await run_against(
                database, runner, config, source, llm=llm
            )
            assert not any(path.exists() for path in fetcher.paths)
            assert not any(path.exists() for path in deps.paths)
        await runner.aclose()

        assert our_containers() == containers_before
        after = await asyncio.to_thread(_entries, workspaces)
        assert after == before
