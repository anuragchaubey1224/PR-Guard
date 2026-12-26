"""The engine's configuration is a capacity contract, so it is asserted, not assumed.

PostgreSQL is tuned to 20 connections on the 1 GB host and that budget is shared by the
API, the worker and migrations. These tests pin the settings that keep a process inside its
share, and the mapping of a dead database onto the failure taxonomy.

Live queries need a real server and belong to the integration tier; everything here is
checked on an engine that never opens a connection.
"""

import pytest
from sqlalchemy.pool import QueuePool

from app.core.config import Settings
from app.core.exceptions import DatabaseUnavailableError
from app.db.session import (
    POOL_MAX_OVERFLOW,
    POOL_RECYCLE_SECONDS,
    Database,
    connect_args,
)

pytestmark = pytest.mark.unit

PASSWORD = "a-database-password"
UNREACHABLE = f"postgresql+asyncpg://prguard:{PASSWORD}@127.0.0.1:1/prguard"


def build(**overrides: object) -> Database:
    settings = Settings(_env_file=None, **overrides)  # type: ignore[arg-type]
    return Database.create(settings, application_name="test")


def pool_of(database: Database) -> QueuePool:
    """The engine's pool, narrowed: `engine.pool` is typed as the abstract base."""
    pool = database.engine.pool
    assert isinstance(pool, QueuePool)
    return pool


class TestEngineConstruction:
    def test_creating_opens_no_connection(self) -> None:
        # Construction must stay lazy: a process builds its engine during startup, before
        # the database is necessarily reachable.
        assert build(database_url=UNREACHABLE).engine is not None

    def test_pool_size_comes_from_settings(self) -> None:
        assert pool_of(build(database_pool_size=7)).size() == 7

    def test_pool_timeout_comes_from_settings(self) -> None:
        assert pool_of(build(database_pool_timeout_seconds=3.5))._timeout == 3.5

    def test_the_pool_never_bursts_past_its_budget(self) -> None:
        # Overflow would trade a bounded wait for "too many clients", which would take down
        # the webhook acceptance path -- the one thing that has to stay available.
        assert POOL_MAX_OVERFLOW == 0
        assert pool_of(build())._max_overflow == 0

    def test_connections_are_checked_before_use(self) -> None:
        # Without pre-ping, a connection dropped by a restart surfaces as a query error and
        # would be misread as a real failure rather than an infrastructure one.
        assert pool_of(build())._pre_ping is True

    def test_connections_are_recycled(self) -> None:
        assert pool_of(build())._recycle == POOL_RECYCLE_SECONDS

    def test_sessions_do_not_expire_on_commit(self) -> None:
        # Otherwise reading an attribute after commit triggers a refresh, which in async
        # code means I/O from a context that cannot await it.
        assert build().sessionmaker.kw["expire_on_commit"] is False

    def test_the_process_is_identifiable_in_pg_stat_activity(self) -> None:
        # SQLAlchemy merges connect_args at connection time and exposes no accessor for
        # them, so the content is asserted here and its arrival in pg_stat_activity is left
        # to the integration tier, which can query the server.
        assert connect_args("worker") == {"server_settings": {"application_name": "prguard-worker"}}

    def test_the_password_is_not_exposed_by_repr(self) -> None:
        # An engine can end up in a traceback or a log record, and the URL carries the
        # database password.
        assert PASSWORD not in repr(build(database_url=UNREACHABLE).engine)


class TestLifecycle:
    async def test_dispose_is_idempotent(self) -> None:
        database = build(database_url=UNREACHABLE)
        await database.dispose()
        await database.dispose()

    async def test_ping_reports_a_dead_database_as_infrastructure(self) -> None:
        # No server is needed: the connection is refused, which is the point. The failure
        # must arrive as the taxonomy's retryable class rather than as a driver-specific
        # exception that callers would have to recognise.
        database = build(database_url=UNREACHABLE)
        try:
            with pytest.raises(DatabaseUnavailableError) as caught:
                await database.ping()
        finally:
            await database.dispose()

        assert caught.value.retryable is True
        assert caught.value.consumes_attempt is False
