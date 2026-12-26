"""Worker configuration and process lifecycle.

The values here are the ones that decide whether a run is killed mid-flight, whether two
containers can exist at once, and whether a shutdown loses the job in progress. Each is
asserted against the setting it comes from rather than against a literal, because a literal
would still pass after someone changed the setting and not the wiring.
"""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Iterator
from typing import Any

import pytest

import app.worker.arq_worker as worker_module
from app.core.config import Settings
from app.core.exceptions import ConfigurationError, DockerUnavailableError
from app.core.redaction import Redactor
from app.db import repositories
from app.db.session import Database
from app.worker.arq_worker import (
    CONTAINER_SLOT_KEY,
    DATABASE_KEY,
    DISPATCHER_TASK_KEY,
    DRAINING_KEY,
    HEARTBEAT_TASK_KEY,
    MAX_CONCURRENT_CONTAINERS,
    MAX_CONCURRENT_JOBS,
    QUEUE_KEY,
    REDACTOR_KEY,
    RUNNER_KEY,
    SETTINGS_KEY,
    WORKER_NAME,
    WorkerCtx,
    container_slot_of,
    database_of,
    queue_of,
    redactor_of,
    run_heartbeat,
    settings_of,
    shutdown,
    startup,
    worker_settings,
)
from app.worker.outbox_dispatcher import run_dispatcher

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _restore_root_logging() -> Iterator[None]:
    """`startup` installs its own handlers; put the suite's back afterwards."""
    root = logging.getLogger()
    handlers = root.handlers[:]
    level = root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


class FakeQueue:
    """Stands in for the client ARQ puts in the context before calling startup."""

    async def enqueue_job(
        self, function: str, *args: object, _job_id: str | None = None
    ) -> object | None:
        return None


async def started(config: Settings | None = None) -> WorkerCtx:
    ctx: WorkerCtx = {SETTINGS_KEY: config or settings(), QUEUE_KEY: FakeQueue()}
    await startup(ctx)
    return ctx


class TestTheSettingsDict:
    def test_one_job_at_a_time(self) -> None:
        # The sandbox budget is spent once concurrently, and two jobs would also mean two
        # checkouts on the same disk.
        assert worker_settings(settings())["max_jobs"] == 1

    def test_the_queue_timeout_comes_from_configuration(self) -> None:
        config = settings(arq_job_timeout_seconds=2_000.0, job_deadline_seconds=1_000.0)

        assert worker_settings(config)["job_timeout"] == 2_000.0

    def test_the_queue_timeout_outlives_the_job_deadline(self) -> None:
        # If ARQ fires first the run is abandoned mid-flight and re-executed, instead of
        # publishing the honest partial report the deadline exists to produce.
        config = settings()
        built = worker_settings(config)

        assert built["job_timeout"] > config.job_deadline_seconds

    def test_retries_stop_at_the_jobs_own_budget(self) -> None:
        # The first attempt plus the infrastructure retries the job is allowed. ARQ must not
        # go on retrying past the counter the worker keeps.
        config = settings(infra_retries_per_job=3)

        assert worker_settings(config)["max_tries"] == 4

    def test_a_shutdown_waits_for_the_running_job(self) -> None:
        config = settings(worker_drain_timeout_seconds=45.0)

        assert worker_settings(config)["job_completion_wait"] == 45.0

    def test_the_queue_is_reached_at_the_configured_address(self) -> None:
        config = settings(redis_url="redis://127.0.0.1:6399/3")

        built = worker_settings(config)["redis_settings"]

        assert (built.host, built.port, built.database) == ("127.0.0.1", 6399, 3)

    def test_the_settings_travel_in_the_context(self) -> None:
        # How configuration reaches the hooks without this module reading it at import.
        config = settings()

        assert worker_settings(config)["ctx"][SETTINGS_KEY] is config

    def test_results_do_not_accumulate_in_redis(self) -> None:
        # 40 MB, and the durable record of a run is its row and its report.
        assert worker_settings(settings())["keep_result"] <= 600

    def test_liveness_is_reported_more_often_than_hourly(self) -> None:
        assert worker_settings(settings())["health_check_interval"] <= 60


class TestStartup:
    async def test_it_opens_what_the_process_shares(self) -> None:
        ctx = await started()
        try:
            assert isinstance(database_of(ctx), Database)
            assert isinstance(redactor_of(ctx), Redactor)
            assert isinstance(container_slot_of(ctx), asyncio.Semaphore)
        finally:
            await shutdown(ctx)

    async def test_it_opens_no_connection(self) -> None:
        # A database that is briefly down must leave the worker running and retrying.
        ctx = await started(settings(database_url="postgresql+asyncpg://no:no@127.0.0.1:1/absent"))

        try:
            assert isinstance(database_of(ctx), Database)
        finally:
            await shutdown(ctx)

    async def test_the_configured_secrets_are_registered_for_redaction(self) -> None:
        ctx = await started(settings(github_token="a-token-worth-hiding"))
        try:
            scrubbed = redactor_of(ctx).text("the value is a-token-worth-hiding here")
        finally:
            await shutdown(ctx)

        assert "a-token-worth-hiding" not in scrubbed


