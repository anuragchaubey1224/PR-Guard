"""Worker configuration and process lifecycle.

The values here are the ones that decide whether a run is killed mid-flight, whether two
containers can exist at once, and whether a shutdown loses the job in progress. Each is
asserted against the setting it comes from rather than against a literal, because a literal
would still pass after someone changed the setting and not the wiring.
"""

import asyncio
import logging
from collections.abc import Iterator
from typing import Any

import pytest

import app.worker.arq_worker as worker_module
from app.core.config import Settings
from app.core.exceptions import ConfigurationError
from app.core.redaction import Redactor
from app.db.session import Database
from app.worker.arq_worker import (
    CONTAINER_SLOT_KEY,
    DATABASE_KEY,
    MAX_CONCURRENT_CONTAINERS,
    MAX_CONCURRENT_JOBS,
    REDACTOR_KEY,
    SETTINGS_KEY,
    WorkerCtx,
    container_slot_of,
    database_of,
    redactor_of,
    settings_of,
    shutdown,
    startup,
    worker_settings,
)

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


async def started(config: Settings | None = None) -> WorkerCtx:
    ctx: WorkerCtx = {SETTINGS_KEY: config or settings()}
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
