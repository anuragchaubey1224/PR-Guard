"""The sweep that answers SIGKILL.

Every stage already removes what it made in a `finally`. A `finally` does not run when the
process is killed, and a worker on a one-gigabyte host that keeps one 256 MB container and
one checkout per crashed job stops being able to run anything at all.

The dangerous failure here is the opposite one: a sweep that removes something it did not
create, or a workspace a running job still owns. Most of these tests are about that.
"""

import asyncio
import pathlib
import time
from typing import Any

import pytest

from app.core.config import Settings
from app.core.exceptions import DockerUnavailableError
from app.sandbox.docker_runner import LABEL_NAMESPACE, OWNER_LABEL
from app.worker.janitor import _stale_workspaces, run_janitor, sweep_once, sweep_workspaces

pytestmark = pytest.mark.unit


class FakeRunner:
    def __init__(self, removed: int = 0, unreachable: bool = False) -> None:
        self._removed = removed
        self._unreachable = unreachable
        self.grace_seconds: float | None = None

    async def remove_stale_containers(self, *, running_grace_seconds: float) -> int:
        self.grace_seconds = running_grace_seconds
        if self._unreachable:
            raise DockerUnavailableError("no daemon")
        return self._removed


def settings_for(tmp_path: pathlib.Path, **overrides: Any) -> Settings:
    return Settings(_env_file=None, workspace_root=str(tmp_path / "workspaces"), **overrides)


def a_workspace(root: pathlib.Path, name: str, *, age_seconds: float) -> pathlib.Path:
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "export").mkdir(exist_ok=True)
    when = time.time() - age_seconds
    import os

    os.utime(path, (when, when))
    return path


class TestWhichWorkspacesAreStale:
    def test_an_old_one_is(self, tmp_path: pathlib.Path) -> None:
        root = tmp_path / "workspaces"
        old = a_workspace(root, "old-job", age_seconds=7_200)

        assert _stale_workspaces(root, older_than_seconds=3_600) == [old]

    def test_a_recent_one_is_not(self, tmp_path: pathlib.Path) -> None:
        """The bound is generous on purpose.

        Age is the only signal available: the worker keeps no registry of live workspaces, and
        one built for this would be a second source of truth to get out of step with the
        filesystem -- in the direction that deletes a directory a job is using.
        """
        root = tmp_path / "workspaces"
        a_workspace(root, "running-job", age_seconds=10)

        assert _stale_workspaces(root, older_than_seconds=3_600) == []

    def test_a_file_beside_the_directories_is_left_alone(self, tmp_path: pathlib.Path) -> None:
        root = tmp_path / "workspaces"
        root.mkdir(parents=True)
        stray = root / "notes.txt"
        stray.write_text("someone put this here")
        import os

        os.utime(stray, (0, 0))

        assert _stale_workspaces(root, older_than_seconds=1) == []
        assert stray.exists()

    def test_a_missing_root_is_not_an_error(self, tmp_path: pathlib.Path) -> None:
        # The first sweep happens at startup, possibly before any job has made the directory.
        assert _stale_workspaces(tmp_path / "never-created", older_than_seconds=1) == []

    async def test_stale_directories_are_removed(self, tmp_path: pathlib.Path) -> None:
        root = tmp_path / "workspaces"
        old = a_workspace(root, "old-job", age_seconds=7_200)
        fresh = a_workspace(root, "new-job", age_seconds=5)

        removed = await sweep_workspaces(settings_for(tmp_path))

        assert removed == 1
        assert not old.exists()
        assert fresh.exists()


class TestTheContainerSweepIsNarrow:
    def test_it_selects_by_our_label(self) -> None:
        """Never by age or image alone.

        A sweep over "old containers" or "containers from this image" is how a janitor
        eventually removes something it did not create -- including, on a developer's machine,
        something they were using.
        """
        assert OWNER_LABEL == "prguard.owner"
        assert LABEL_NAMESPACE == "prguard"

    async def test_a_running_container_is_given_the_job_timeout_as_grace(
        self, tmp_path: pathlib.Path
    ) -> None:
        # Past the job timeout no live job can still own one, because the deadline is shorter.
        runner = FakeRunner()
        settings = settings_for(tmp_path, arq_job_timeout_seconds=1_800.0)

        await sweep_once(settings, runner)  # type: ignore[arg-type]

        assert runner.grace_seconds == 1_800.0


class TestOnePassOverBoth:
    async def test_it_reports_what_it_removed(self, tmp_path: pathlib.Path) -> None:
        root = tmp_path / "workspaces"
        a_workspace(root, "one", age_seconds=7_200)
        a_workspace(root, "two", age_seconds=7_200)

        workspaces, containers = await sweep_once(
            settings_for(tmp_path),
            FakeRunner(removed=3),  # type: ignore[arg-type]
        )

        assert (workspaces, containers) == (2, 3)

    async def test_an_unreachable_daemon_does_not_stop_the_directories(
        self, tmp_path: pathlib.Path
    ) -> None:
        """A janitor that stops because one of its two jobs failed is worse than one that
        does the other. The directories are the larger share of the disk."""
        root = tmp_path / "workspaces"
        old = a_workspace(root, "old-job", age_seconds=7_200)

        workspaces, containers = await sweep_once(
            settings_for(tmp_path),
            FakeRunner(unreachable=True),  # type: ignore[arg-type]
        )

        assert workspaces == 1
        assert containers == 0
        assert not old.exists()


class TestTheLoop:
    async def test_it_sweeps_before_waiting(self, tmp_path: pathlib.Path) -> None:
        """Startup is the moment just after a crash.

        Whatever the killed process left behind is there now, and nothing is running that
        could still own it. Waiting an interval first means the host carries it meanwhile.
        """
        root = tmp_path / "workspaces"
        old = a_workspace(root, "left-behind", age_seconds=7_200)
        settings = settings_for(tmp_path, janitor_interval_seconds=3_600.0)

        task = asyncio.create_task(run_janitor(settings, FakeRunner()))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert not old.exists()

    async def test_a_failing_sweep_does_not_end_it(self, tmp_path: pathlib.Path) -> None:
        # A janitor that dies quietly leaves a host filling up with nothing to say why.
        class Exploding(FakeRunner):
            async def remove_stale_containers(self, *, running_grace_seconds: float) -> int:
                raise RuntimeError("the daemon said something unexpected")

        settings = settings_for(tmp_path, janitor_interval_seconds=0.01)
        task = asyncio.create_task(run_janitor(settings, Exploding()))  # type: ignore[arg-type]
        await asyncio.sleep(0.1)

        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_cancellation_is_the_one_way_out(self, tmp_path: pathlib.Path) -> None:
        settings = settings_for(tmp_path, janitor_interval_seconds=0.01)
        task = asyncio.create_task(run_janitor(settings, FakeRunner()))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)

        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
