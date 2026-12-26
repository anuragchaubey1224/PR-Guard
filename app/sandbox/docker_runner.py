"""The only module that talks to the Docker Engine.

Boundary: the narrow trusted interface that executes untrusted code. Creates a fresh
container per run with the full control set -- no network, memory and swap capped to the
same value so a sandbox cannot escape into host swap, bounded CPU and pid count, read-only
root, a bounded noexec tmpfs, all capabilities dropped, no new privileges -- labels it for
the janitor, captures output under byte and line caps with redaction applied at capture
time, enforces a wall-clock timeout, and force-removes the container in `finally`.

The Docker socket is never exposed inside a sandbox and secrets are never mounted or
injected. The Docker client is synchronous, so every call here must be driven off the event
loop and behind the worker's global one-container semaphore.
"""

import asyncio
import contextlib
import dataclasses
import logging
import re
import time
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from typing import Any, Final

from docker.errors import APIError, DockerException, ImageNotFound, NotFound

import docker
from app.core.config import Settings
from app.core.enums import SandboxPhase
from app.core.exceptions import (
    ConfigurationError,
    DockerUnavailableError,
    SandboxExecutionError,
)
from app.core.metrics import Metric, count
from app.core.redaction import Redactor

logger = logging.getLogger(__name__)

LABEL_NAMESPACE: Final = "prguard"
JOB_LABEL: Final = f"{LABEL_NAMESPACE}.job_id"
PHASE_LABEL: Final = f"{LABEL_NAMESPACE}.phase"
OWNER_LABEL: Final = f"{LABEL_NAMESPACE}.owner"
"""Labels the janitor looks for.

A container is removed in a `finally`, and a `finally` does not run when the process is
killed. The labels are what lets a later sweep tell our leftovers from everything else on the
host, which matters because the alternative -- removing containers by age or by image -- is
how a janitor eventually removes something it did not create.
"""

NETWORKED_PHASES: Final = frozenset({SandboxPhase.DEPENDENCY_DOWNLOAD})
"""The only phase that gets a network, derived from the phase rather than passed in.

Deliberately not a field on `RunSpec`. A boolean would make "no network" a default to be
overridden, and the one guarantee this whole design rests on would then be one keyword
argument away from being gone. Asking the phase means a new phase is networkless until
someone adds it to this set on purpose.

The download phase is trusted: only wheels are accepted, so pip executes no package code. It
handles untrusted data with a trusted tool, which is a different thing from running untrusted
code with a network.
"""

TMPFS_OPTIONS: Final = "rw,noexec,nosuid,nodev,size={size}"
"""A writable scratch that cannot be used to run anything.

`noexec` because a read-only root is only half an answer: without it, a test can write a
binary to /tmp and execute it. `nosuid` and `nodev` for the same reason -- they cost nothing
and each removes a way out.
"""

LOG_MAX_SIZE: Final = "4m"
"""What Docker itself is allowed to keep on disk.

The capture below bounds what this process reads; this bounds what the daemon writes. Without
it a test printing in a loop fills the host's disk whatever the reader does, and the host has
a gigabyte.
"""

STOP_TIMEOUT_SECONDS: Final = 5


@dataclasses.dataclass(frozen=True, slots=True)
class Mount:
    """One host path made visible inside the container.

    `read_only` defaults to True because every mount in this system is read-only except the
    two the dependency stages write to, and a writable mount that was meant to be read-only
    is not a mistake anything downstream would notice.
    """

    source: str
    target: str
    read_only: bool = True


@dataclasses.dataclass(frozen=True, slots=True)
class RunSpec:
    """Everything one container run is."""

    image: str
    command: tuple[str, ...]
    job_id: str
    phase: SandboxPhase
    timeout_seconds: float
    mounts: tuple[Mount, ...] = ()
    environment: Mapping[str, str] = dataclasses.field(default_factory=dict)
    working_dir: str = "/workspace"
    user: str | None = None

    @property
    def networked(self) -> bool:
        return self.phase in NETWORKED_PHASES


