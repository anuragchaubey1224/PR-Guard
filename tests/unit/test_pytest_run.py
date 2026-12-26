"""The sandbox's test run, and what its result is taken to mean.

The classification is the part with teeth. A repair loop fed an out-of-memory kill invents a
reason for it, and a real test failure classed as infrastructure is retried three times and
never reported, so the flags are consulted before the exit code in both directions.
"""

from typing import Any

import pytest

from app.core.config import Settings
from app.core.enums import SandboxPhase, SuiteOutcome
from app.sandbox.docker_runner import NETWORKED_PHASES, RunResult
from app.sandbox.pytest_run import (
    DEPS_MOUNT,
    PYTEST_COMMAND,
    SANDBOX_UID,
    WORKSPACE_MOUNT,
    classify,
    pytest_spec,
)

pytestmark = pytest.mark.unit

TMPFS = "/tmp"  # noqa: S108 -- the container's tmpfs mount point, not a path on this host


def a_spec(phase: SandboxPhase = SandboxPhase.INITIAL_TEST, **overrides: Any) -> Any:
    settings = Settings(_env_file=None, sandbox_image="prguard-sandbox:test", **overrides)
    return pytest_spec(
        settings,
        job_id="job-1",
        export_path="/host/export",
        deps_path="/host/deps",
        phase=phase,
    )


def a_result(**overrides: Any) -> RunResult:
    defaults: dict[str, Any] = {
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "duration_seconds": 1.0,
    }
    defaults.update(overrides)
    return RunResult(**defaults)


class TestTheContainer:
    def test_both_mounts_are_read_only(self) -> None:
        """Including the source.

        A test that writes to its own tree is refused by the filesystem rather than quietly
        succeeding and leaving the next run to inherit whatever it wrote. A patch is applied
        on the host, where it can be reviewed, never by a process inside the sandbox.
        """
        spec = a_spec()

        assert {m.target: m.read_only for m in spec.mounts} == {
            WORKSPACE_MOUNT: True,
            DEPS_MOUNT: True,
        }

    def test_it_runs_as_the_images_own_user(self) -> None:
        # Unlike the dependency stages, which write to host directories and so run as the
        # worker's user. This one only reads.
        assert a_spec().user == SANDBOX_UID

    def test_it_starts_in_the_repository(self) -> None:
        assert a_spec().working_dir == WORKSPACE_MOUNT

    def test_it_never_has_a_network(self) -> None:
        for phase in (SandboxPhase.INITIAL_TEST, SandboxPhase.PATCH_VERIFICATION):
            assert phase not in NETWORKED_PHASES
            assert a_spec(phase).networked is False


class TestTheEnvironmentForAReadOnlyRoot:
    def test_the_installed_tree_is_on_the_path(self) -> None:
        assert a_spec().environment["PYTHONPATH"] == DEPS_MOUNT

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("PYTHONDONTWRITEBYTECODE", "1"),
            ("PYTHONPYCACHEPREFIX", TMPFS),
            ("HOME", TMPFS),
        ],
    )
    def test_everything_python_would_write_goes_to_the_tmpfs(self, name: str, value: str) -> None:
        """Three settings for one problem.

        The root filesystem is read-only, so anything Python would ordinarily write beside a
        source file or under a home directory has to go to the tmpfs or not happen at all.
        Without these, importing a module fails before a single test runs.
        """
        assert a_spec().environment[name] == value

    def test_output_is_unbuffered(self) -> None:
        # A buffered stream killed at a timeout loses exactly the part that says what was
        # happening when the clock ran out.
        assert a_spec().environment["PYTHONUNBUFFERED"] == "1"


class TestTheCommand:
    def test_the_cache_plugin_is_disabled(self) -> None:
        # pytest writes its cache next to the tests, which are mounted read-only.
        assert "-p" in PYTEST_COMMAND
        assert "no:cacheprovider" in PYTEST_COMMAND

    def test_it_is_identical_for_both_phases(self) -> None:
        # A verification run that differs from the run that found the failure cannot be said
        # to have verified anything.
        assert (
            a_spec(SandboxPhase.INITIAL_TEST).command
            == a_spec(SandboxPhase.PATCH_VERIFICATION).command
        )


