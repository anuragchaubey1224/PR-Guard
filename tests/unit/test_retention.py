"""The sweep loop, and the boundary it claims.

Whether the deletes match rows is a question for the integration tier. What is decidable
here is the loop around them: that it batches, that it stops, that it cannot run forever,
and that each table is swept against the retention window the policy gives it -- a sweep
that quietly applied the 180-day window to audit rows would look like it was working.
"""

import ast
import contextlib
import pathlib
from collections.abc import AsyncIterator
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repositories, retention
from app.db.retention import MAX_BATCHES_PER_TABLE, PurgeCounts, purge_expired
from app.db.session import Database

pytestmark = pytest.mark.unit

SOURCE = pathlib.Path(retention.__file__)


class FakeDatabase:
    """Counts transactions and hands out a session nothing is allowed to touch."""

    def __init__(self) -> None:
        self.transactions = 0

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        self.transactions += 1
        # Any attribute access raises, so a deleter reaching the session fails the test.
        yield cast(AsyncSession, object())


class FakeDeleter:
    """A table holding `available` expired rows."""

    def __init__(self, available: int) -> None:
        self.available = available
        self.limits: list[int] = []
        self.windows: list[int] = []

    async def __call__(self, session: AsyncSession, *, older_than_days: int, limit: int) -> int:
        self.limits.append(limit)
        self.windows.append(older_than_days)
        deleted = min(self.available, limit)
        self.available -= deleted
        return deleted


class NeverEmptyDeleter:
    """A table that refills as fast as it is drained."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, session: AsyncSession, *, older_than_days: int, limit: int) -> int:
        self.calls += 1
        return limit


def as_database(fake: FakeDatabase) -> Database:
    return cast(Database, fake)


class TestSweeping:
    async def test_rows_are_removed_in_batches(self) -> None:
        database = FakeDatabase()
        deleter = FakeDeleter(available=5)

        removed, capped = await retention._sweep(
            as_database(database), deleter, older_than_days=30, batch_size=2
        )

        assert removed == 5
        assert capped is False
        # Three batches: two full, then a short one that ends the sweep.
        assert deleter.limits == [2, 2, 2]
        assert database.transactions == 3

    async def test_each_batch_is_its_own_transaction(self) -> None:
        # An interrupted sweep must keep the batches it already committed.
        database = FakeDatabase()

        await retention._sweep(
            as_database(database), FakeDeleter(available=10), older_than_days=30, batch_size=1
        )

        assert database.transactions == 11

    async def test_an_empty_table_costs_one_batch(self) -> None:
        database = FakeDatabase()
        deleter = FakeDeleter(available=0)

        removed, capped = await retention._sweep(
            as_database(database), deleter, older_than_days=30, batch_size=100
        )

        assert (removed, capped) == (0, False)
        assert deleter.limits == [100]

    async def test_a_table_filling_as_fast_as_it_drains_is_stopped(self) -> None:
        database = FakeDatabase()
        deleter = NeverEmptyDeleter()

        removed, capped = await retention._sweep(
            as_database(database), deleter, older_than_days=30, batch_size=10
        )

        assert capped is True, "an unbounded sweep would never return"
        assert deleter.calls == MAX_BATCHES_PER_TABLE
        assert removed == MAX_BATCHES_PER_TABLE * 10


class TestPolicy:
    """Each table against its own window, which is the policy itself."""

    @staticmethod
    def _install(monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeDeleter]:
        deleters = {
            "delete_expired_audit_events": FakeDeleter(available=0),
            "delete_expired_sandbox_runs": FakeDeleter(available=0),
            "delete_expired_jobs": FakeDeleter(available=0),
        }
        for name, deleter in deleters.items():
            monkeypatch.setattr(repositories, name, deleter)
        return deleters

    async def test_audit_and_sandbox_share_the_shorter_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        deleters = self._install(monkeypatch)

        await purge_expired(
            as_database(FakeDatabase()), audit_retention_days=30, report_retention_days=180
        )

        assert deleters["delete_expired_audit_events"].windows == [30]
        # Sandbox rows carry container output, so they expire with the audit rows rather
        # than living as long as the job.
        assert deleters["delete_expired_sandbox_runs"].windows == [30]

    async def test_jobs_use_the_report_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        deleters = self._install(monkeypatch)

        await purge_expired(
            as_database(FakeDatabase()), audit_retention_days=30, report_retention_days=180
        )

        assert deleters["delete_expired_jobs"].windows == [180]

    async def test_counts_are_reported_per_table(self, monkeypatch: pytest.MonkeyPatch) -> None:
        deleters = self._install(monkeypatch)
        deleters["delete_expired_audit_events"].available = 7
        deleters["delete_expired_sandbox_runs"].available = 3
        deleters["delete_expired_jobs"].available = 2

        counts = await purge_expired(
            as_database(FakeDatabase()),
            audit_retention_days=30,
            report_retention_days=180,
            batch_size=100,
        )

        assert counts == PurgeCounts(
            audit_events=7, sandbox_runs=3, jobs=2, reached_batch_limit=False
        )
        assert counts.total == 12

    async def test_one_capped_table_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._install(monkeypatch)
        monkeypatch.setattr(repositories, "delete_expired_jobs", NeverEmptyDeleter())

        counts = await purge_expired(
            as_database(FakeDatabase()),
            audit_retention_days=30,
            report_retention_days=180,
            batch_size=1,
        )

        assert counts.reached_batch_limit is True


class TestBoundary:
    """The module claims to hold the loop and no SQL. That claim is checkable."""

    def test_no_statement_is_built_here(self) -> None:
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        builders = {"select", "insert", "update", "delete", "text"}
        found = sorted(
            {
                node.func.id
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in builders
            }
        )
        assert found == [], f"SQL belongs in repositories.py, not here: {found}"

    def test_the_retention_window_is_not_hard_coded(self) -> None:
        # The windows are configuration; a literal here would mean the setting is a lie.
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        literals = {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, int)
        }
        assert 30 not in literals
        assert 180 not in literals
