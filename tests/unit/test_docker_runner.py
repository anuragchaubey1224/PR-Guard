"""The container's shape, and what happens to it afterwards.

A fake client stands in for the daemon. That is enough for everything about *what is asked
for* -- the flags, the labels, the caps, the removal -- and nothing about whether Docker
honours it. The tests that check Docker actually enforces this are in the `docker` tier; both
are needed, because a flag silently renamed between SDK versions passes here and fails there.
"""

import asyncio
import dataclasses
import threading
import time
from typing import Any

import pytest

from app.core.config import Settings
from app.core.enums import SandboxPhase
from app.core.exceptions import ConfigurationError, DockerUnavailableError
from app.core.redaction import REDACTED, Redactor
from app.sandbox.docker_runner import (
    JOB_LABEL,
    NETWORKED_PHASES,
    OWNER_LABEL,
    PHASE_LABEL,
    DockerRunner,
    Mount,
    RunSpec,
)

pytestmark = pytest.mark.unit


class FakeContainer:
    def __init__(
        self,
        *,
        stdout: bytes = b"",
        stderr: bytes = b"",
        status_code: int = 0,
        oom: bool = False,
        hangs: bool = False,
    ) -> None:
        self._stdout = stdout
        self._stderr = stderr
        self._status_code = status_code
        self.attrs: dict[str, Any] = {"State": {"OOMKilled": oom}}
        # An event rather than a sleep. `asyncio.to_thread` threads are waited on at
        # interpreter shutdown, so a fake that sleeps thirty seconds adds thirty seconds to
        # the fast tier long after its test has passed. Killing the container is also what
        # ends the wait in reality.
        self._finished = threading.Event()
        self._hangs = hangs
        self.started = False
        self.killed = False
        self.removed_with: dict[str, Any] | None = None

    def start(self) -> None:
        self.started = True

    def wait(self) -> dict[str, int]:
        if self._hangs:
            # Blocks the worker thread the way a long-running container would, until the
            # runner kills it or the safety bound expires.
            self._finished.wait(timeout=5.0)
        return {"StatusCode": self._status_code}

    def logs(self, *, stdout: bool, stderr: bool, stream: bool, follow: bool) -> Any:
        payload = self._stdout if stdout else self._stderr
        # Returned in small pieces, because the capture is supposed to stop part-way through
        # a stream rather than measure it afterwards.
        return iter([payload[i : i + 16] for i in range(0, len(payload), 16)])

    def kill(self) -> None:
        self.killed = True
        self._finished.set()

    def reload(self) -> None:
        pass

    def remove(self, **kwargs: Any) -> None:
        self.removed_with = kwargs
        self._finished.set()


class FakeContainers:
    def __init__(self, container: FakeContainer) -> None:
        self._container = container
        self.created_with: dict[str, Any] | None = None

    def create(self, **kwargs: Any) -> FakeContainer:
        self.created_with = kwargs
        return self._container


class FakeClient:
    def __init__(self, container: FakeContainer) -> None:
        self.containers = FakeContainers(container)

    def close(self) -> None:
        pass


def a_spec(**overrides: Any) -> RunSpec:
    defaults: dict[str, Any] = {
        "image": "prguard-sandbox:test",
        "command": ("pytest", "-q"),
        "job_id": "job-1",
        "phase": SandboxPhase.INITIAL_TEST,
        "timeout_seconds": 5.0,
    }
    defaults.update(overrides)
    return RunSpec(**defaults)


def a_runner(
    container: FakeContainer, redactor: Redactor | None = None, **settings: Any
) -> tuple[DockerRunner, FakeClient]:
    client = FakeClient(container)
    runner = DockerRunner(
        Settings(_env_file=None, **settings),
        redactor or Redactor(),
        asyncio.Semaphore(1),
        client=client,
    )
    return runner, client


