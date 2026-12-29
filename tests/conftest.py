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
from typing import NoReturn
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.core import config
from app.core.config import Settings, get_settings
from app.db.session import Database

PROJECT_ROOT = pathlib.Path(__file__).parents[1]


@pytest.fixture(autouse=True)
def _ignore_a_developers_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may read the `.env` sitting in the working copy.

    Most of the suite already builds settings with `_env_file=None`, but
    `get_settings()` is the production entry point and reads the real file.
    That made the fast tier pass only while nobody had configured the project:
    create a `.env` to run the thing locally and two tests start failing, with
    an error about unknown variables that says nothing about why.

    The README promises `clone -> make test` with nothing configured. This keeps
    the promise true on the second day as well as the first.
    """
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    # The typo guard reads the file itself, through its own module-level default,
    # so detaching the settings source alone leaves it still reading the working copy.
    monkeypatch.setattr(config, "ENV_FILE", None)
    get_settings.cache_clear()


DEFAULT_DATABASE_URL = "postgresql+asyncpg://prguard:prguard@127.0.0.1:55433/prguard_test"
DEFAULT_REDIS_URL = "redis://127.0.0.1:56379/0"
"""Defaults match docker-compose.test.yml, including its deliberately non-default ports."""

SERVICES_MISSING = "backing services are not reachable at {url}; start them with `make services-up`"

REQUIRE_SERVICES = os.environ.get("PRGUARD_TEST_REQUIRE_SERVICES") == "1"
"""Turn a missing service from a skip into a failure.

Set in CI. A skip is right on a laptop, where not everyone keeps the services running, but
in CI it would mean the tier reports green while running nothing at all -- which is worse
than having no integration job, because it looks like coverage.
"""


def _services_unavailable(url: str, detail: str = "") -> NoReturn:
    message = SERVICES_MISSING.format(url=url) + detail
    if REQUIRE_SERVICES:
        pytest.fail(message, pytrace=False)
    pytest.skip(message, allow_module_level=True)


TIER_DIRECTORIES = {"integration": "integration", "docker": "docker"}
"""Which directory belongs to which marker. One mapping, so a new tier is one entry."""


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark everything under tests/integration and tests/docker by where it lives.

    Relying on each file to remember its marker means a forgotten one runs in the fast tier
    and fails for everybody with no services or no Docker.
    """
    roots = {
        marker: PROJECT_ROOT / "tests" / directory for marker, directory in TIER_DIRECTORIES.items()
    }
    for item in items:
        parents = pathlib.Path(str(item.path)).parents
        for marker, root in roots.items():
            if root in parents:
                item.add_marker(getattr(pytest.mark, marker))


@pytest.fixture(scope="session")
def expected_head() -> str:
    """The newest revision in `alembic/versions`, as Alembic resolves it.

    Computed rather than written down. A test that pinned the literal would have to be edited
    by every migration, and editing it is exactly how "the database is at head" quietly turns
    into "the database is at the revision someone last typed here".
    """
    script = ScriptDirectory.from_config(alembic_config(DEFAULT_DATABASE_URL))
    head = script.get_current_head()
    assert head is not None, "alembic/versions contains no revisions"
    return head


@pytest.fixture(scope="session")
def database_url() -> str:
    return os.environ.get("PRGUARD_TEST_DATABASE_URL", DEFAULT_DATABASE_URL)


@pytest.fixture(scope="session")
def redis_url() -> str:
    return os.environ.get("PRGUARD_TEST_REDIS_URL", DEFAULT_REDIS_URL)


def alembic_config(url: str) -> Config:
    """The project's own Alembic configuration, pointed at a given database."""
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", url)
    return config


def upgrade_to_head(url: str) -> None:
    """Bring a database to the current schema using the real migrations.

    Migrations rather than `create_all`, because a schema the migrations cannot produce is
    a schema production will never have.

    Synchronous on purpose: Alembic's env.py drives its own event loop, so callers inside a
    running loop hand this to a thread.
    """
    command.upgrade(alembic_config(url), "head")


