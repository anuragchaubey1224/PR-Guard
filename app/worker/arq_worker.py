"""ARQ worker settings and process lifecycle.

Boundary: queue adapter configuration and shared-resource ownership. Runs one job at a time,
sets a job timeout above the global per-job deadline rather than relying on the default, owns
the in-process outbox dispatcher task, holds the global semaphore that allows only one
container anywhere at a time, and drains cleanly on shutdown.

Settings are built by a function and injected through ARQ's own `ctx`, so importing this
module reads no configuration and opens no connection. The worker process is started by
`main()`; there is no module-level settings class for the same reason there is no
module-level app in `app.main`.
"""

import asyncio
import contextlib
import logging
import signal
from collections.abc import MutableMapping
from typing import TYPE_CHECKING, Any, Final, cast

from arq import run_worker
from arq.connections import RedisSettings
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import ConfigurationError, DockerUnavailableError
from app.core.logging import configure_logging
from app.core.metrics import Metric, count, observe
from app.core.ports import JobQueue
from app.core.redaction import Redactor
from app.db import repositories as repo
from app.db.session import Database
from app.sandbox.docker_runner import DockerRunner
from app.worker.janitor import run_janitor
from app.worker.outbox_dispatcher import run_dispatcher

if TYPE_CHECKING:
    from app.worker.pipeline import Ports

logger = logging.getLogger(__name__)

WorkerCtx = MutableMapping[Any, Any]
"""ARQ hands every hook and task the same mutable mapping; these are our keys in it."""

APPLICATION_NAME: Final = "worker"

SETTINGS_KEY: Final = "prguard_settings"
DATABASE_KEY: Final = "prguard_database"
REDACTOR_KEY: Final = "prguard_redactor"
CONTAINER_SLOT_KEY: Final = "prguard_container_slot"
DISPATCHER_TASK_KEY: Final = "prguard_dispatcher_task"
HEARTBEAT_TASK_KEY: Final = "prguard_heartbeat_task"
JANITOR_TASK_KEY: Final = "prguard_janitor_task"
RUNNER_KEY: Final = "prguard_runner"
PORTS_KEY: Final = "prguard_ports"
DRAINING_KEY: Final = "prguard_draining"

QUEUE_KEY: Final = "redis"
"""ARQ's own key. It fills this before calling `on_startup`, which is what lets the
dispatcher be handed a queue client the worker already owns instead of opening a second one."""

WORKER_NAME: Final = "prguard-worker"
"""The name this process reports under. One row per name, so a second worker would need a
second name before its heartbeat meant anything."""

HEARTBEAT_INTERVAL_SECONDS: Final = 15.0
"""How often liveness is written.

Sets how stale the signal can be before anyone notices the worker has stopped. Short enough
that a missed minute is obvious, long enough that it is one small write per quarter minute."""

MAX_CONCURRENT_JOBS: Final = 1
"""One job at a time, globally.

The sandbox budget is 256 MB on a 1 GB host and is only ever spent once concurrently. Two
jobs would also mean two checkouts and two dependency trees on the same disk.
"""

MAX_CONCURRENT_CONTAINERS: Final = 1
"""The permit count for §1.6.

Separate from `MAX_CONCURRENT_JOBS` because one job starts several containers in sequence --
dependency materialization, the initial test run, each verification run -- and it is
container creation, not the job, that the memory budget constrains.
"""

KEEP_RESULT_SECONDS: Final = 300.0
"""How long a finished job's result stays in Redis.

Short deliberately. The durable record of what happened is the `pr_jobs` row and its report;
Redis holds 40 MB and is a dispatch queue, not an archive.
"""

HEALTH_CHECK_INTERVAL_SECONDS: Final = 30.0
"""How often ARQ writes its own health key.

Well under the hour ARQ defaults to, because this value sets how stale a worker's liveness
signal can be before anyone notices it has stopped.
"""


def _required(ctx: WorkerCtx, key: str, expected: type[Any], what: str) -> Any:
    value = ctx.get(key)
    if not isinstance(value, expected):
        raise ConfigurationError(f"the worker context carries no {what}")
    return value


def settings_of(ctx: WorkerCtx) -> Settings:
    """The configuration this worker was started with."""
    settings: Settings = _required(ctx, SETTINGS_KEY, Settings, "settings")
    return settings


def database_of(ctx: WorkerCtx) -> Database:
    """The engine this process owns, created once at startup."""
    database: Database = _required(ctx, DATABASE_KEY, Database, "database")
    return database


def redactor_of(ctx: WorkerCtx) -> Redactor:
    """The redactor shared with the logging handlers and the audit writer."""
    redactor: Redactor = _required(ctx, REDACTOR_KEY, Redactor, "redactor")
    return redactor


