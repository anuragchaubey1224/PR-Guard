"""The schema carries the system's invariants, so the schema is asserted directly.

PostgreSQL is the source of truth for accepted work. These tests check the constraints that
make that true -- the single idempotency key, the deliberately non-unique pull-request
index, the attempt ceiling, cascade behaviour -- against the compiled metadata, which needs
no server. Behaviour under real DDL belongs to the integration tier.
"""

import pytest
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
    inspect,
)

from app.core.config import Settings
from app.core.enums import MAX_PATCH_ATTEMPTS, TERMINAL_JOB_STATES, JobState
from app.db.models import Base, PRJob

pytestmark = pytest.mark.unit

TABLES = Base.metadata.tables
EXPECTED_TABLES = {
    "pr_jobs",
    "outbox_events",
    "patch_attempts",
    "sandbox_runs",
    "agent_runs",
    "audit_events",
    "pr_reports",
    "worker_heartbeats",
}

PROCESS_STATE_TABLES = {"worker_heartbeats"}
"""Tables that describe a process rather than a pull request.

Exempt from two of the guards below, and only these two. They hold one row per worker name,
rewritten in place, so they neither grow with traffic nor belong to any job. Everything else
in the schema is job state and must satisfy both rules.
"""


def columns_of_type[T](
    kind: type[T], *, exclude: tuple[type, ...] = ()
) -> list[tuple[str, str, T]]:
    """Every column of a given SQLAlchemy type, as (table, column, type)."""
    found: list[tuple[str, str, T]] = []
    for table in TABLES.values():
        for column in table.columns:
            if isinstance(column.type, kind) and not isinstance(column.type, exclude):
                found.append((table.name, column.name, column.type))
    return found


class TestShape:
    def test_every_expected_table_exists(self) -> None:
        assert set(TABLES) == EXPECTED_TABLES

    def test_every_table_records_when_its_row_appeared(self) -> None:
        # Retention sweeps by age, so a table without this cannot be pruned. Process state is
        # exempt because it is rewritten in place and never accumulates -- there is nothing
        # for a sweep to remove.
        missing = [
            name
            for name, table in TABLES.items()
            if name not in PROCESS_STATE_TABLES and "created_at" not in table.columns
        ]
        assert missing == []

    def test_process_state_is_capped_instead_of_pruned(self) -> None:
        # What earns the exemption above: a unique key, so the table has a fixed number of
        # rows rather than an unpruned backlog.
        for name in PROCESS_STATE_TABLES:
            table = TABLES[name]
            unique = [c for c in table.constraints if isinstance(c, UniqueConstraint)]
            assert unique, f"{name} is exempt from retention but has nothing capping its size"

    def test_every_timestamp_keeps_its_offset(self) -> None:
        naive = [
            f"{table}.{column}"
            for table, column, kind in columns_of_type(DateTime)
            if not kind.timezone
        ]
        assert naive == []

    def test_every_text_column_is_bounded(self) -> None:
        # Disk is a budget on the target host, so no column may grow without limit.
        unbounded = [
            f"{table}.{column}"
            for table, column, kind in columns_of_type(String, exclude=(Enum,))
            if kind.length is None
        ]
        assert unbounded == []


class TestIdempotencyKey:
    def test_delivery_id_is_the_only_uniqueness_on_jobs(self) -> None:
        unique = {
            tuple(c.name for c in constraint.columns)
            for constraint in TABLES["pr_jobs"].constraints
            if isinstance(constraint, UniqueConstraint)
        }
        assert unique == {("delivery_id",)}

    def test_the_pull_request_index_is_not_unique(self) -> None:
        # A force-push resends a SHA, two pull requests can share one, and a failed job must
        # stay re-runnable. Overlap is handled by superseding, not by a constraint.
        matching = [
            index
            for index in TABLES["pr_jobs"].indexes
            if [c.name for c in index.columns] == ["repository_full_name", "pr_number", "head_sha"]
        ]
        assert len(matching) == 1
        assert matching[0].unique is False

    def test_one_outbox_event_per_job(self) -> None:
        # A second event would mean a duplicate enqueue rather than recovery.
        unique = {
            tuple(c.name for c in constraint.columns)
            for constraint in TABLES["outbox_events"].constraints
            if isinstance(constraint, UniqueConstraint)
        }
        assert unique == {("job_id",)}

    def test_the_dispatcher_claim_query_is_indexed(self) -> None:
        indexed = {
            tuple(c.name for c in index.columns) for index in TABLES["outbox_events"].indexes
        }
        assert ("state", "next_attempt_at") in indexed


