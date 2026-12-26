"""What Docker actually enforces, as opposed to what the runner asked for.

The unit tests assert the flags. These assert the consequences, and the two are not the same
test: a flag renamed between SDK versions passes there and fails here, and a restriction the
daemon silently ignores passes there and fails here too.

The Phase 5 gate lives in this file.
"""

import asyncio
import pathlib
import subprocess
from typing import Any

import pytest

from app.core.config import Settings
from app.core.enums import SandboxPhase, SuiteOutcome
from app.core.redaction import REDACTED, Redactor
from app.sandbox.docker_runner import LABEL_NAMESPACE, OWNER_LABEL, DockerRunner, Mount, RunSpec
from app.sandbox.pytest_run import classify, pytest_spec
from tests.docker.conftest import SANDBOX_IMAGE


def our_containers() -> set[str]:
    """Every container carrying our label, running or not."""
    result = subprocess.run(  # noqa: S603
        ["docker", "ps", "-aq", "--filter", f"label={OWNER_LABEL}={LABEL_NAMESPACE}"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return set(result.stdout.split())


@pytest.fixture
def runner(redactor: Redactor | None = None) -> DockerRunner:
    settings = Settings(_env_file=None, sandbox_image=SANDBOX_IMAGE)
    return DockerRunner(settings, redactor or Redactor(), asyncio.Semaphore(1))


def a_spec(command: tuple[str, ...], **overrides: Any) -> RunSpec:
    defaults: dict[str, Any] = {
        "image": SANDBOX_IMAGE,
        "command": command,
        "job_id": "docker-tier",
        "phase": SandboxPhase.INITIAL_TEST,
        "timeout_seconds": 60.0,
    }
    defaults.update(overrides)
    return RunSpec(**defaults)


class TestTheNetworkIsAbsent:
    async def test_a_connection_cannot_be_made(self, runner: DockerRunner) -> None:
        result = await runner.run(
            a_spec(
                (
                    "python",
                    "-c",
                    "import socket; socket.create_connection(('1.1.1.1', 80), 3)",
                )
            )
        )

        assert result.exit_code != 0
        assert "unreachable" in result.stderr.lower() or "network" in result.stderr.lower()

    async def test_there_is_no_interface_to_use(self, runner: DockerRunner) -> None:
        # `--network none` rather than an isolated network: an isolated network is still a
        # network, and a bridge with no route today may have one after someone reconfigures
        # the host.
        result = await runner.run(
            a_spec(
                (
                    "python",
                    "-c",
                    "import socket; print(socket.gethostbyname('pypi.org'))",
                )
            )
        )

        assert result.exit_code != 0


class TestTheFilesystemIsReadOnly:
    async def test_the_root_cannot_be_written(self, runner: DockerRunner) -> None:
        result = await runner.run(a_spec(("sh", "-c", "touch /etc/probe 2>&1 || echo REFUSED")))

        assert "Read-only file system" in result.stdout
        assert "REFUSED" in result.stdout

    async def test_a_mounted_source_tree_cannot_be_written(
        self, runner: DockerRunner, fixture_repository: pathlib.Path
    ) -> None:
        """A patch is applied on the host, where it can be reviewed, never from inside.

        A test that writes to its own tree is refused by the filesystem rather than quietly
        succeeding and leaving the next run to inherit whatever it wrote.
        """
        (fixture_repository / "existing.py").write_text("x = 1\n")

        result = await runner.run(
            a_spec(
                ("sh", "-c", "touch /workspace/written.py 2>&1 || echo REFUSED"),
                mounts=(Mount(source=str(fixture_repository), target="/workspace"),),
            )
        )

        assert "REFUSED" in result.stdout
        assert not (fixture_repository / "written.py").exists()

    async def test_tmp_is_writable_but_nothing_there_can_run(self, runner: DockerRunner) -> None:
        # A read-only root is half an answer: without noexec a test writes a binary to /tmp
        # and executes it.
        result = await runner.run(
            a_spec(("sh", "-c", "cp /bin/true /tmp/t && /tmp/t 2>&1 || echo NOEXEC"))
        )

        assert "NOEXEC" in result.stdout
        assert "Permission denied" in result.stdout


class TestTheProcessIsUnprivileged:
    async def test_it_runs_as_the_images_user(self, runner: DockerRunner) -> None:
        result = await runner.run(a_spec(("id", "-u")))

        assert result.stdout.strip() == "10001"

    async def test_it_cannot_gain_privileges(self, runner: DockerRunner) -> None:
        # Every capability dropped, so even a setuid binary gets nothing.
        result = await runner.run(a_spec(("sh", "-c", "su root -c id 2>&1 || echo REFUSED")))

        assert "REFUSED" in result.stdout


class TestResourceLimits:
    async def test_running_out_of_memory_is_reported_as_that(self, runner: DockerRunner) -> None:
        """Not as a failing test suite.

        A process killed by the kernel exits 137, and so does one killed by any other
        SIGKILL. Only the daemon's own flag separates them, and the difference decides
        whether the report blames the pull request or the sandbox.
        """
        result = await runner.run(a_spec(("python", "-c", "x = bytearray(400 * 1024 * 1024)")))

        assert result.oom_killed is True
        assert classify(result).outcome is SuiteOutcome.OUT_OF_MEMORY
        assert classify(result).worth_repairing is False

    async def test_a_run_that_overstays_is_killed(self, runner: DockerRunner) -> None:
        result = await runner.run(a_spec(("sleep", "120"), timeout_seconds=2.0))

        assert result.timed_out is True
        assert result.exit_code == -1
        assert result.duration_seconds < 30
        assert classify(result).outcome is SuiteOutcome.TIMED_OUT


class TestNothingIsLeftBehind:
    @pytest.mark.parametrize(
        "command",
        [
            ("sh", "-c", "exit 0"),
            ("sh", "-c", "exit 1"),
            ("sh", "-c", "kill -9 $$"),
        ],
    )
    async def test_the_container_count_returns_to_baseline(
        self, runner: DockerRunner, command: tuple[str, ...]
    ) -> None:
        before = our_containers()

        await runner.run(a_spec(command))

        assert our_containers() == before

    async def test_it_returns_to_baseline_after_a_timeout(self, runner: DockerRunner) -> None:
        before = our_containers()

        await runner.run(a_spec(("sleep", "120"), timeout_seconds=2.0))

        assert our_containers() == before

    async def test_it_returns_to_baseline_after_a_cancellation(self, runner: DockerRunner) -> None:
        # The job's deadline cancels the task mid-run. A container left running holds the
        # memory the next job needs.
        before = our_containers()
        task = asyncio.create_task(runner.run(a_spec(("sleep", "120"))))
        await asyncio.sleep(2.0)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert our_containers() == before


class TestAPlantedSecretDoesNotEscape:
    async def test_output_is_redacted_before_it_is_returned(self) -> None:
        """Redaction happens at capture, which is the only place it can.

        Redacting later means the unredacted text has already been written somewhere, and
        "somewhere" includes the database row the published comment is built from.
        """
        token = "ghs_" + "Z" * 36
        redactor = Redactor()
        redactor.add_secret(token)
        settings = Settings(_env_file=None, sandbox_image=SANDBOX_IMAGE)
        runner = DockerRunner(settings, redactor, asyncio.Semaphore(1))

        result = await runner.run(a_spec(("sh", "-c", f"echo 'the suite printed {token}'")))

        assert token not in result.stdout
        assert REDACTED in result.stdout

    async def test_a_credential_nobody_registered_is_still_removed(self) -> None:
        # A key a repository prints from its own `.env` was never registered here. Only its
        # shape gives it away.
        settings = Settings(_env_file=None, sandbox_image=SANDBOX_IMAGE)
        runner = DockerRunner(settings, Redactor(), asyncio.Semaphore(1))
        planted = "AKIAIOSFODNN7EXAMPLE"

        result = await runner.run(a_spec(("sh", "-c", f"echo 'aws_key={planted}'")))

        assert planted not in result.stdout
        assert REDACTED in result.stdout


class TestThePhaseGate:
    """A green fixture passes, a red one fails deterministically, and a networked one does
    not get to pretend it worked."""

    async def test_a_passing_fixture_repository_passes(
        self, runner: DockerRunner, fixture_repository: pathlib.Path, empty_deps: pathlib.Path
    ) -> None:
        (fixture_repository / "test_green.py").write_text(
            "def test_arithmetic():\n    assert 2 + 2 == 4\n"
        )

        run = classify(
            await runner.run(
                pytest_spec(
                    Settings(_env_file=None, sandbox_image=SANDBOX_IMAGE),
                    job_id="green",
                    export_path=str(fixture_repository),
                    deps_path=str(empty_deps),
                    phase=SandboxPhase.INITIAL_TEST,
                )
            )
        )

        assert run.outcome is SuiteOutcome.PASSED
        assert "1 passed" in run.stdout

    async def test_a_failing_fixture_repository_fails_the_same_way_every_time(
        self, runner: DockerRunner, fixture_repository: pathlib.Path, empty_deps: pathlib.Path
    ) -> None:
        # Deterministically, which is what makes it worth spending a patch attempt on.
        (fixture_repository / "test_red.py").write_text(
            "def test_arithmetic():\n    assert 2 + 2 == 5\n"
        )
        spec = pytest_spec(
            Settings(_env_file=None, sandbox_image=SANDBOX_IMAGE),
            job_id="red",
            export_path=str(fixture_repository),
            deps_path=str(empty_deps),
            phase=SandboxPhase.INITIAL_TEST,
        )

        first = classify(await runner.run(spec))
        second = classify(await runner.run(spec))

        assert first.outcome is SuiteOutcome.FAILED
        assert second.outcome is first.outcome
        assert first.exit_code == second.exit_code == 1
        assert first.worth_repairing is True

    async def test_a_fixture_that_reaches_for_the_network_fails_fast(
        self, runner: DockerRunner, fixture_repository: pathlib.Path, empty_deps: pathlib.Path
    ) -> None:
        """Fails, and fails quickly.

        Quickly matters as much as failing: a suite that hangs on a connection attempt until
        the timeout spends the job's whole budget learning what it could have learned at once.
        """
        (fixture_repository / "test_net.py").write_text(
            "import urllib.request\n\n"
            "def test_fetch():\n"
            "    urllib.request.urlopen('http://example.invalid', timeout=5)\n"
        )

        run = classify(
            await runner.run(
                pytest_spec(
                    Settings(_env_file=None, sandbox_image=SANDBOX_IMAGE),
                    job_id="net",
                    export_path=str(fixture_repository),
                    deps_path=str(empty_deps),
                    phase=SandboxPhase.INITIAL_TEST,
                )
            )
        )

        assert run.outcome is SuiteOutcome.FAILED
        assert run.duration_seconds < 30

    async def test_an_empty_fixture_repository_is_not_called_a_failure(
        self, runner: DockerRunner, fixture_repository: pathlib.Path, empty_deps: pathlib.Path
    ) -> None:
        # pytest exits 5, which looks like a failure and is not one.
        (fixture_repository / "README.md").write_text("# nothing to run\n")

        run = classify(
            await runner.run(
                pytest_spec(
                    Settings(_env_file=None, sandbox_image=SANDBOX_IMAGE),
                    job_id="empty",
                    export_path=str(fixture_repository),
                    deps_path=str(empty_deps),
                    phase=SandboxPhase.INITIAL_TEST,
                )
            )
        )

        assert run.outcome is SuiteOutcome.NO_TESTS
        assert run.worth_repairing is False