def container_slot_of(ctx: WorkerCtx) -> asyncio.Semaphore:
    """The permit that must be held while any container exists.

    Created at startup rather than at import, because a semaphore binds to the loop that is
    running when it is first awaited.
    """
    slot: asyncio.Semaphore = _required(
        ctx, CONTAINER_SLOT_KEY, asyncio.Semaphore, "container slot"
    )
    return slot


def runner_of(ctx: WorkerCtx) -> DockerRunner:
    """The process's one sandbox runner."""
    value = ctx.get(RUNNER_KEY)
    if not isinstance(value, DockerRunner):
        raise ConfigurationError("the worker context carries no sandbox runner")
    return value


def queue_of(ctx: WorkerCtx) -> JobQueue:
    """The queue client ARQ opened for this process."""
    queue = ctx.get(QUEUE_KEY)
    if queue is None:
        raise ConfigurationError("the worker context carries no queue client")
    return cast(JobQueue, queue)


async def run_heartbeat(
    database: Database, dispatcher: "asyncio.Task[None]", interval: float
) -> None:
    """Write this worker's liveness row until cancelled.

    Reports whether the dispatcher is still running alongside the timestamp, because "the
    worker is up" and "committed work is still reaching the queue" are different claims and
    only the second one matters to a job waiting in the outbox.

    Like the dispatcher, this loop does not end on an error. A database it cannot write to is
    exactly the moment its own silence would be most misleading, and the next pass may well
    succeed.
    """
    while True:
        try:
            async with database.transaction() as session:
                await repo.record_heartbeat(
                    session, worker_name=WORKER_NAME, dispatcher_alive=not dispatcher.done()
                )
                # The queue gauges ride along with the heartbeat rather than being exposed on
                # an endpoint. Depth and age are properties of the database at this instant,
                # so they need a query either way -- and putting that query behind the
                # readiness probe would have a liveness check cost six subqueries on a
                # connection from a pool of five. This runs on an interval, in a process that
                # already holds a session open for exactly this purpose.
                await _emit_queue_gauges(session)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("heartbeat failed")
        await asyncio.sleep(interval)


async def _emit_queue_gauges(session: AsyncSession) -> None:
    """Read both queues and write the numbers to the log.

    Age matters more than depth, and is the one more easily left out. Twenty queued jobs that
    arrived a second ago is a busy minute; one queued job that arrived an hour ago is an
    outage, and depth alone reports them identically.
    """
    gauges = await repo.read_queue_gauges(session)
    observe(Metric.QUEUE_UNDISPATCHED, gauges.undispatched_events, unit="events")
    observe(Metric.QUEUE_OLDEST_EVENT_AGE, gauges.oldest_event_age_seconds)
    observe(Metric.QUEUE_DEPTH, gauges.queued_jobs, unit="jobs")
    observe(Metric.QUEUE_OLDEST_JOB_AGE, gauges.oldest_queued_age_seconds)
    observe(Metric.JOBS_RUNNING, gauges.running_jobs, unit="jobs")
    if gauges.jobs_past_deadline:
        # Not a gauge worth graphing but an alert: a job past its deadline that is still
        # marked running means the worker that owned it did not publish and did not stop.
        count(Metric.JOBS_STUCK_PAST_DEADLINE, gauges.jobs_past_deadline)


async def _stop(task: "asyncio.Task[None] | None", what: str) -> None:
    """Cancel a background task and wait for it to actually finish.

    Waiting matters: a cancelled task that is still inside a transaction when the pool is
    disposed raises on a connection that has been taken away from it, which turns an orderly
    shutdown into a stack trace.
    """
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("%s failed on the way out", what)


