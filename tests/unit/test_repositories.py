"""What can be checked about persistence without a database.

The statements themselves are exercised against a real PostgreSQL in the integration tier.
What belongs here is everything that is decided before any SQL runs: the state machine as
data, the backoff curve, and two structural guards over the module's own source -- the
transition guard must reject an illegal move without touching the session, and every bulk
statement must opt out of session synchronization.
"""

import ast
import pathlib
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import (
    ALLOWED_JOB_TRANSITIONS,
    TERMINAL_JOB_STATES,
    JobState,
)
from app.core.exceptions import IllegalStateTransitionError
from app.db import repositories
from app.db.repositories import backoff_seconds, transition_job_state

pytestmark = pytest.mark.unit

SOURCE = pathlib.Path(repositories.__file__)


class TestTransitionMap:
    def test_every_state_is_listed(self) -> None:
        # A state missing from the table would make every move out of it illegal, which is
        # a job wedged forever rather than an error anyone notices.
        assert set(ALLOWED_JOB_TRANSITIONS) == set(JobState)

    def test_terminal_states_go_nowhere(self) -> None:
        for state in TERMINAL_JOB_STATES:
            assert ALLOWED_JOB_TRANSITIONS[state] == frozenset(), state

    def test_every_unfinished_state_can_be_superseded_or_fail(self) -> None:
        escapes = {
            JobState.SUPERSEDED,
            JobState.DEADLINE_EXCEEDED,
            JobState.FAILED_INFRA,
            JobState.DEAD_LETTER,
        }
        for state in set(JobState) - TERMINAL_JOB_STATES:
            assert escapes <= ALLOWED_JOB_TRANSITIONS[state], state

    def test_nothing_returns_to_accepted(self) -> None:
        # Acceptance happens once, in the webhook; a job that could re-enter it could be
        # queued twice off one delivery.
        for state, targets in ALLOWED_JOB_TRANSITIONS.items():
            assert JobState.ACCEPTED not in targets, state

    def test_every_outcome_is_reachable(self) -> None:
        reachable = {JobState.ACCEPTED}
        frontier = [JobState.ACCEPTED]
        while frontier:
            for target in ALLOWED_JOB_TRANSITIONS[frontier.pop()]:
                if target not in reachable:
                    reachable.add(target)
                    frontier.append(target)
        assert reachable == set(JobState)


class TestBackoff:
    @pytest.mark.parametrize(
        ("attempts", "expected"),
        [(1, 1.0), (2, 2.0), (3, 4.0), (4, 8.0), (5, 16.0), (6, 32.0), (7, 60.0)],
    )
    def test_doubles_until_the_cap(self, attempts: int, expected: float) -> None:
        assert backoff_seconds(attempts, cap=60.0) == expected

    def test_a_long_dead_event_does_not_ask_for_a_century(self) -> None:
        # Without a bounded exponent this is 2**999 seconds, computed before being capped.
        assert backoff_seconds(1000, cap=60.0) == 60.0

    def test_attempts_below_one_fall_back_to_the_base(self) -> None:
        assert backoff_seconds(0, cap=60.0) == repositories.OUTBOX_BACKOFF_BASE_SECONDS

    def test_the_cap_can_be_lower_than_the_base(self) -> None:
        assert backoff_seconds(1, cap=0.5, base=1.0) == 0.5


class TestGuardRunsBeforeAnySql:
    """The illegal-move guard must not reach the database to know the move is wrong."""

    @staticmethod
    def _unusable_session() -> AsyncSession:
        # Any attribute access raises, so a statement reaching the session fails the test.
        return cast(AsyncSession, object())

    async def test_an_illegal_move_raises_without_touching_the_session(self) -> None:
        with pytest.raises(IllegalStateTransitionError) as caught:
            await transition_job_state(
                self._unusable_session(),
                uuid4(),
                expected=JobState.RUNNING,
                target=JobState.ACCEPTED,
            )
        assert caught.value.context["target"] == JobState.ACCEPTED.value
        assert caught.value.context["from"] == [JobState.RUNNING.value]

    async def test_a_move_out_of_a_terminal_state_is_refused(self) -> None:
        with pytest.raises(IllegalStateTransitionError):
            await transition_job_state(
                self._unusable_session(),
                uuid4(),
                expected=JobState.SUCCEEDED,
                target=JobState.QUEUED,
            )

    async def test_one_illegal_state_in_the_expected_set_is_enough(self) -> None:
        # Allowing the move because another expected state permits it would let a job in the
        # wrong state be dragged forward.
        with pytest.raises(IllegalStateTransitionError):
            await transition_job_state(
                self._unusable_session(),
                uuid4(),
                expected=[JobState.REVIEWING, JobState.ACCEPTED],
                target=JobState.PUBLISHING,
            )

    async def test_an_empty_expected_set_is_refused(self) -> None:
        with pytest.raises(IllegalStateTransitionError):
            await transition_job_state(
                self._unusable_session(), uuid4(), expected=[], target=JobState.QUEUED
            )


class TestBulkStatementsAreWriteThrough:
    """Every bulk UPDATE must opt out of session synchronization.

    Letting the ORM synchronize a statement that assigns `now()` leaves attributes expired,
    and the next attribute read then performs I/O from an async context that cannot await
    it -- a `MissingGreenlet` far from the statement that caused it.
    """

    @staticmethod
    def _statements_containing_update() -> list[ast.stmt]:
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        found = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.stmt) or isinstance(
                node, ast.FunctionDef | ast.AsyncFunctionDef
            ):
                continue
            calls = [n for n in ast.walk(node) if isinstance(n, ast.Call)]
            if any(isinstance(c.func, ast.Name) and c.func.id == "update" for c in calls):
                found.append(node)
        return found

    def test_the_guard_finds_the_bulk_statements(self) -> None:
        assert self._statements_containing_update(), "no UPDATE statements found to check"

    def test_every_update_opts_out_of_synchronization(self) -> None:
        for statement in self._statements_containing_update():
            opted_out = any(
                isinstance(call.func, ast.Attribute)
                and call.func.attr == "execution_options"
                and any(
                    keyword.arg == "synchronize_session"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is False
                    for keyword in call.keywords
                )
                for call in ast.walk(statement)
                if isinstance(call, ast.Call)
            )
            assert opted_out, (
                f"the bulk statement at line {statement.lineno} does not opt out of "
                "session synchronization"
            )


class TestRepositoriesNeverCommit:
    """The atomicity guarantee depends on the caller owning the transaction."""

    def test_no_function_calls_commit_or_rollback(self) -> None:
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        offenders = [
            f"line {node.lineno}: {node.func.attr}()"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"commit", "rollback", "begin", "begin_nested"}
        ]
        assert offenders == []