def downgrade_to_base(url: str) -> None:
    """Unwind every revision, which is only safe on a database nothing else is using."""
    command.downgrade(alembic_config(url), "base")


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def postgres_available(database_url: str) -> None:
    """Skip the tier once, up front, if the server is not there.

    Its own fixture so that everything needing PostgreSQL depends on it -- a fixture that
    connects without this check reports a connection error instead of an actionable skip.
    """
    probe = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with probe.connect():
            pass
    except (OSError, DBAPIError) as error:
        _services_unavailable(database_url, f" ({type(error).__name__})")
    finally:
        await probe.dispose()


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def engine(database_url: str, postgres_available: None) -> AsyncIterator[AsyncEngine]:
    """One engine for the test session, with the schema migrated to head.

    `NullPool` because these tests open and discard connections freely and the server is
    configured with the production ceiling of 20; a pool held across the session would
    compete with the per-test connections for it.
    """
    created = create_async_engine(database_url, poolclass=NullPool)
    # Alembic's env.py drives its own event loop, so it runs in a thread rather than inside
    # this one.
    await asyncio.to_thread(upgrade_to_head, database_url)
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


@pytest.fixture
def database(engine: AsyncEngine) -> Database:
    """A `Database` over the test engine, for code that owns its own transactions.

    Built directly rather than through `Database.create`, which would need a full `Settings`
    and would open a second pool against the server's 20-connection ceiling. Tests using
    this commit for real and are responsible for their own cleanup.
    """
    return Database(
        engine=engine,
        sessionmaker=async_sessionmaker(engine, expire_on_commit=False),
    )


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def dedicated_database(database_url: str, postgres_available: None) -> AsyncIterator[str]:
    """A migrated database belonging to one test module, dropped when it finishes.

    For tests that commit for real, which rollback isolation cannot serve. Sharing the
    suite's database with those is worse than it looks: cleaning up afterwards deadlocks
    against an open `db_session`, and cleaning up beforehand leaves the last test's rows
    behind for every other file to trip over.

    Module scope rather than per test, so the migration runs once; a test that needs an empty
    table deletes rows on the way in.
    """
    name = f"prguard_module_{uuid4().hex[:12]}"
    admin = create_async_engine(database_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
        url = make_url(database_url).set(database=name).render_as_string(hide_password=False)
        try:
            await asyncio.to_thread(upgrade_to_head, url)
            yield url
        finally:
            async with admin.connect() as connection:
                await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        await admin.dispose()


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def dedicated_engine(dedicated_database: str) -> AsyncIterator[AsyncEngine]:
    """An engine on the module's own database, for reading back what the code committed."""
    created = create_async_engine(dedicated_database, poolclass=NullPool)
    try:
        yield created
    finally:
        await created.dispose()


@pytest_asyncio.fixture(loop_scope="session")
async def throwaway_database(database_url: str, postgres_available: None) -> AsyncIterator[str]:
    """A fresh, empty database of its own, dropped when the test ends.

    `downgrade base` removes every table, so a test that exercises it cannot run against the
    database the rest of the suite is using. The name is generated here rather than taken
    from any input, and `CREATE DATABASE` cannot run inside a transaction, hence AUTOCOMMIT.
    """
    name = f"prguard_throwaway_{uuid4().hex[:12]}"
    admin = create_async_engine(database_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
        try:
            # `str(URL)` masks the password as `***`, which is right for logs and wrong
            # for a connection string.
            yield make_url(database_url).set(database=name).render_as_string(hide_password=False)
        finally:
            async with admin.connect() as connection:
                # FORCE closes whatever is still attached; without it a leaked connection
                # leaves the database behind for the next run to collide with.
                await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        await admin.dispose()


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
        _services_unavailable(redis_url, f" ({error})")

    await client.flushdb()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.aclose()
