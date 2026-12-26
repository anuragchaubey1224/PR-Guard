"""Running a repository's tests, and reading what came back.

Boundary: builds the one `RunSpec` that executes code nobody here wrote, and turns its result
into a verdict the rest of the system can reason about.

Two separate jobs, kept in one module because they are two halves of the same question. The
spec is everything the sandbox needs in order to work at all with a read-only root. The
classification is what decides whether a failure is worth spending a patch attempt on, and
getting it wrong in either direction is expensive: a repair loop fed an out-of-memory kill
invents a reason for it, and a real test failure classed as infrastructure is retried three
times and never reported.
"""

import dataclasses
from typing import Final

from app.core.config import Settings
from app.core.enums import SandboxPhase, SuiteOutcome
from app.sandbox.docker_runner import Mount, RunResult, RunSpec

WORKSPACE_MOUNT: Final = "/workspace"
DEPS_MOUNT: Final = "/deps"
SANDBOX_UID: Final = "10001:10001"
"""The image's own user. Fixed here rather than read from the image, because the runner has
to state it before the container exists."""

SANDBOX_ENVIRONMENT: Final = {
    # The installed tree, mounted read-only. Not a virtual environment: there is nothing to
    # activate and nothing writable to activate it in.
    "PYTHONPATH": DEPS_MOUNT,
    # Three settings for one problem. The root filesystem is read-only, so anything Python
    # would ordinarily write beside a source file or under a home directory has to go to the
    # tmpfs or not happen at all. Without these, importing a module fails on a read-only
    # filesystem before a single test runs.
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONPYCACHEPREFIX": "/tmp",  # noqa: S108
    "HOME": "/tmp",  # noqa: S108
    # Output in order, and in full. A buffered stream that is killed at a timeout loses
    # exactly the part that says what was happening when the clock ran out.
    "PYTHONUNBUFFERED": "1",
    # Nothing the repository ships gets to pick the locale or the encoding.
    "LC_ALL": "C.UTF-8",
    "LANG": "C.UTF-8",
}

PYTEST_COMMAND: Final = (
    "python",
    "-m",
    "pytest",
    "-q",
    # pytest's cache is written next to the tests, which are mounted read-only. Disabling the
    # plugin is cleaner than pointing it somewhere writable: nothing here benefits from a
    # cache that lives for one container.
    "-p",
    "no:cacheprovider",
    # Plugins a repository happens to have installed are not loaded. Only what the image
    # provides runs, which keeps "the tests failed" from meaning "a plugin's hook raised".
    "-p",
    "no:randomly",
    "--color=no",
)
"""How pytest is invoked, identically for the first run and for every verification.

Identically on purpose: a verification run that differs from the run that found the failure
cannot be said to have verified anything.
"""

#: pytest's own exit codes, by what each one means for a review.
#: Documented rather than inferred -- `5` in particular looks like a failure and is not one.
PYTEST_EXIT_CODES: Final = {
    0: SuiteOutcome.PASSED,
    1: SuiteOutcome.FAILED,
    2: SuiteOutcome.INFRASTRUCTURE,  # interrupted
    3: SuiteOutcome.INFRASTRUCTURE,  # internal error
    4: SuiteOutcome.INFRASTRUCTURE,  # usage error
    5: SuiteOutcome.NO_TESTS,
}


@dataclasses.dataclass(frozen=True, slots=True)
class SuiteRun:
    """One pytest run, classified."""

    outcome: SuiteOutcome
    exit_code: int
    stdout: str
    stderr: str
    duration_seconds: float
    truncated: bool

    @property
    def passed(self) -> bool:
        return self.outcome is SuiteOutcome.PASSED

    @property
    def worth_repairing(self) -> bool:
        """Whether a patch attempt should be spent on this.

        Only a real failure. A passing suite needs no repair, and everything else either says
        nothing about the code or says the sandbox could not run it.
        """
        return self.outcome is SuiteOutcome.FAILED


def pytest_spec(
    settings: Settings,
    *,
    job_id: str,
    export_path: str,
    deps_path: str,
    phase: SandboxPhase,
) -> RunSpec:
    """The container that runs a repository's tests.

    Both mounts are read-only, including the source. A test that writes to its own tree is
    refused by the filesystem rather than quietly succeeding and leaving the next run to
    inherit whatever it wrote -- and a patch is applied on the host, where it can be reviewed,
    never by a process inside the sandbox.
    """
    timeout = (
        settings.verify_timeout_seconds
        if phase is SandboxPhase.PATCH_VERIFICATION
        else settings.pytest_timeout_seconds
    )
    return RunSpec(
        image=settings.sandbox_image or "",
        command=PYTEST_COMMAND,
        job_id=job_id,
        phase=phase,
        timeout_seconds=timeout,
        mounts=(
            Mount(source=export_path, target=WORKSPACE_MOUNT),
            Mount(source=deps_path, target=DEPS_MOUNT),
        ),
        environment=SANDBOX_ENVIRONMENT,
        working_dir=WORKSPACE_MOUNT,
        user=SANDBOX_UID,
    )


def classify(result: RunResult) -> SuiteRun:
    """Turn a container result into a verdict.

    The order matters. A timeout and an out-of-memory kill both arrive with an exit code that
    looks like something else -- a killed process reports 137, which is also what any other
    SIGKILL reports -- so the flags are consulted before the code. Reading the code first is
    how a sandbox that ran out of memory gets reported as a failing test suite.
    """
    if result.timed_out:
        outcome = SuiteOutcome.TIMED_OUT
    elif result.oom_killed:
        outcome = SuiteOutcome.OUT_OF_MEMORY
    else:
        # An unrecognised code is infrastructure rather than a failure. pytest has five codes;
        # anything else came from the interpreter dying or the image being wrong, and calling
        # that a test failure would spend a patch attempt on it.
        outcome = PYTEST_EXIT_CODES.get(result.exit_code, SuiteOutcome.INFRASTRUCTURE)

    return SuiteRun(
        outcome=outcome,
        exit_code=result.exit_code,
        stdout=result.stdout,
        stderr=result.stderr,
        duration_seconds=result.duration_seconds,
        truncated=result.truncated,
    )