class TestTheContainerSlot:
    async def test_exactly_one_container_may_exist(self) -> None:
        """§1.6, asserted as behaviour rather than as a number.

        One job runs several containers in sequence -- dependency materialization, the
        initial test run, each verification run -- so it is creation that is guarded, and a
        second permit would put two 256 MB sandboxes on a 1 GB host at once.
        """
        ctx = await started()
        slot = container_slot_of(ctx)

        try:
            await slot.acquire()
            assert slot.locked()

            second = asyncio.create_task(slot.acquire())
            await asyncio.sleep(0)
            assert not second.done(), "a second container was admitted"

            slot.release()
            await asyncio.wait_for(second, timeout=1)
            assert second.done()
            slot.release()
        finally:
            await shutdown(ctx)

    def test_the_permit_count_is_one(self) -> None:
        assert MAX_CONCURRENT_CONTAINERS == 1
        assert MAX_CONCURRENT_JOBS == 1


class TestShutdown:
    async def test_the_engine_is_disposed(self) -> None:
        ctx = await started()
        pool_while_running = database_of(ctx).engine.pool

        await shutdown(ctx)

        assert database_of(ctx).engine.pool is not pool_while_running

    async def test_it_survives_a_context_startup_never_filled(self) -> None:
        # Shutdown runs even when startup failed part way, so it must not raise on its own.
        await shutdown({})


class TestTheContextAccessors:
    @pytest.mark.parametrize("accessor", [settings_of, database_of, redactor_of, container_slot_of])
    def test_a_missing_entry_is_a_wiring_fault(self, accessor: Any) -> None:
        # Not a silent `None` that fails three frames later inside a task.
        with pytest.raises(ConfigurationError):
            accessor({})

    def test_the_keys_do_not_collide_with_arqs_own(self) -> None:
        ours = {SETTINGS_KEY, DATABASE_KEY, REDACTOR_KEY, CONTAINER_SLOT_KEY}
        arqs = {"redis", "job_id", "job_try", "enqueue_time", "score"}

        assert ours.isdisjoint(arqs)


class TestTheEntryPoint:
    def test_importing_the_module_builds_nothing(self) -> None:
        # No module-level settings class, for the same reason there is no module-level app:
        # importing must read no configuration and open no connection.
        assert not hasattr(worker_module, "WorkerSettings")


class TestBackgroundTasks:
    async def test_startup_starts_the_dispatcher_and_the_heartbeat(self) -> None:
        # The dispatcher runs inside this process rather than a container of its own: one
        # worker is all a 1 GB host affords.
        ctx = await started()
        try:
            dispatcher = ctx[DISPATCHER_TASK_KEY]
            heartbeat = ctx[HEARTBEAT_TASK_KEY]
            assert not dispatcher.done()
            assert not heartbeat.done()
        finally:
            await shutdown(ctx)

    async def test_shutdown_stops_them_both(self) -> None:
        ctx = await started()

        await shutdown(ctx)

        assert ctx[DISPATCHER_TASK_KEY].done()
        assert ctx[HEARTBEAT_TASK_KEY].done()

    async def test_shutdown_waits_rather_than_only_cancelling(self) -> None:
        """A cancelled task still inside a transaction would meet a disposed pool.

        `cancel()` only requests; without the await, the engine goes away while the task is
        still unwinding and an orderly shutdown ends in a stack trace.
        """
        ctx = await started()
        tasks = [ctx[DISPATCHER_TASK_KEY], ctx[HEARTBEAT_TASK_KEY]]

        await shutdown(ctx)

        assert all(task.done() for task in tasks)
        assert database_of(ctx).engine.pool is not None

    async def test_a_missing_queue_client_is_a_wiring_fault(self) -> None:
        with pytest.raises(ConfigurationError):
            queue_of({})


