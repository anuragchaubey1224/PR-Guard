"""Migrations against a real server.

The unit tier reads the revision files as text. What it cannot tell you is whether they run,
whether `downgrade` can undo what `upgrade` did, and whether the schema they produce is the
schema the models describe. Those need PostgreSQL, and the last one is the check that keeps
the two from drifting: the models are the source the ORM uses at runtime, the migrations are
the source the database is built from, and nothing but this test ties them together.
"""

import asyncio

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.db.models import Base
from tests.conftest import downgrade_to_base, upgrade_to_head

EXPECTED_TABLES = set(Base.metadata.tables) | {"alembic_version"}


async def _table_names(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as connection:
        result = await connection.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        )
        return set(result.scalars().all())


async def _constraint_count(engine: AsyncEngine) -> int:
    async with engine.connect() as connection:
        return (
            await connection.scalar(
                text("""
                    SELECT count(*)
                    FROM pg_constraint c
                    JOIN pg_class t ON t.oid = c.conrelid
                    JOIN pg_namespace n ON n.oid = t.relnamespace
                    WHERE n.nspname = 'public' AND t.relname <> 'alembic_version'
                """)
            )
            or 0
        )


class TestUpgradeAndDowngrade:
    """The project's gate: `upgrade head` then `downgrade base`, both clean."""

    async def test_a_full_round_trip_leaves_nothing_behind(self, throwaway_database: str) -> None:
        engine = create_async_engine(throwaway_database, poolclass=NullPool)
        try:
            assert await _table_names(engine) == set(), "the database should start empty"

            await asyncio.to_thread(upgrade_to_head, throwaway_database)
            assert await _table_names(engine) == EXPECTED_TABLES
            # Named constraints are the reason downgrade can work at all: PostgreSQL would
            # otherwise invent names, and a migration cannot drop what it cannot name.
            assert await _constraint_count(engine) > 0

            await asyncio.to_thread(downgrade_to_base, throwaway_database)
            remaining = await _table_names(engine)
            assert remaining == {"alembic_version"}, (
                f"downgrade left tables behind: {sorted(remaining - {'alembic_version'})}"
            )
            assert await _constraint_count(engine) == 0

            # Upgrading again proves the downgrade left no half-dropped object that would
            # collide on the way back up.
            await asyncio.to_thread(upgrade_to_head, throwaway_database)
            assert await _table_names(engine) == EXPECTED_TABLES
        finally:
            await engine.dispose()

    async def test_the_head_revision_is_recorded(
        self, throwaway_database: str, expected_head: str
    ) -> None:
        engine = create_async_engine(throwaway_database, poolclass=NullPool)
        try:
            await asyncio.to_thread(upgrade_to_head, throwaway_database)
            async with engine.connect() as connection:
                recorded = await connection.scalar(text("SELECT version_num FROM alembic_version"))
            assert recorded == expected_head
        finally:
            await engine.dispose()

    def test_the_throwaway_database_is_not_the_suite_database(
        self, throwaway_database: str, database_url: str
    ) -> None:
        # If these ever matched, the downgrade above would drop the schema every other
        # integration test depends on.
        assert make_url(throwaway_database).database != make_url(database_url).database


class TestSchemaParity:
    """Autogenerate must find nothing to do against a database at head."""

    @staticmethod
    def _diff(connection: Connection) -> list[object]:
        context = MigrationContext.configure(
            connection,
            opts={"compare_type": True, "compare_server_default": True},
        )
        return list(compare_metadata(context, Base.metadata))

    async def test_the_models_and_the_migrations_agree(self, throwaway_database: str) -> None:
        engine = create_async_engine(throwaway_database, poolclass=NullPool)
        try:
            await asyncio.to_thread(upgrade_to_head, throwaway_database)
            async with engine.connect() as connection:
                differences = await connection.run_sync(self._diff)
            assert differences == [], (
                "the models no longer match the migration history; "
                "generate a revision with `alembic revision --autogenerate`"
            )
        finally:
            await engine.dispose()
