"""Alembic environment.

Configures async migrations and takes the SQLAlchemy metadata from the application models,
so the migration history and the runtime schema cannot drift apart.

Two deliberate choices:

* The database URL is read through validated settings rather than from `alembic.ini`, which
  keeps credentials out of version control and keeps `app.core.config` the only place the
  environment is read.
* Migrations use a `NullPool`. This is a one-shot process that runs before the API and
  worker start, and the 1 GB host shares a 20-connection budget: holding a pool open would
  spend connections the services need.
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.db.models import Base
from app.db.session import connect_args

config = context.config

if config.config_file_name is not None:
    # `disable_existing_loggers=False`, against the default. `fileConfig` otherwise disables
    # every logger the config does not name, and a disabled logger emits nothing ever again.
    # In a process that runs migrations and then does something else -- the test harness, or
    # any tool that upgrades a schema before serving -- that silently switches off the whole
    # application's logging. Migrations configure their own output; they do not get to
    # un-configure everyone else's.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _database_url() -> str:
    """The database to migrate.

    `alembic.ini` carries no URL, so this normally comes from validated settings. A
    programmatic caller may set one on the config object instead, which is how the test
    harness points migrations at its own database without touching the process environment
    or the settings cache.
    """
    return config.get_main_option("sqlalchemy.url") or get_settings().database_url


def _configure(**kwargs: object) -> None:
    """Shared comparison options.

    `compare_type` and `compare_server_default` are on because a silently-ignored column
    change is worse than a migration that needs editing.
    """
    context.configure(
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        **kwargs,  # type: ignore[arg-type]
    )


def run_migrations_offline() -> None:
    """Emit SQL without connecting, for reviewing a migration before it runs."""
    _configure(
        url=_database_url(),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    _configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = create_async_engine(
        _database_url(),
        poolclass=pool.NullPool,
        connect_args=connect_args("migrate"),
    )
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
