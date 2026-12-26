"""Async SQLAlchemy engine and session factory lifecycle.

Boundary: resource construction and disposal, shared by the API and worker processes, with
a pool sized for a 1 GB host.

No module-level engine: a process builds a `Database` in its own startup path and disposes
it on shutdown, which keeps importing this module free of side effects and lets a test own
an independent instance.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings
from app.core.exceptions import DatabaseUnavailableError

POOL_MAX_OVERFLOW = 0
"""Never burst past the configured pool.

PostgreSQL is tuned to 20 connections on the target host and that budget is shared with the
worker and with migrations. Overflow would trade a bounded wait for `FATAL: sorry, too many
clients already`, which takes down the webhook acceptance path -- the one thing that must
stay available. Waiting is the better failure, so this is policy rather than a setting.
"""

POOL_RECYCLE_SECONDS = 1_800
"""Replace connections older than half an hour.

Idle connections are dropped by restarts, failovers and network middleboxes. Recycling turns
a would-be mid-query failure into a routine reconnect.
"""

PING_TIMEOUT_SECONDS = 2.0
"""Readiness must answer quickly or be treated as unready; an unbounded probe hangs a
container health check instead of failing it.
"""


def connect_args(application_name: str) -> dict[str, object]:
    """Driver arguments for one process.

    `application_name` reaches `pg_stat_activity`, so a connection can be attributed to the
    API, the worker or a migration when the shared connection budget is under pressure. The
    prefix keeps every PRGuard connection greppable among whatever else uses the database.
    """
    return {"server_settings": {"application_name": f"prguard-{application_name}"}}


@dataclass(frozen=True, slots=True)
class Database:
    """An engine, its session factory, and their lifecycle."""

    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]

    @classmethod
    def create(cls, settings: Settings, *, application_name: str) -> "Database":
        """Build an engine. No connection is opened until one is first needed."""
        engine = create_async_engine(
            settings.database_url,
            pool_size=settings.database_pool_size,
            max_overflow=POOL_MAX_OVERFLOW,
            pool_timeout=settings.database_pool_timeout_seconds,
            # One round-trip per checkout, in exchange for never handing a dead connection
            # to a caller. Worth it in a system whose retry policy depends on telling an
            # infrastructure failure apart from a real one.
            pool_pre_ping=True,
            pool_recycle=POOL_RECYCLE_SECONDS,
            connect_args=connect_args(application_name),
        )
        factory = async_sessionmaker(
            engine,
            # Without this, reading an attribute after commit triggers a refresh, which in
            # async code means I/O from a context that cannot await it.
            expire_on_commit=False,
        )
        return cls(engine=engine, sessionmaker=factory)

    async def dispose(self) -> None:
        """Close every pooled connection. Safe to call more than once."""
        await self.engine.dispose()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """A session with no transaction of its own.

        For reads and for callers that manage their own transaction boundaries. Nothing is
        committed implicitly.
        """
        async with self.sessionmaker() as session:
            yield session

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        """A session wrapped in one transaction: commit on success, roll back on error.

        This is the boundary the acceptance contract depends on -- a job and its outbox
        event are committed together or not at all.

        A connection-level failure is translated into the taxonomy, because what every
        caller needs to know first is whether retrying could work. The worker reads that
        from `InfrastructureError.retryable` and the API maps it to a 503; a raw driver
        exception would reach both as an unclassified fault.

        `OSError` is in the list because the asyncpg dialect does not wrap a failure to
        *establish* a connection: a refused port arrives as a bare `ConnectionRefusedError`,
        never as `OperationalError`. Catching only the SQLAlchemy errors leaves the most
        ordinary outage of all -- the database is not running -- unclassified. `ping()`
        catches it for the same reason.

        It is the one broad clause here, and it is accepted knowingly: an unrelated `OSError`
        raised inside a caller's block would be reported as a database outage. That reading is
        still closer to right than "fatal", and every caller of this method is doing database
        work inside it.

        Not `IntegrityError` or `ProgrammingError`, which are siblings of `OperationalError`
        rather than subclasses. Those report our own bugs -- a constraint we violated, a
        statement we got wrong -- and translating them would dress a defect up as a retryable
        outage.
        """
        try:
            async with self.sessionmaker() as session, session.begin():
                yield session
        except (OperationalError, InterfaceError, OSError) as exc:
            raise DatabaseUnavailableError("the database connection failed") from exc

    async def ping(self) -> None:
        """Verify the database answers, raising the taxonomy's infrastructure error.

        Readiness and the worker's health report both need a bounded answer rather than an
        exception shape that varies with the driver. The bound is internal and not a
        parameter: a caller that wants a different one wraps this in its own
        `asyncio.timeout`, which keeps the cancellation scope where the caller can see it.
        """
        try:
            async with asyncio.timeout(PING_TIMEOUT_SECONDS), self.session() as session:
                await session.execute(text("SELECT 1"))
        except (TimeoutError, SQLAlchemyError, OSError) as exc:
            raise DatabaseUnavailableError(
                "database did not answer",
                context={"timeout_seconds": PING_TIMEOUT_SECONDS},
            ) from exc