class TestTheHeartbeat:
    async def _beat_once(
        self, monkeypatch: pytest.MonkeyPatch, *, dispatcher_done: bool, failing: bool = False
    ) -> list[dict[str, Any]]:
        written: list[dict[str, Any]] = []

        async def record(_session: object, **kwargs: Any) -> None:
            written.append(kwargs)
            if failing:
                raise OSError("the database went away")

        monkeypatch.setattr(repositories, "record_heartbeat", record)

        async def forever() -> None:
            await asyncio.sleep(3600)

        dispatcher: asyncio.Task[None] = asyncio.create_task(forever())
        if dispatcher_done:
            dispatcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await dispatcher

        # Built directly rather than through `startup`, which starts a heartbeat of its own:
        # its writes would arrive first and this test would be reading the wrong one.
        database = Database.create(settings(), application_name="heartbeat-test")
        try:
            beat = asyncio.create_task(run_heartbeat(database, dispatcher, 0.001))
            await asyncio.sleep(0.05)
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat
        finally:
            if not dispatcher.done():
                dispatcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatcher
            await database.dispose()
        return written

    async def test_it_reports_this_worker_as_alive(self, monkeypatch: pytest.MonkeyPatch) -> None:
        written = await self._beat_once(monkeypatch, dispatcher_done=False)

        assert written
        assert written[0] == {"worker_name": WORKER_NAME, "dispatcher_alive": True}

    async def test_a_dead_dispatcher_is_reported_as_such(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # "The worker is up" and "committed work is still reaching the queue" are different
        # claims, and only the second matters to a job waiting in the outbox.
        written = await self._beat_once(monkeypatch, dispatcher_done=True)

        assert written[0]["dispatcher_alive"] is False

    async def test_a_failed_write_does_not_end_the_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A database it cannot write to is exactly when its silence would mislead most.
        written = await self._beat_once(monkeypatch, dispatcher_done=False, failing=True)

        assert len(written) > 1


class TestTheDrain:
    """Stop claiming, finish what is running, leave nothing behind.

    The ordering is what makes this worth testing: ARQ waits `job_completion_wait` for the
    running job *before* it calls `on_shutdown`, so anything that waits for shutdown to act
    acts a minute too late.
    """

    async def test_the_flag_exists_from_startup(self) -> None:
        ctx = await started()
        try:
            assert isinstance(ctx[DRAINING_KEY], asyncio.Event)
            assert not ctx[DRAINING_KEY].is_set()
        finally:
            await shutdown(ctx)

    async def test_a_signal_stops_the_claiming_without_waiting_for_shutdown(self) -> None:
        """The whole point of the handler.

        Sent to this process, which is also what a container runtime sends on `docker stop`.
        The assertion is on the flag rather than on the dispatcher's exit, because the loop
        reads it at the top of its next pass and the test should not depend on the schedule.
        """
        ctx = await started()
        try:
            signal.raise_signal(signal.SIGTERM)
            # One loop turn is not enough: asyncio delivers signals through a wakeup pipe, so
            # the callback runs on a later iteration than the one that raised it.
            await asyncio.sleep(0.05)
            assert ctx[DRAINING_KEY].is_set()
        finally:
            await shutdown(ctx)

    async def test_the_dispatcher_stops_claiming_once_the_flag_is_set(self) -> None:
        """Returns, rather than being cancelled into it.

        A dispatcher that had to be cancelled might be cancelled mid-transaction; one that
        returns has finished its pass, and the rows it claimed are either enqueued or rolled
        back.
        """
        draining = asyncio.Event()
        database = Database.create(settings(), application_name="drain-test")
        task = asyncio.create_task(run_dispatcher(database, FakeQueue(), settings(), draining))
        await asyncio.sleep(0)

        draining.set()
        await asyncio.wait_for(task, timeout=5)

        assert task.done()
        assert not task.cancelled()
        await database.dispose()

    async def test_shutdown_sets_it_even_with_no_handler(self) -> None:
        """The fallback path, for a loop that cannot take signal handlers.

        Without it, a worker shut down by anything other than a signal -- a test, an embedded
        runner, a supervisor calling the coroutine -- would dispose the engine while the
        dispatcher was still opening transactions on it.
        """
        ctx = await started()
        ctx[DRAINING_KEY].clear()

        await shutdown(ctx)

        assert ctx[DRAINING_KEY].is_set()

    async def test_the_last_sweep_spares_nothing(self) -> None:
        """No grace period on the way out.

        The periodic sweep spares a container younger than a job timeout, because a running
        container usually belongs to a running job. By shutdown ARQ has already waited for
        the job, so anything still running is an orphan holding 256 MB of a 1 GB host.
        """
        ctx = await started()
        asked: list[float] = []

        async def _remove(*, running_grace_seconds: float) -> int:
            asked.append(running_grace_seconds)
            return 1

        runner = ctx[RUNNER_KEY]
        runner.remove_stale_containers = _remove

        await shutdown(ctx)

        assert asked == [0]

    async def test_an_unreachable_docker_does_not_stop_the_shutdown(self) -> None:
        """A worker that refused to stop could not be restarted to fix Docker."""
        ctx = await started()

        async def _remove(*, running_grace_seconds: float) -> int:
            raise DockerUnavailableError("no daemon")

        runner = ctx[RUNNER_KEY]
        runner.remove_stale_containers = _remove

        await shutdown(ctx)

        assert ctx[DATABASE_KEY] is not None
