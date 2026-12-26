"""Fixtures for the tiers that need real backing services.

The fast tier imports this file too, so nothing here connects to anything until a fixture
is actually requested. When a service is missing the tier skips with an instruction rather
than failing with a connection error, because "PostgreSQL is not running" is a setup
problem and should not read like a broken test.

Isolation is by rollback, not by cleanup. Each test runs inside a transaction on its own
connection, and that transaction is discarded afterwards, so a test cannot leave a row
behind for the next one and no table ever needs truncating. The session joins the outer
transaction with `create_savepoint`, which is what lets the code under test open and commit
its own transactions -- as every repository caller does -- without ending the one wrapping
the test.
"""

import asyncio
import os
import pathlib
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

PROJECT_ROOT = pathlib.Path(__file__).parents[1]

DEFAULT_DATABASE_URL = "postgresql+asyncpg://prguard:prguard@127.0.0.1:55433/prguard_test"
DEFAULT_REDIS_URL = "redis://127.0.0.1:56379/0"
"""Defaults match docker-compose.test.yml, including its deliberately non-default ports."""

SERVICES_MISSING = "backing services are not reachable at {url}; start them with `make services-up`"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark everything under tests/integration as integration.

    Relying on each file to remember the marker means a forgotten one runs in the fast tier
    and fails for everybody who has no services running.
    """
    integration_root = PROJECT_ROOT / "tests" / "integration"
    for item in items:
        if integration_root in pathlib.Path(str(item.path)).parents:
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def database_url() -> str:
    return os.environ.get("PRGUARD_TEST_DATABASE_URL", DEFAULT_DATABASE_URL)


@pytest.fixture(scope="session")
def redis_url() -> str:
    return os.environ.get("PRGUARD_TEST_REDIS_URL", DEFAULT_REDIS_URL)


def _upgrade_to_head(url: str) -> None:
    """Bring the test database to the current schema using the real migrations.

    Migrations rather than `create_all`, because a schema the migrations cannot produce is
    a schema production will never have.
    """
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    """One engine for the test session, with the schema migrated to head.

    `NullPool` because these tests open and discard connections freely and the server is
    configured with the production ceiling of 20; a pool held across the session would
    compete with the per-test connections for it.
    """
    created = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with created.connect():
            pass
    except (OSError, DBAPIError):
        await created.dispose()
        pytest.skip(SERVICES_MISSING.format(url=database_url), allow_module_level=True)

    # Alembic's env.py drives its own event loop, so it runs in a thread rather than inside
    # this one.
    await asyncio.to_thread(_upgrade_to_head, database_url)
    try:
        yield created
    finally:
        await created.dispose()


@pytest_asyncio.fixture(loop_scope="session")
async def db_session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session whose every write is rolled back when the test ends."""
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection,
            join_transaction_mode="create_savepoint",
            # Matches the application's sessionmaker: reading an attribute after commit
            # must not trigger a refresh, which in async code means I/O that cannot await.
            expire_on_commit=False,
        )
        try:
            yield session
        finally:
            await session.close()
            if transaction.is_active:
                await transaction.rollback()


@pytest_asyncio.fixture(loop_scope="session")
async def redis_client(redis_url: str) -> AsyncIterator[Redis]:
    """A Redis client against an empty database, emptied again afterwards.

    Redis has no transaction to roll back, so isolation here is a flush on both sides. The
    compose file gives the test instance its own container and port for exactly this reason.
    """
    client: Redis = Redis.from_url(redis_url, decode_responses=True)
    try:
        await client.ping()
    # `redis.exceptions.ConnectionError` is not the builtin of that name, so catching the
    # builtin here would let a refused connection surface as an error in every test.
    except (OSError, RedisError) as error:
        await client.aclose()
        pytest.skip(f"{SERVICES_MISSING.format(url=redis_url)} ({error})")

    await client.flushdb()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.aclose()