class TestEnumColumns:
    """A non-native enum is only a guarantee if its check constraint is actually created."""

    def test_enums_are_checked_strings_not_native_types(self) -> None:
        enum_columns = columns_of_type(Enum)
        assert enum_columns, "no enum columns found; this test would pass vacuously"
        for table, column, kind in enum_columns:
            assert kind.native_enum is False, f"{table}.{column} uses a native enum"
            # False by default in SQLAlchemy 2.x, which would leave a bare VARCHAR with no
            # database-side guarantee at all.
            assert kind.create_constraint is True, f"{table}.{column} has no check constraint"

    def test_enums_persist_their_values_not_their_member_names(self) -> None:
        # The values are what the rest of the system documents, logs and queries.
        for table, column, kind in columns_of_type(Enum):
            enum_class = kind.enum_class
            assert enum_class is not None
            expected = {member.value for member in enum_class}
            assert set(kind.enums) == expected, f"{table}.{column} stores member names"


class TestConstraintsEncodeInvariants:
    def test_the_attempt_ceiling_is_one_value_everywhere(self) -> None:
        check = next(
            constraint
            for constraint in TABLES["pr_jobs"].constraints
            if isinstance(constraint, CheckConstraint)
            and constraint.name == "ck_pr_jobs_patch_attempt_count_range"
        )
        assert f"<= {MAX_PATCH_ATTEMPTS}" in str(check.sqltext)

        configured = Settings.model_fields["max_patch_attempts"].metadata
        upper_bounds = [m.le for m in configured if hasattr(m, "le")]
        assert upper_bounds == [MAX_PATCH_ATTEMPTS]

    def test_a_truncated_sha_cannot_be_stored(self) -> None:
        checks = {
            constraint.name
            for constraint in TABLES["pr_jobs"].constraints
            if isinstance(constraint, CheckConstraint)
        }
        assert {"ck_pr_jobs_head_sha_length", "ck_pr_jobs_base_sha_length"} <= checks

    def test_every_constraint_is_named(self) -> None:
        # An unnamed constraint gets a server-invented name, and a migration cannot drop
        # what it cannot name, which is how `downgrade` silently stops working.
        unnamed = [
            f"{table.name}.{type(constraint).__name__}"
            for table in TABLES.values()
            for constraint in table.constraints
            if constraint.name is None
        ]
        assert unnamed == []

    def test_child_rows_follow_their_job(self) -> None:
        for name, table in TABLES.items():
            # Process state belongs to no job, so there is nothing for it to cascade from.
            if name == "pr_jobs" or name in PROCESS_STATE_TABLES:
                continue
            foreign_keys = [c for c in table.constraints if isinstance(c, ForeignKeyConstraint)]
            assert foreign_keys, f"{name} is not attached to a job"
            for constraint in foreign_keys:
                assert constraint.ondelete == "CASCADE", f"{name} does not cascade"


class TestRelationships:
    def test_nothing_loads_lazily(self) -> None:
        # A lazy load in async code means I/O from a context that cannot await it, so an
        # accidental attribute access must raise rather than block.
        eager = [
            relationship.key
            for relationship in inspect(PRJob).relationships
            if relationship.lazy != "raise"
        ]
        assert eager == []

    def test_a_job_reaches_all_of_its_records(self) -> None:
        assert {r.key for r in inspect(PRJob).relationships} == {
            "outbox_event",
            "patch_attempts",
            "sandbox_runs",
            "agent_runs",
            "audit_events",
            "report",
        }


class TestJobStates:
    def test_terminal_states_are_exactly_the_documented_set(self) -> None:
        assert {state.value for state in TERMINAL_JOB_STATES} == {
            "succeeded",
            "failed_tests",
            "failed_unverified",
            "failed_infra",
            "skipped_fork",
            "skipped_policy",
            "superseded",
            "deadline_exceeded",
            "dead_letter",
        }

    def test_running_states_are_not_terminal(self) -> None:
        running = {
            JobState.ACCEPTED,
            JobState.QUEUED,
            JobState.RUNNING,
            JobState.REVIEWING,
            JobState.REPAIRING,
            JobState.PUBLISHING,
        }
        assert all(not state.is_terminal for state in running)
        assert running | TERMINAL_JOB_STATES == set(JobState)