class TestTheRestrictions:
    async def test_the_whole_set_is_applied(self) -> None:
        """Every restriction, asserted together.

        Together rather than one per test on purpose: the set is the guarantee, and a reader
        has to be able to see all of it at once.
        """
        container = FakeContainer()
        runner, client = a_runner(container)

        await runner.run(a_spec())

        asked = client.containers.created_with
        assert asked is not None
        assert asked["network_mode"] == "none"
        assert asked["network_disabled"] is True
        assert asked["read_only"] is True
        assert asked["cap_drop"] == ["ALL"]
        assert asked["security_opt"] == ["no-new-privileges:true"]
        assert asked["privileged"] is False
        assert asked["pids_limit"] == 128
        assert asked["mem_limit"] == "256m"
        assert asked["memswap_limit"] == "256m"
        assert asked["cpu_quota"] == 50_000
        assert asked["cpu_period"] == 100_000

    async def test_memory_and_swap_are_the_same_number(self) -> None:
        # Without the swap limit a container capped at 256 MB simply moves into host swap,
        # and the cap stops meaning anything on a host that has any.
        container = FakeContainer()
        runner, client = a_runner(container, sandbox_memory="128m")

        await runner.run(a_spec())

        asked = client.containers.created_with
        assert asked is not None
        assert asked["mem_limit"] == asked["memswap_limit"] == "128m"

    async def test_tmp_is_writable_but_not_executable(self) -> None:
        # A read-only root is half an answer: without noexec a test writes a binary to /tmp
        # and runs it.
        container = FakeContainer()
        runner, client = a_runner(container, sandbox_tmpfs_size="32m")

        await runner.run(a_spec())

        asked = client.containers.created_with
        assert asked is not None
        options = asked["tmpfs"]["/tmp"]  # noqa: S108 -- the mount target, not a host path
        assert "rw" in options
        assert "noexec" in options
        assert "nosuid" in options
        assert "size=32m" in options

    async def test_mounts_are_read_only_unless_said_otherwise(self) -> None:
        container = FakeContainer()
        runner, client = a_runner(container)

        await runner.run(
            a_spec(
                mounts=(
                    Mount(source="/host/export", target="/workspace"),
                    Mount(source="/host/wheels", target="/wheels", read_only=False),
                )
            )
        )

        asked = client.containers.created_with
        assert asked is not None
        assert [m["ReadOnly"] for m in asked["mounts"]] == [True, False]

    def test_a_mount_defaults_to_read_only(self) -> None:
        # Every mount in this system is read-only but the two the dependency stages write to,
        # and a writable mount meant to be read-only is not something downstream would notice.
        assert Mount(source="/a", target="/b").read_only is True


class TestTheNetwork:
    def test_there_is_no_way_to_ask_for_one(self) -> None:
        """Network is derived from the phase, not passed in.

        A field would make "no network" a default to be overridden, and the guarantee this
        whole design rests on would be one keyword argument away from gone.
        """
        fields = {field.name for field in dataclasses.fields(RunSpec)}

        assert not fields & {"network", "networked", "network_mode", "network_disabled"}

    def test_only_the_download_phase_gets_one(self) -> None:
        # Trusted: only wheels are accepted, so pip executes no package code. It handles
        # untrusted data with a trusted tool, which is not the same as running untrusted code.
        assert set(NETWORKED_PHASES) == {SandboxPhase.DEPENDENCY_DOWNLOAD}

    @pytest.mark.parametrize(
        "phase",
        [p for p in SandboxPhase if p is not SandboxPhase.DEPENDENCY_DOWNLOAD],
    )
    def test_every_other_phase_is_networkless(self, phase: SandboxPhase) -> None:
        # Asserted over the enum, so a phase added later is networkless until someone puts it
        # in the set on purpose.
        assert a_spec(phase=phase).networked is False

    async def test_the_download_phase_is_created_with_a_network(self) -> None:
        container = FakeContainer()
        runner, client = a_runner(container)

        await runner.run(a_spec(phase=SandboxPhase.DEPENDENCY_DOWNLOAD))

        asked = client.containers.created_with
        assert asked is not None
        assert asked["network_mode"] == "bridge"
        assert asked["network_disabled"] is False


class TestTheLabels:
    async def test_the_container_is_labelled_for_the_janitor(self) -> None:
        # A `finally` does not run when the process is killed. The labels are what lets a
        # later sweep tell our leftovers from everything else on the host.
        container = FakeContainer()
        runner, client = a_runner(container)

        await runner.run(a_spec(job_id="abc-123", phase=SandboxPhase.PATCH_VERIFICATION))

        asked = client.containers.created_with
        assert asked is not None
        assert asked["labels"] == {
            JOB_LABEL: "abc-123",
            PHASE_LABEL: "patch_verification",
            OWNER_LABEL: "prguard",
        }


class TestCapture:
    async def test_output_is_returned(self) -> None:
        container = FakeContainer(stdout=b"3 passed\n", stderr=b"a warning\n")
        runner, _client = a_runner(container)

        result = await runner.run(a_spec())

        assert result.stdout == "3 passed\n"
        assert result.stderr == "a warning\n"
        assert result.truncated is False

    async def test_the_byte_cap_stops_the_read(self) -> None:
        # Stopped part-way rather than measured afterwards: reading it all to find out how
        # big it is is the mistake the webhook's body reader exists to avoid.
        container = FakeContainer(stdout=b"x" * 10_000)
        runner, _client = a_runner(container, captured_output_max_bytes=100)

        result = await runner.run(a_spec())

        assert len(result.stdout) <= 116
        assert result.truncated is True

    async def test_the_line_cap_stops_the_read(self) -> None:
        container = FakeContainer(stdout=b"line\n" * 5_000)
        runner, _client = a_runner(container, captured_output_max_lines=10)

        result = await runner.run(a_spec())

        assert result.truncated is True
        assert result.stdout.count("\n") < 100

    async def test_a_secret_is_redacted_at_capture_time(self) -> None:
        """5.7, where it has to happen.

        Redacting later means the unredacted text has already been written somewhere, and
        "somewhere" includes the database row that the report is built from.
        """
        redactor = Redactor()
        redactor.add_secret("ghs_a_token_that_leaked")
        container = FakeContainer(stdout=b"env says ghs_a_token_that_leaked here\n")
        runner, _client = a_runner(container, redactor)

        result = await runner.run(a_spec())

        assert "ghs_a_token_that_leaked" not in result.stdout
        assert REDACTED in result.stdout