class TestTheTimeouts:
    def test_the_first_run_uses_the_test_timeout(self) -> None:
        spec = a_spec(SandboxPhase.INITIAL_TEST, pytest_timeout_seconds=120.0)

        assert spec.timeout_seconds == 120.0

    def test_a_verification_uses_the_verify_timeout(self) -> None:
        spec = a_spec(SandboxPhase.PATCH_VERIFICATION, verify_timeout_seconds=90.0)

        assert spec.timeout_seconds == 90.0


class TestClassification:
    @pytest.mark.parametrize(
        ("exit_code", "expected"),
        [
            (0, SuiteOutcome.PASSED),
            (1, SuiteOutcome.FAILED),
            (2, SuiteOutcome.INFRASTRUCTURE),
            (3, SuiteOutcome.INFRASTRUCTURE),
            (4, SuiteOutcome.INFRASTRUCTURE),
            (5, SuiteOutcome.NO_TESTS),
        ],
    )
    def test_each_pytest_code(self, exit_code: int, expected: SuiteOutcome) -> None:
        # `5` in particular looks like a failure and is not one: a suite that collects nothing
        # collects nothing every time.
        assert classify(a_result(exit_code=exit_code)).outcome is expected

    def test_an_unrecognised_code_is_infrastructure(self) -> None:
        # pytest has five codes. Anything else came from the interpreter dying or the image
        # being wrong, and calling that a test failure spends a patch attempt on it.
        assert classify(a_result(exit_code=99)).outcome is SuiteOutcome.INFRASTRUCTURE

    def test_a_timeout_beats_the_exit_code(self) -> None:
        # A killed container reports 137, which is also what an ordinary failure-to-stop
        # reports. Reading the code first is how a timeout gets reported as a failing suite.
        run = classify(a_result(exit_code=137, timed_out=True))

        assert run.outcome is SuiteOutcome.TIMED_OUT

    def test_an_out_of_memory_kill_beats_the_exit_code(self) -> None:
        run = classify(a_result(exit_code=137, oom_killed=True))

        assert run.outcome is SuiteOutcome.OUT_OF_MEMORY

    def test_a_sigkill_that_was_neither_is_infrastructure(self) -> None:
        run = classify(a_result(exit_code=137))

        assert run.outcome is SuiteOutcome.INFRASTRUCTURE

    def test_the_output_is_carried_through_unchanged(self) -> None:
        run = classify(a_result(exit_code=1, stdout="1 failed", stderr="w", truncated=True))

        assert run.stdout == "1 failed"
        assert run.stderr == "w"
        assert run.truncated is True


class TestWhatIsWorthRepairing:
    def test_only_a_real_failure(self) -> None:
        """The distinction the whole repair loop depends on.

        A suite that ran out of memory or was killed mid-run says nothing about the code, and
        a model handed its output would invent a reason for it.
        """
        assert classify(a_result(exit_code=1)).worth_repairing is True

    @pytest.mark.parametrize(
        "result",
        [
            {"exit_code": 0},
            {"exit_code": 5},
            {"exit_code": 3},
            {"exit_code": 137, "oom_killed": True},
            {"exit_code": -1, "timed_out": True},
        ],
    )
    def test_nothing_else(self, result: dict[str, Any]) -> None:
        assert classify(a_result(**result)).worth_repairing is False

    @pytest.mark.parametrize(
        ("outcome", "deterministic"),
        [
            (SuiteOutcome.PASSED, True),
            (SuiteOutcome.FAILED, True),
            (SuiteOutcome.NO_TESTS, True),
            (SuiteOutcome.INFRASTRUCTURE, False),
            (SuiteOutcome.TIMED_OUT, False),
            (SuiteOutcome.OUT_OF_MEMORY, False),
        ],
    )
    def test_which_outcomes_say_something_about_the_code(
        self, outcome: SuiteOutcome, deterministic: bool
    ) -> None:
        assert outcome.is_deterministic is deterministic

    def test_every_outcome_is_accounted_for(self) -> None:
        # Asserted over the enum, so a value added later has to be placed deliberately rather
        # than falling into whichever branch happens to catch it.
        assert len(list(SuiteOutcome)) == 6
