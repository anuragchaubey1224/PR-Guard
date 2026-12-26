"""Removing what a killed process could not.

Boundary: a periodic sweep over the two things a job leaves on a host -- a container and a
workspace directory. Owns no cleanup logic of its own for the happy path; every stage already
removes what it made in a `finally`.

Which is exactly why this exists. A `finally` does not run when the process is killed, and a
worker on a one-gigabyte host that accumulates one 256 MB container and one checkout per
crashed job stops being able to run anything at all. The sweep is the answer to `SIGKILL`,
not to ordinary failure.

It runs at startup and then on a timer. At startup because that is the moment after a crash,
when there is certainly something to find and nothing running that could own it.
"""

import asyncio
import logging
import pathlib
import shutil
import time
from typing import Final

from app.core.config import Settings
from app.core.exceptions import DockerUnavailableError
from app.sandbox.docker_runner import DockerRunner

logger = logging.getLogger(__name__)

PROTECTED_NAMES: Final = frozenset({".", "..", "lost+found"})
"""Entries a sweep never touches whatever their age."""


def _stale_workspaces(root: pathlib.Path, *, older_than_seconds: float) -> list[pathlib.Path]:
    """Job directories old enough that no running job can own them.

    Age is the only signal available. The worker does not keep a registry of live workspaces,
    and one built for this would be a second source of truth to get out of step with the
    filesystem -- in the direction that deletes a directory a job is using.

    The bound is generous for that reason: a directory younger than the job deadline is left
    alone, and the cost of that is one extra sweep.
    """
    if not root.is_dir():
        return []

    cutoff = time.time() - older_than_seconds
    stale: list[pathlib.Path] = []
    for entry in root.iterdir():
        if entry.name in PROTECTED_NAMES or not entry.is_dir():
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                stale.append(entry)
        except OSError:
            # Removed by its owner between listing and stat, which is the outcome this
            # function wanted anyway.
            continue
    return stale


async def sweep_workspaces(settings: Settings) -> int:
    """Remove stale job directories. Returns how many went."""
    root = pathlib.Path(settings.workspace_root)
    stale = await asyncio.to_thread(
        _stale_workspaces, root, older_than_seconds=settings.janitor_workspace_age_seconds
    )
    for directory in stale:
        await asyncio.to_thread(shutil.rmtree, directory, ignore_errors=True)
        logger.info("a stale workspace was removed", extra={"path": str(directory)})
    return len(stale)


async def sweep_once(settings: Settings, runner: DockerRunner) -> tuple[int, int]:
    """One pass over both. Returns the counts, for the log and for a test to assert.

    Docker being unreachable is not a reason to skip the directories. They are the larger
    share of the disk and the sweep that can run should.
    """
    workspaces = await sweep_workspaces(settings)

    containers = 0
    try:
        containers = await runner.remove_stale_containers(
            running_grace_seconds=settings.arq_job_timeout_seconds
        )
    except DockerUnavailableError:
        # Logged, not raised. The janitor is the thing that keeps a host usable; a janitor
        # that stops because one of its two jobs failed is worse than one that does the other.
        logger.warning("the container sweep could not run; Docker is unreachable")

    if workspaces or containers:
        logger.info("janitor swept", extra={"workspaces": workspaces, "containers": containers})
    return workspaces, containers


async def run_janitor(settings: Settings, runner: DockerRunner) -> None:
    """Sweep now, then every interval, for as long as the worker lives.

    Never exits on its own. Like the dispatcher, a janitor that dies quietly leaves a host
    filling up with nothing to say why, so every error is logged and the loop continues.
    Cancellation is the one way out, and it is allowed through untouched.
    """
    while True:
        try:
            await sweep_once(settings, runner)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("the janitor sweep failed")
        await asyncio.sleep(settings.janitor_interval_seconds)