class TestOutcomes:
    async def test_a_clean_run_succeeds(self) -> None:
        runner, _client = a_runner(FakeContainer(status_code=0))

        result = await runner.run(a_spec())

        assert result.exit_code == 0
        assert result.succeeded is True

    async def test_a_failing_run_reports_its_code(self) -> None:
        runner, _client = a_runner(FakeContainer(status_code=1))

        result = await runner.run(a_spec())

        assert result.exit_code == 1
        assert result.succeeded is False

    async def test_an_oom_kill_is_read_from_the_daemon(self) -> None:
        """Not guessed from the exit code.

        A process killed by the kernel's OOM killer exits 137, and so does one killed by any
        other SIGKILL. The difference decides whether the report says "your tests need more
        memory than the sandbox has" or "the sandbox was stopped".
        """
        runner, _client = a_runner(FakeContainer(status_code=137, oom=True))

        result = await runner.run(a_spec())

        assert result.oom_killed is True
        assert result.succeeded is False

    async def test_a_sigkill_that_was_not_an_oom_is_not_reported_as_one(self) -> None:
        runner, _client = a_runner(FakeContainer(status_code=137, oom=False))

        result = await runner.run(a_spec())

        assert result.oom_killed is False

    async def test_a_timeout_kills_the_container_and_reports_no_exit_code(self) -> None:
        # Inventing a plausible exit code would make a timeout indistinguishable from a test
        # failure, and the two call for different reports.
        container = FakeContainer(hangs=True)
        runner, _client = a_runner(container)

        result = await runner.run(a_spec(timeout_seconds=0.1))

        assert result.timed_out is True
        assert result.exit_code == -1
        assert container.killed is True


class TestTheContainerIsAlwaysRemoved:
    async def test_after_a_clean_run(self) -> None:
        container = FakeContainer()
        runner, _client = a_runner(container)

        await runner.run(a_spec())

        assert container.removed_with == {"force": True, "v": True}

    async def test_after_a_timeout(self) -> None:
        container = FakeContainer(hangs=True)
        runner, _client = a_runner(container)

        await runner.run(a_spec(timeout_seconds=0.1))

        assert container.removed_with is not None

    async def test_after_a_cancellation(self) -> None:
        # The job's deadline cancels the task mid-run. A container left behind holds the
        # memory the next job needs.
        container = FakeContainer(hangs=True)
        runner, _client = a_runner(container)
        task = asyncio.create_task(runner.run(a_spec(timeout_seconds=30)))
        await asyncio.sleep(0.05)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert container.removed_with is not None

    async def test_a_failure_to_remove_does_not_replace_the_real_result(self) -> None:
        # Raising from a `finally` would hide whatever actually happened.
        container = FakeContainer()
        container.remove = lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("busy"))  # type: ignore[method-assign]
        runner, _client = a_runner(container)

        result = await runner.run(a_spec())

        assert result.exit_code == 0


class TestTheSlot:
    async def test_only_one_container_runs_at_a_time(self) -> None:
        """§1.6, enforced here rather than remembered at every call site.

        Two 256 MB sandboxes on a gigabyte host leave nothing for PostgreSQL, so the limit is
        a property of the host and belongs where containers are created.
        """
        running = 0
        peak = 0

        class Counting(FakeContainer):
            def wait(self) -> dict[str, int]:
                nonlocal running, peak
                running += 1
                peak = max(peak, running)
                time.sleep(0.02)
                running -= 1
                return {"StatusCode": 0}

        slot = asyncio.Semaphore(1)
        runners = [
            DockerRunner(Settings(_env_file=None), Redactor(), slot, client=FakeClient(Counting()))
            for _ in range(4)
        ]

        await asyncio.gather(*(r.run(a_spec()) for r in runners))

        assert peak == 1

    async def test_the_slot_is_released_when_a_run_fails(self) -> None:
        slot = asyncio.Semaphore(1)
        container = FakeContainer()
        runner = DockerRunner(
            Settings(_env_file=None), Redactor(), slot, client=FakeClient(container)
        )

        with pytest.raises(ConfigurationError):
            await runner.run(a_spec(image=""))

        assert not slot.locked()


class TestConfigurationProblems:
    async def test_a_missing_image_is_reported_as_configuration(self) -> None:
        runner, _client = a_runner(FakeContainer())

        with pytest.raises(ConfigurationError) as caught:
            await runner.run(a_spec(image=""))

        assert caught.value.retryable is False

    async def test_an_unreachable_daemon_is_retryable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The worker should still start, serve /health/live, and fail the jobs that need a
        # sandbox -- not refuse to come up at all.
        import docker as docker_module

        def refuse() -> Any:
            raise docker_module.errors.DockerException("no socket")

        monkeypatch.setattr(docker_module, "from_env", refuse)
        runner = DockerRunner(Settings(_env_file=None), Redactor(), asyncio.Semaphore(1))

        with pytest.raises(DockerUnavailableError) as caught:
            await runner.run(a_spec())

        assert caught.value.retryable is True
