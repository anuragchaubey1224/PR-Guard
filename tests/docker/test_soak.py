"""Ten pull requests in a row, with the cost measured rather than assumed.

Not a benchmark. The question is narrower and more useful: does anything grow? A system that
leaks a container, a directory, a database connection or fifty megabytes per job works
perfectly in every other test in this project and fails on the host in a week.

So each run is measured and the series is checked for a trend. The absolute numbers are
recorded in the report this writes, because §4's figures were estimates and the point of this
file is to replace them with measurements.

Skipped unless `PRGUARD_SOAK=1`. It runs twenty-odd containers and takes a few minutes, which
is too much for every commit and not enough to leave to nobody.
"""

import asyncio
import contextlib
import dataclasses
import json
import os
import pathlib
import resource
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.core.config import Settings
from app.core.enums import JobState
from app.core.redaction import Redactor
from app.db.models import PRJob, SandboxRun
from app.db.session import Database
from app.sandbox.docker_runner import DockerRunner
from app.worker import pipeline
from tests.docker.conftest import SANDBOX_IMAGE
from tests.docker.test_end_to_end import (
    ANALYSIS,
    PATCH,
    REVIEW,
    EmptyDependencies,
    FakeGitHub,
    FakeLLM,
    RealDirectoryFetcher,
    a_broken_repository,
    a_green_repository,
    a_job_row,
    our_containers,
    real_ports,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        os.environ.get("PRGUARD_SOAK") != "1",
        reason="set PRGUARD_SOAK=1 to run the soak; it takes minutes and many containers",
    ),
]

RUNS = int(os.environ.get("PRGUARD_SOAK_RUNS", "10"))
REPORT = pathlib.Path(os.environ.get("PRGUARD_SOAK_REPORT", "/tmp/prguard-soak.json"))  # noqa: S108


@dataclass(frozen=True, slots=True)
class Sample:
    """What one run cost."""

    index: int
    scenario: str
    seconds: float
    rss_kib: int
    containers: int
    open_files: int
    workspace_entries: int


def _rss_kib() -> int:
    """This process's peak resident set, as the kernel reports it.

    `ru_maxrss` is a high-water mark, not a current reading, which is exactly the number that
    matters here: a leak shows as a mark that keeps rising, and a transient spike that the
    allocator returned does not hide behind an average.

    Linux reports kibibytes; macOS reports bytes. Normalised, because this suite is developed
    on one and deployed on the other.
    """
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return raw if os.uname().sysname == "Linux" else raw // 1024


def _open_files() -> int:
    """How many descriptors this process holds.

    A pool that grows by one connection per job, or a Docker client that is never closed,
    shows here long before it shows in memory.
    """
    with contextlib.suppress(Exception):
        return len(list(pathlib.Path(f"/proc/{os.getpid()}/fd").iterdir()))
    result = subprocess.run(  # noqa: S603
        ["/usr/sbin/lsof", "-p", str(os.getpid())],
        capture_output=True,
        text=True,
        check=False,
    )
    return max(0, len(result.stdout.splitlines()) - 1)


@pytest.fixture
def config() -> Settings:
    return Settings(_env_file=None, sandbox_image=SANDBOX_IMAGE)


@pytest.fixture
def runner(config: Settings) -> DockerRunner:
    return DockerRunner(config, Redactor(), asyncio.Semaphore(1))


async def one_run(
    database: Database,
    runner: DockerRunner,
    config: Settings,
    source: pathlib.Path,
    *,
    index: int,
    scenario: str,
    llm: FakeLLM,
) -> Sample:
    """One whole review, timed, with the host measured afterwards.

    Measured after the run rather than during it, because what is being looked for is what
    did not get cleaned up -- and the answer to that is only knowable once the run claims to
    be finished.
    """
    job_id = await a_job_row(database, "acme/soak")
    github = FakeGitHub()
    fetcher = RealDirectoryFetcher(source)
    dependencies = EmptyDependencies()

    started = time.monotonic()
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
            repository="acme/soak",
            pr_number=index,
            head_sha="a" * 40,
            base_sha="b" * 40,
        ),
        datetime.now(UTC) + timedelta(seconds=config.job_deadline_seconds),
    )
    elapsed = time.monotonic() - started

    assert outcome.state is JobState.SUCCEEDED, f"run {index} ended as {outcome.state}"
    assert not any(path.exists() for path in fetcher.paths)
    assert not any(path.exists() for path in dependencies.paths)

    workspaces = pathlib.Path(config.workspace_root)
    entries = await asyncio.to_thread(_entry_count, workspaces)
    return Sample(
        index=index,
        scenario=scenario,
        seconds=round(elapsed, 2),
        rss_kib=_rss_kib(),
        containers=len(our_containers()),
        open_files=_open_files(),
        workspace_entries=entries,
    )


def _entry_count(root: pathlib.Path) -> int:
    """What the workspace root holds. On a thread, because it touches the filesystem."""
    return len(list(root.iterdir())) if root.exists() else 0