@dataclasses.dataclass(frozen=True, slots=True)
class RunResult:
    """What came back, bounded and redacted.

    `exit_code` is -1 when the container was killed before it could report one, which is the
    timeout case: there is no exit code for a process that was stopped mid-run, and inventing
    a plausible one would make a timeout indistinguishable from a test failure.
    """

    exit_code: int
    stdout: str
    stderr: str
    duration_seconds: float
    timed_out: bool = False
    oom_killed: bool = False
    truncated: bool = False

    @property
    def succeeded(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.oom_killed


class DockerRunner:
    """The one place a container is created, watched and removed.

    The Docker SDK is synchronous, so every call it makes goes through `asyncio.to_thread`:
    a blocking call here would stop the outbox dispatcher and the worker's own heartbeat for
    as long as a test suite takes to run.

    Holds the global container slot. One container at a time, process-wide, is §1.6, and it
    is a property of the host rather than of any one job -- two 256 MB sandboxes on a
    gigabyte host leave nothing for PostgreSQL.
    """

    def __init__(
        self,
        settings: Settings,
        redactor: Redactor,
        slot: asyncio.Semaphore,
        client: Any | None = None,
    ) -> None:
        self._settings = settings
        self._redactor = redactor
        self._slot = slot
        self._client = client

    async def client(self) -> Any:
        """Connect on first use, not at construction.

        A worker whose Docker socket is missing should start, serve `/health/live`, and fail
        the jobs that need a sandbox -- not refuse to come up at all.
        """
        if self._client is None:
            try:
                self._client = await asyncio.to_thread(docker.from_env)
            except DockerException as error:
                count(Metric.DOCKER_UNAVAILABLE, at="connect")
                raise DockerUnavailableError("the Docker daemon could not be reached") from error
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self._client.close)

    # ------------------------------------------------------------- the container's shape ---

    def _create_arguments(self, spec: RunSpec) -> dict[str, Any]:
        """Every restriction, in one place, applied to every run.

        Spelled out rather than assembled conditionally. A reader has to be able to see the
        whole set at once and a test has to be able to assert it, and both get harder as soon
        as a flag depends on a branch.
        """
        settings = self._settings
        return {
            "image": spec.image,
            "command": list(spec.command),
            "working_dir": spec.working_dir,
            "environment": dict(spec.environment),
            "user": spec.user,
            "labels": {
                JOB_LABEL: spec.job_id,
                PHASE_LABEL: spec.phase.value,
                OWNER_LABEL: LABEL_NAMESPACE,
            },
            # None means no network at all, not an isolated one: an isolated network is still
            # a network, and a bridge that happens to have no route today may have one after
            # someone reconfigures the host.
            "network_mode": "bridge" if spec.networked else "none",
            # Equal memory and swap. Without the swap limit a container capped at 256 MB of
            # memory simply moves into host swap, and the cap stops meaning anything on a
            # host that has any.
            "mem_limit": settings.sandbox_memory,
            "memswap_limit": settings.sandbox_memory,
            # Docker wants CPU quota in microseconds against a 100 ms period.
            "cpu_period": 100_000,
            "cpu_quota": int(settings.sandbox_cpus * 100_000),
            "pids_limit": settings.sandbox_pids_limit,
            "read_only": True,
            "tmpfs": {"/tmp": TMPFS_OPTIONS.format(size=settings.sandbox_tmpfs_size)},  # noqa: S108
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "privileged": False,
            "network_disabled": not spec.networked,
            "log_config": {"type": "json-file", "config": {"max-size": LOG_MAX_SIZE}},
            "mounts": [
                docker.types.Mount(
                    target=mount.target,
                    source=mount.source,
                    type="bind",
                    read_only=mount.read_only,
                )
                for mount in spec.mounts
            ],
            "detach": True,
        }

    # ------------------------------------------------------------------------ capture ---

    def _capture(self, container: Any, *, stderr: bool) -> tuple[str, bool]:
        """Read one stream under the byte and line caps. Runs in a thread.

        Streamed rather than fetched whole. `container.logs()` without `stream` returns
        everything the daemon kept, which is bounded by the log driver and still megabytes;
        reading it to measure it is the mistake the webhook's body reader exists to avoid.

        Redaction happens once, over the assembled text, rather than per chunk. A secret split
        across a chunk boundary would survive per-chunk redaction, and the window in which the
        unredacted text exists is this function's locals -- it never reaches a log, the
        database or a prompt.
        """
        limit_bytes = self._settings.captured_output_max_bytes
        limit_lines = self._settings.captured_output_max_lines
        chunks: list[bytes] = []
        total = 0
        lines = 0
        truncated = False

        stream: Iterator[bytes] = container.logs(
            stdout=not stderr, stderr=stderr, stream=True, follow=False
        )
        for chunk in stream:
            lines += chunk.count(b"\n")
            if total + len(chunk) > limit_bytes or lines > limit_lines:
                remaining = max(0, limit_bytes - total)
                chunks.append(chunk[:remaining])
                truncated = True
                break
            chunks.append(chunk)
            total += len(chunk)

        text = b"".join(chunks).decode("utf-8", errors="replace")
        return self._redactor.text(text), truncated

    # ---------------------------------------------------------------------------- run ---

    async def run(self, spec: RunSpec) -> RunResult:
        """Create, start, wait, capture, remove. One container, whatever happens.

        The slot is held across the whole run rather than only the start, because the thing
        being rationed is a running container's memory, not the act of creating one.
        """
        if not spec.image:
            raise ConfigurationError(
                "no image is configured for this phase", context={"phase": spec.phase.value}
            )

        async with self._slot:
            return await self._run_within_slot(spec)

    async def _run_within_slot(self, spec: RunSpec) -> RunResult:
        client = await self.client()
        started = time.monotonic()
        container: Any = None
        try:
            try:
                container = await asyncio.to_thread(
                    client.containers.create, **self._create_arguments(spec)
                )
            except ImageNotFound as error:
                raise ConfigurationError(
                    "the configured image is not present on this host",
                    context={"image": spec.image},
                ) from error
            except (APIError, DockerException) as error:
                raise DockerUnavailableError(
                    "the container could not be created", context={"phase": spec.phase.value}
                ) from error

            await asyncio.to_thread(container.start)
            timed_out, exit_code = await self._wait(container, spec)
            stdout, stdout_cut = await asyncio.to_thread(self._capture, container, stderr=False)
            stderr, stderr_cut = await asyncio.to_thread(self._capture, container, stderr=True)
            oom_killed = await self._was_oom_killed(container)

            result = RunResult(
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                duration_seconds=time.monotonic() - started,
                timed_out=timed_out,
                oom_killed=oom_killed,
                truncated=stdout_cut or stderr_cut,
            )
            logger.info(
                "sandbox run finished",
                extra={
                    "phase": spec.phase.value,
                    "job_id": spec.job_id,
                    "exit_code": result.exit_code,
                    "timed_out": result.timed_out,
                    "oom_killed": result.oom_killed,
                    "duration_seconds": round(result.duration_seconds, 3),
                },
            )
            return result
        finally:
            # Force-removed, with its anonymous volumes, whatever happened above -- including
            # a cancellation when the job's deadline passes. A container left running holds
            # the memory the next job needs.
            if container is not None:
                await self._remove(container, spec)

    async def _wait(self, container: Any, spec: RunSpec) -> tuple[bool, int]:
        """Wait out the clock, then kill.

        `asyncio.timeout` around the SDK's own wait rather than the SDK's `timeout=`: that
        one raises a `requests` read timeout, which is indistinguishable from the daemon
        being slow to answer.
        """
        try:
            async with asyncio.timeout(spec.timeout_seconds):
                status = await asyncio.to_thread(container.wait)
        except TimeoutError:
            logger.warning(
                "sandbox run exceeded its timeout",
                extra={
                    "phase": spec.phase.value,
                    "job_id": spec.job_id,
                    "timeout_seconds": spec.timeout_seconds,
                },
            )
            with contextlib.suppress(Exception):
                await asyncio.to_thread(container.kill)
            # No exit code: there is none for a process stopped mid-run, and inventing a
            # plausible one would make a timeout look like a test failure.
            return True, -1
        except (APIError, DockerException) as error:
            raise SandboxExecutionError(
                "waiting for the container failed", context={"phase": spec.phase.value}
            ) from error

        return False, int(status.get("StatusCode", -1))

    @staticmethod
    async def _was_oom_killed(container: Any) -> bool:
        """Ask the daemon, rather than guessing from the exit code.

        A process killed by the kernel's OOM killer exits with 137, and so does one killed by
        any other SIGKILL. Only `State.OOMKilled` tells them apart, and the difference decides
        whether the report says "your tests need more memory than the sandbox has" or "the
        sandbox was stopped".
        """
        with contextlib.suppress(Exception):
            await asyncio.to_thread(container.reload)
            state = container.attrs.get("State", {})
            return bool(state.get("OOMKilled", False))
        return False

    async def _remove(self, container: Any, spec: RunSpec) -> None:
        try:
            await asyncio.to_thread(container.remove, force=True, v=True)
        except NotFound:
            # Already gone, which is the desired state.
            return
        except Exception:
            # Never raised from a `finally`: it would replace the real failure with this one,
            # and a container the janitor will find is the lesser problem.
            logger.exception(
                "a sandbox container could not be removed",
                extra={"phase": spec.phase.value, "job_id": spec.job_id},
            )

    # -------------------------------------------------------------------- the sweep ---

    async def remove_stale_containers(self, *, running_grace_seconds: float) -> int:
        """Remove our leftovers, and only ours.

        The `finally` in `run` covers everything except the case it cannot: a killed process
        runs no `finally`, and a worker that was `SIGKILL`ed mid-run leaves a container holding
        the memory the next job needs.

        Selected by label, never by age or image alone. A sweep that removed "old containers"
        or "containers from this image" is how a janitor eventually removes something it did
        not create -- including, on a developer's machine, something they were using.

        A running container younger than the grace period is left alone: it may well belong to
        this process. Past it, no live job can still own one, because the job deadline is
        shorter.
        """
        client = await self.client()
        try:
            containers = await asyncio.to_thread(
                client.containers.list,
                all=True,
                filters={"label": f"{OWNER_LABEL}={LABEL_NAMESPACE}"},
            )
        except (APIError, DockerException) as error:
            raise DockerUnavailableError("the container list could not be read") from error

        removed = 0
        for container in containers:
            if not await self._is_stale(container, running_grace_seconds):
                continue
            with contextlib.suppress(NotFound, APIError, DockerException):
                await asyncio.to_thread(container.remove, force=True, v=True)
                removed += 1
                logger.info(
                    "a stale sandbox container was removed",
                    extra={
                        "container": container.id[:12],
                        "job_id": container.labels.get(JOB_LABEL),
                        "phase": container.labels.get(PHASE_LABEL),
                    },
                )
                # Counted separately from a normal teardown. Every container this system
                # starts is removed in a `finally`, so a forced removal means one escaped
                # that -- a crashed worker, or a bug. The count is how that becomes visible
                # rather than merely tidied up.
                count(Metric.SANDBOX_FORCED_REMOVAL, phase=container.labels.get(PHASE_LABEL))
        return removed

    @staticmethod
    async def _is_stale(container: Any, running_grace_seconds: float) -> bool:
        """A stopped container always, a running one only once nothing could still own it."""
        with contextlib.suppress(Exception):
            await asyncio.to_thread(container.reload)
        state = container.attrs.get("State", {})
        if state.get("Running") is not True:
            return True

        started = state.get("StartedAt")
        if not isinstance(started, str) or not started:
            # No start time to judge by. Left alone, because the cost of removing a container
            # that is still working is higher than the cost of leaving one behind.
            return False
        try:
            # Docker's timestamps carry nanoseconds, which `fromisoformat` will not read.
            began = datetime.fromisoformat(re.sub(r"\.(\d{6})\d+", r".\1", started))
        except ValueError:
            return False
        if began.tzinfo is None:
            began = began.replace(tzinfo=UTC)
        return (datetime.now(UTC) - began).total_seconds() > running_grace_seconds
