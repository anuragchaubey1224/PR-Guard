"""The fixtures themselves, checked before anything is built on them.

Rollback isolation is the assumption every later integration test rests on, so it is proved
here rather than assumed. The proof needs no ordering between tests: both tests below insert
the *same* delivery id, which is unique in the schema. If the first test's write survived,
the second would fail on the constraint.
"""

import pytest
from redis.asyncio import Redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import JobState
from app.db import repositories as repo
from app.db.models import OutboxEvent, PRJob

SHARED_DELIVERY_ID = "fixture-isolation-probe"


def a_job(delivery_id: str = SHARED_DELIVERY_ID) -> repo.NewJob:
    return repo.NewJob(
        delivery_id=delivery_id,
        event="pull_request",
        action="opened",
        repository_full_name="o/r",
        repository_id=1,
        pr_number=1,
        head_sha="a" * 40,
        base_sha="b" * 40,
    )


class TestSchema:
    async def test_the_database_is_migrated_to_head(
        self, db_session: AsyncSession, expected_head: str
    ) -> None:
        revision = await db_session.scalar(text("SELECT version_num FROM alembic_version"))
        assert revision == expected_head

    async def test_the_server_uses_the_production_connection_ceiling(
        self, db_session: AsyncSession
    ) -> None:
        # The pool takes no overflow because of this number; testing against the default of
        # 100 would leave that decision unexercised.
        assert await db_session.scalar(text("SHOW max_connections")) == "20"


class TestRollbackIsolation:
    """Both tests claim the same unique delivery id. Both can only pass if each is undone."""

    async def test_a_write_is_visible_inside_its_own_test(self, db_session: AsyncSession) -> None:
        created = await repo.create_job_with_outbox(db_session, a_job())
        assert created.created is True
        assert created.job.state is JobState.ACCEPTED
        assert await db_session.scalar(select(func.count()).select_from(OutboxEvent)) == 1

    async def test_the_previous_write_is_gone(self, db_session: AsyncSession) -> None:
        assert await repo.get_job_by_delivery_id(db_session, SHARED_DELIVERY_ID) is None
        # Would raise IntegrityError if the row above had been committed.
        created = await repo.create_job_with_outbox(db_session, a_job())
        assert created.created is True

    async def test_a_committed_transaction_is_still_rolled_back(
        self, db_session: AsyncSession
    ) -> None:
        # The code under test owns its transaction, exactly as a repository caller does.
        async with db_session.begin():
            await repo.create_job_with_outbox(db_session, a_job("committed-probe"))

        found = await repo.get_job_by_delivery_id(db_session, "committed-probe")
        assert found is not None, "a committed savepoint should be visible to its own test"

    async def test_the_committed_transaction_did_not_survive(
        self, db_session: AsyncSession
    ) -> None:
        assert await repo.get_job_by_delivery_id(db_session, "committed-probe") is None

    async def test_each_test_starts_with_an_empty_table(self, db_session: AsyncSession) -> None:
        assert await db_session.scalar(select(func.count()).select_from(PRJob)) == 0


class TestRedisFixture:
    KEY = "fixture-probe"

    async def test_the_database_starts_empty(self, redis_client: Redis) -> None:
        assert await redis_client.dbsize() == 0
        await redis_client.set(self.KEY, "written by the first test")

    async def test_the_previous_key_was_flushed(self, redis_client: Redis) -> None:
        assert await redis_client.get(self.KEY) is None
        assert await redis_client.dbsize() == 0

    async def test_persistence_is_disabled(self, redis_client: Redis) -> None:
        # No snapshot and no append-only file means no fork on save, which is what would
        # double this container's resident memory on the 1 GB host.
        config = await redis_client.config_get("save")
        assert config["save"] == ""
        appendonly = await redis_client.config_get("appendonly")
        assert appendonly["appendonly"] == "no"

    async def test_the_memory_ceiling_matches_the_capacity_plan(self, redis_client: Redis) -> None:
        config = await redis_client.config_get("maxmemory")
        assert int(config["maxmemory"]) == 48 * 1024 * 1024
        policy = await redis_client.config_get("maxmemory-policy")
        assert policy["maxmemory-policy"] == "noeviction"


def test_the_integration_marker_is_applied_automatically(request: pytest.FixtureRequest) -> None:
    """Everything in this directory is marked by the conftest hook, not by hand.

    Deliberately carries no marker of its own. If the hook stopped working this test would
    be collected into the fast tier, where the assertion below fails loudly -- whereas a
    hand-written marker here would pass whether the hook worked or not.
    """
    markers = {marker.name for marker in request.node.iter_markers()}
    assert "integration" in markers