async def startup(ctx: WorkerCtx) -> None:
    """Open what the whole process shares, once.

    Logging first, so engine construction and any failure after it are already structured and
    already redacted. No connection is opened here: a database that is briefly down should
    leave the worker running and retrying, not crash-loop it before it can report anything.
    """
    settings = settings_of(ctx)
    ctx[REDACTOR_KEY] = configure_logging(
        settings.log_level,
        secrets=_secret_values(settings),
    )
    ctx[DATABASE_KEY] = Database.create(settings, application_name=APPLICATION_NAME)
    ctx[CONTAINER_SLOT_KEY] = asyncio.Semaphore(MAX_CONCURRENT_CONTAINERS)
    # Built here so there is one Docker client per process and one holder of the slot. No
    # connection is attempted yet; the runner connects on first use.
    ctx[RUNNER_KEY] = DockerRunner(settings, redactor_of(ctx), container_slot_of(ctx))

    # The dispatcher lives inside this process rather than in a container of its own: one
    # worker is all a 1 GB host affords, and a second service for a one-second poll would cost
    # more memory than the work it does.
    draining = asyncio.Event()
    ctx[DRAINING_KEY] = draining
    _stop_claiming_on_a_signal(draining)
    dispatcher = asyncio.create_task(
        run_dispatcher(database_of(ctx), queue_of(ctx), settings, draining),
        name="prguard-dispatcher",
    )
    ctx[DISPATCHER_TASK_KEY] = dispatcher
    ctx[HEARTBEAT_TASK_KEY] = asyncio.create_task(
        run_heartbeat(database_of(ctx), dispatcher, HEARTBEAT_INTERVAL_SECONDS),
        name="prguard-heartbeat",
    )
    # Sweeping starts immediately rather than after the first interval. Startup is the moment
    # just after a crash: whatever the killed process left behind is there now, and nothing is
    # running that could still own it.
    ctx[JANITOR_TASK_KEY] = asyncio.create_task(
        run_janitor(settings, runner_of(ctx)), name="prguard-janitor"
    )

    # The pipeline's collaborators, built once. Per job they would mean a new HTTP pool and a
    # new Docker client every time, and none of them could be replaced in a test without
    # patching an import. Built behind a local import, because the provider SDK and the agent
    # graph are thirty megabytes this process does not need until a job arrives.
    #
    # Skipped when no model is configured, which `Settings` permits only in `local`. The
    # worker then starts, the dispatcher runs, and the first job that arrives fails on its
    # first line saying the model is not configured -- before a checkout or a container. A
    # worker that refused to start instead would be unusable for watching the queue work.
    if settings.llm_api_key is not None:
        ctx[PORTS_KEY] = _build_ports(ctx, settings)
    else:
        logger.warning("no model is configured; jobs will be refused")

    logger.info(
        "worker started",
        extra={
            "environment": settings.env.value,
            "max_jobs": MAX_CONCURRENT_JOBS,
            "job_timeout_seconds": settings.arq_job_timeout_seconds,
        },
    )


def _stop_claiming_on_a_signal(draining: asyncio.Event) -> None:
    """Set the flag the moment the process is asked to stop.

    ARQ waits `job_completion_wait` for the running job before it calls `on_shutdown`, so a
    flag set there would be set a minute too late: the dispatcher would spend the whole drain
    claiming work for a worker that is leaving. The handler is additive -- it sets the event
    and nothing else, leaving ARQ's own handler to run the drain -- because taking over the
    signal would be taking over the shutdown.

    Best effort: outside the main thread, and on a loop with no signal support, there is no
    handler to install and the flag is set by `shutdown` instead.
    """
    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM):
        try:
            previous = signal.getsignal(number)
            loop.add_signal_handler(number, _on_signal, draining, number, previous)
        except (NotImplementedError, RuntimeError, ValueError):
            logger.debug("no signal handler for %s; draining will begin at shutdown", number)


def _on_signal(draining: asyncio.Event, number: int, previous: object) -> None:
    """Set the flag, then let whoever had the signal have it."""
    draining.set()
    if callable(previous):
        previous(number, None)


async def shutdown(ctx: WorkerCtx) -> None:
    """Close what startup opened.

    ARQ has already waited `job_completion_wait` for the running job by the time this is
    called, so disposing the pool here cannot pull the connection out from under it.
    """
    # First, in case no signal handler could be installed. Setting an event twice is free,
    # and a dispatcher still claiming while the engine is disposed is not.
    draining = ctx.get(DRAINING_KEY)
    if isinstance(draining, asyncio.Event):
        draining.set()
    _release_signal_handlers()

    # Background tasks first, engine last. Both of them hold sessions from this pool.
    await _stop(ctx.get(JANITOR_TASK_KEY), "the janitor")
    await _stop(ctx.get(HEARTBEAT_TASK_KEY), "the heartbeat")
    await _stop(ctx.get(DISPATCHER_TASK_KEY), "the dispatcher")

    runner = ctx.get(RUNNER_KEY)
    if isinstance(runner, DockerRunner):
        await _leave_no_containers(runner)
        await runner.aclose()

    await _close_ports(ctx)

    database = ctx.get(DATABASE_KEY)
    if isinstance(database, Database):
        await database.dispose()
    logger.info("worker stopped")