class TestTenPullRequestsInARow:
    """The soak. One assertion per thing that could grow.

    Ten is not a load test -- it is the smallest number at which a per-job leak is visible
    above the noise of the first run, which always costs more than the rest because it is
    what imports the agent graph and opens the first connection.
    """

    async def test_nothing_grows_across_the_series(
        self, database: Database, runner: DockerRunner, config: Settings, tmp_path: pathlib.Path
    ) -> None:
        green = a_green_repository(tmp_path)
        broken = a_broken_repository(tmp_path)
        baseline_containers = our_containers()

        samples: list[Sample] = []
        for index in range(1, RUNS + 1):
            # Alternating, so the series covers both the cheap path and the expensive one.
            # Ten green runs would prove nothing about the repair loop, which is where the
            # second container and the three model calls are.
            repaired = index % 2 == 0
            samples.append(
                await one_run(
                    database,
                    runner,
                    config,
                    broken if repaired else green,
                    index=index,
                    scenario="repaired" if repaired else "green",
                    llm=FakeLLM(ANALYSIS, PATCH, REVIEW) if repaired else FakeLLM(REVIEW),
                )
            )
        await runner.aclose()

        _write_the_report(samples, config)

        # Containers: exactly the baseline, every time. Not "close to" -- a container is
        # either removed or it is not.
        assert our_containers() == baseline_containers
        assert {sample.containers for sample in samples} == {len(baseline_containers)}

        # Directories: nothing accumulates in the workspace root.
        assert len({sample.workspace_entries for sample in samples}) == 1

        # Descriptors: a pool that grows by one connection per job shows here long before it
        # shows in memory.
        #
        # The first two runs are excluded, not the first. Each scenario opens something the
        # first time it runs -- the green path opens the pool and the Docker client, the
        # repair path adds whatever the second container and the applier need -- and the
        # series alternates, so "settled" begins at the third. What this asserts is that
        # nothing opens anything *after* that, which is what a per-job leak would do.
        settled = [sample.open_files for sample in samples[2:]]
        assert max(settled) - min(settled) <= 2, f"descriptors drifted: {settled}"

        # Memory: measured over the same settled window, for the same reason. A leak of even
        # a megabyte a job would be 40 MB over a working day on a host with 320 MB spare.
        later = [sample.rss_kib for sample in samples[2:]]
        growth_mib = (later[-1] - later[0]) / 1024
        assert growth_mib < 16, f"resident memory grew {growth_mib:.1f} MiB across the series"

    async def test_every_run_is_recorded_in_the_database(
        self, database: Database, runner: DockerRunner, config: Settings, tmp_path: pathlib.Path
    ) -> None:
        """The rows are the deliverable, not the timings.

        A soak that left no audit trail would be a soak nobody could check afterwards, and
        the number of sandbox rows is how a silently skipped verification would show.
        """
        green = a_green_repository(tmp_path)
        before = await _count_rows(database)

        for index in range(1, 4):
            await one_run(
                database,
                runner,
                config,
                green,
                index=index,
                scenario="green",
                llm=FakeLLM(REVIEW),
            )
        await runner.aclose()

        after = await _count_rows(database)

        assert after["jobs"] - before["jobs"] == 3
        assert after["sandbox_runs"] - before["sandbox_runs"] == 3


async def _count_rows(database: Database) -> dict[str, int]:
    async with database.transaction() as session:
        return {
            "jobs": int(await session.scalar(select(func.count()).select_from(PRJob)) or 0),
            "sandbox_runs": int(
                await session.scalar(select(func.count()).select_from(SandboxRun)) or 0
            ),
        }


def _write_the_report(samples: list[Sample], config: Settings) -> None:
    """Write the measurements where a person can read them.

    §4's figures were estimates made before any of this existed. This file is what replaces
    them, so it writes the numbers rather than only asserting about their shape -- an
    assertion that passed tells nobody what the system actually costs.
    """
    green = [s for s in samples if s.scenario == "green"]
    repaired = [s for s in samples if s.scenario == "repaired"]
    report = {
        "recorded_at": datetime.now(UTC).isoformat(),
        "runs": len(samples),
        "sandbox_image": config.sandbox_image,
        "seconds": {
            "green_median": _median([s.seconds for s in green]),
            "repaired_median": _median([s.seconds for s in repaired]),
            "slowest": max(s.seconds for s in samples),
        },
        "peak_rss_mib": round(max(s.rss_kib for s in samples) / 1024, 1),
        "rss_growth_mib_once_settled": round((samples[-1].rss_kib - samples[2].rss_kib) / 1024, 1)
        if len(samples) > 2
        else 0.0,
        "open_files": {"first": samples[0].open_files, "last": samples[-1].open_files},
        # `asdict`, not `vars`: a slotted dataclass has no `__dict__`.
        "samples": [dataclasses.asdict(sample) for sample in samples],
    }
    REPORT.write_text(json.dumps(report, indent=2))
    print(f"\nsoak report written to {REPORT}")  # noqa: T201
    print(json.dumps({k: v for k, v in report.items() if k != "samples"}, indent=2))  # noqa: T201


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return round(ordered[middle], 2)
    return round((ordered[middle - 1] + ordered[middle]) / 2, 2)