def _release_signal_handlers() -> None:
    """Give the signals back to whoever had them.

    The handlers are installed on the running loop, which outlives this worker in an embedded
    or test process. Leaving them set would mean a later signal setting an event belonging to
    a worker that no longer exists.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # pragma: no cover -- shutdown always runs on a loop
        return
    for number in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.remove_signal_handler(number)


async def _leave_no_containers(runner: DockerRunner) -> None:
    """One last sweep, with no grace period.

    The periodic sweep spares anything younger than a job timeout, because a running
    container usually belongs to a running job. At shutdown that reasoning is inverted: ARQ
    has already waited for the job, so anything still running is an orphan, and leaving it
    would hold 256 MB of a 1 GB host until somebody notices.
    """
    try:
        removed = await runner.remove_stale_containers(running_grace_seconds=0)
    except DockerUnavailableError:
        # Logged, not raised. A worker that refused to stop because Docker was unreachable
        # would be a worker that cannot be restarted to fix Docker.
        logger.warning("could not sweep containers on the way out; Docker is unreachable")
        return
    if removed:
        logger.warning("removed containers left behind by the drain", extra={"count": removed})


def _secret_values(settings: Settings) -> tuple[str | None, ...]:
    """Everything the redactor scrubs. The same list the API registers."""
    return (
        settings.github_webhook_secret.get_secret_value()
        if settings.github_webhook_secret
        else None,
        settings.github_token.get_secret_value() if settings.github_token else None,
        settings.llm_api_key.get_secret_value() if settings.llm_api_key else None,
        settings.database_url,
        settings.redis_url,
    )


def worker_settings(settings: Settings | None = None) -> dict[str, Any]:
    """The keyword arguments ARQ builds its worker from.

    A dict rather than the conventional `WorkerSettings` class: ARQ accepts either, and a
    class would have to read configuration while this module was being imported.

    `max_tries` is the infrastructure retry budget plus the first attempt. Retries are a
    property of the job, not of the queue, and this is the ceiling the worker's own counter
    is allowed to reach -- ARQ must not go on retrying past it.
    """
    config = settings or get_settings()

    # Imported here, not at the top. `tasks` needs the context accessors from this module, so
    # at import time the two would be a cycle; by the time anyone builds worker arguments,
    # both modules exist.
    from app.worker.tasks import run_pr_job

    return {
        "functions": (run_pr_job,),
        "redis_settings": RedisSettings.from_dsn(config.redis_url),
        "on_startup": startup,
        "on_shutdown": shutdown,
        "max_jobs": MAX_CONCURRENT_JOBS,
        "job_timeout": config.arq_job_timeout_seconds,
        "max_tries": config.infra_retries_per_job + 1,
        "job_completion_wait": config.worker_drain_timeout_seconds,
        "keep_result": KEEP_RESULT_SECONDS,
        "health_check_interval": HEALTH_CHECK_INTERVAL_SECONDS,
        "ctx": {SETTINGS_KEY: config},
    }


def main() -> None:
    """The worker process entry point."""
    run_worker(worker_settings())


if __name__ == "__main__":
    main()


def ports_of(ctx: WorkerCtx) -> "Ports":
    """The pipeline's collaborators, as startup built them."""
    from app.worker.pipeline import Ports

    if PORTS_KEY not in ctx:
        raise ConfigurationError("the worker has no model configured, so it cannot review anything")
    found: Ports = _required(ctx, PORTS_KEY, Ports, "ports")
    return found


def _build_ports(ctx: WorkerCtx, settings: Settings) -> "Ports":
    """Assemble the adapters behind the pipeline's ports.

    Every one of them is constructed here and nowhere else, which is what makes the pipeline
    testable: a test hands it a `Ports` of fakes, and nothing inside reaches for a real client.
    """
    from app.agent.llm_client import AnthropicClient, JobBudget
    from app.sandbox.deps import DependencyStages
    from app.services.git_checkout import GitCheckout
    from app.services.github_client import GitHubClient
    from app.worker.pipeline import Ports

    github = GitHubClient(settings)
    return Ports(
        settings=settings,
        database=database_of(ctx),
        redactor=redactor_of(ctx),
        github=github,
        comments=github,
        fetcher=GitCheckout(settings, redactor_of(ctx)),
        dependencies=DependencyStages(settings, runner_of(ctx)),
        runner=runner_of(ctx),
        # One budget per process is wrong, and a per-job one is built by the pipeline. This
        # client exists so the HTTP pool is shared; the budget it carries is replaced.
        llm=AnthropicClient(settings, JobBudget.from_settings(settings)),
    )


async def _close_ports(ctx: WorkerCtx) -> None:
    """Close whatever the ports hold open, each independently.

    Independently because one failing close must not skip the others: a leaked HTTP pool and a
    leaked provider connection are both file descriptors this host counts.
    """
    holder = ctx.get(PORTS_KEY)
    if holder is None:
        return
    for name in ("github", "fetcher", "llm"):
        candidate = getattr(holder, name, None)
        closer = getattr(candidate, "aclose", None)
        if closer is None:
            continue
        try:
            await closer()
        except Exception:
            logger.exception("%s failed to close", name)
