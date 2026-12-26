"""Conditional graph routing.

Boundary: the approved control flow, in exactly one place. A passing initial run routes to
review; a deterministic failure routes through bounded analyze, patch and verify; a
verified pass routes to review; exhausted attempts and an unsafe or absent patch route to a
clearly labelled report.

The attempt counter is incremented only when a *validated* patch enters verification, at
most three times. Infrastructure failures follow a separate bounded policy, and a deadline
breach short-circuits to publication.
"""

import dataclasses
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import StrEnum, unique
from typing import Any, Final

from langgraph.graph import END, START, StateGraph

from app.agent import nodes
from app.agent.state import GraphState
from app.core.exceptions import InfrastructureError, PolicyRejectionError
from app.core.metrics import Metric, count

logger = logging.getLogger(__name__)


@unique
class Step(StrEnum):
    """Every node in the machine, and the only legal destinations.

    An enum rather than strings, so a routing function cannot send the machine somewhere that
    does not exist -- and so the test that asserts every edge can enumerate them.
    """

    INITIAL_TEST = "initial_test"
    ANALYZE = "analyze"
    GENERATE_PATCH = "generate_patch"
    VERIFY = "verify"
    CODE_REVIEW = "code_review"
    PUBLISH = "publish"


DEADLINE_REASON: Final = "the job ran out of time"
ATTEMPTS_REASON: Final = "no patch passed the suite within the attempt limit"
INFRASTRUCTURE_REASON: Final = "the sandbox or a service kept failing"
NOT_REPAIRABLE_REASON: Final = "the failure is not one a change to this pull request can fix"


def route_after_a_suite_run(state: GraphState, now: datetime | None = None) -> Step:
    """Where to go once a suite has reported.

    One function for both the initial run and a verification run, because the decision is the
    same in both: a pass goes to review, a deterministic failure goes to the agents if
    attempts remain, and anything else goes to the report. Two copies of this would be two
    copies that drift.
    """
    if state.past_deadline(now):
        return Step.PUBLISH

    result = state.latest_result
    if result is None:  # pragma: no cover -- unreachable from the compiled graph
        return Step.PUBLISH

    if result.passed:
        return Step.CODE_REVIEW

    if not result.worth_repairing:
        # Out of memory, timed out, collected nothing, could not start. None of those is a
        # defect an edit could fix, and handing one to the agents would invite a patch that
        # "fixes" a machine problem by changing the code.
        return Step.PUBLISH

    if not state.attempts_remain:
        return Step.PUBLISH

    return Step.ANALYZE


def route_after_analysis(state: GraphState, now: datetime | None = None) -> Step:
    if state.past_deadline(now):
        return Step.PUBLISH

    analysis = state.analysis
    if analysis is None or not analysis.repairable:
        # The analyzer's own verdict that no edit would help. Believed, because the
        # alternative is generating a patch for a problem the analysis already said is not in
        # the code -- and such a patch is the kind that edits a test until it agrees.
        return Step.PUBLISH

    return Step.GENERATE_PATCH


def route_after_patch_generation(state: GraphState, now: datetime | None = None) -> Step:
    """A validated diff goes to verification; anything else goes to the report.

    "Anything else" is both an empty answer and a refused one, and neither consumes an
    attempt: the counter bounds how many times the suite is run, and neither of these runs it.
    """
    if state.past_deadline(now):
        return Step.PUBLISH
    if state.candidate_diff is None:
        return Step.PUBLISH
    return Step.VERIFY


def route_after_review(state: GraphState, now: datetime | None = None) -> Step:
    del state, now  # The report is written whatever the review said.
    return Step.PUBLISH


def build(deps: nodes.Dependencies, clock: Callable[[], datetime] | None = None) -> Any:
    """Compile the diagram into a graph, with one node per step and one router per edge set.

    The routers above are the graph's conditional edges, so there is exactly one copy of the
    routing: a second executor with its own `if` chain would be a second set of rules, and the
    second set is always the one that drifts.

    Infrastructure retries are handled inside each node's wrapper rather than as an edge. A
    failed analysis is retried as an analysis; routing it as an edge would mean the machine
    could resume one step further on, handing the patch generator no analysis at all.
    """
    tick = clock if clock is not None else _utc_now
    # Typed loosely on purpose. The framework's node generics do not describe a node that
    # returns a partial update of a frozen dataclass, and narrowing them here would buy
    # annotations rather than safety -- the routing is what the tests check.
    builder: Any = StateGraph(GraphState)

    for step, node in (
        (Step.INITIAL_TEST, nodes.initial_test),
        (Step.ANALYZE, nodes.analyzer),
        (Step.GENERATE_PATCH, nodes.patch_generator),
        (Step.VERIFY, nodes.verifier),
        (Step.CODE_REVIEW, nodes.code_reviewer),
        (Step.PUBLISH, nodes.publish),
    ):
        builder.add_node(str(step), _wrap(node, deps, step, tick))

    builder.add_edge(START, str(Step.INITIAL_TEST))
    _branch(builder, Step.INITIAL_TEST, route_after_a_suite_run, tick)
    _branch(builder, Step.ANALYZE, route_after_analysis, tick)
    _branch(builder, Step.GENERATE_PATCH, route_after_patch_generation, tick)
    _branch(builder, Step.VERIFY, route_after_a_suite_run, tick)
    _branch(builder, Step.CODE_REVIEW, route_after_review, tick)
    builder.add_edge(str(Step.PUBLISH), END)

    return builder.compile()


async def run(
    state: GraphState,
    deps: nodes.Dependencies,
    *,
    clock: Callable[[], datetime] | None = None,
) -> GraphState:
    """Execute one job and return the state the report is written from."""
    tick = clock if clock is not None else _utc_now
    compiled = build(deps, tick)
    final = await compiled.ainvoke(state)
    return _with_a_terminal_reason(_rebuild(state, final), tick())


def _branch(
    builder: Any,
    step: Step,
    router: Callable[[GraphState, datetime | None], Step],
    tick: Callable[[], datetime],
) -> None:
    """Attach a router as a conditional edge, with every destination named.

    The destination map is explicit rather than inferred, so a router returning a step this
    edge was not given fails at compile time instead of at the moment a job needs it.
    """
    destinations = {str(value): str(value) for value in Step if value is not Step.INITIAL_TEST}
    builder.add_conditional_edges(str(step), lambda s: str(router(s, tick())), destinations)


def _wrap(
    node: Callable[[GraphState, nodes.Dependencies], Awaitable[GraphState]],
    deps: nodes.Dependencies,
    step: Step,
    tick: Callable[[], datetime],
) -> Callable[[GraphState], Awaitable[dict[str, object]]]:
    """Turn a node into what the graph wants, and give it its retry policy.

    The retry lives here, around the one node, rather than as an edge back into it: a step
    that retried by routing could resume one step further on. The counter is the state's,
    so it survives the retry and bounds every node together -- an analysis and a
    verification that each failed twice is a job that gives up, not two jobs with two
    budgets.
    """

    async def call(state: GraphState) -> dict[str, object]:
        current = state
        while True:
            if current.past_deadline(tick()) and step is not Step.PUBLISH:
                # Checked at the boundary, not only in the routers: a node that took the
                # whole budget must not be followed by another one.
                count(Metric.JOB_DEADLINE_EXCEEDED, before=str(step))
                return _updates(state, current.with_(terminal_reason=DEADLINE_REASON))
            try:
                return _updates(state, await node(current, deps))
            except InfrastructureError as error:
                current = current.with_(infrastructure_retries=current.infrastructure_retries + 1)
                if not state.with_(
                    infrastructure_retries=current.infrastructure_retries - 1
                ).infrastructure_retries_remain:
                    logger.warning(
                        "giving up after repeated infrastructure failures",
                        extra={"step": str(step), "error": type(error).__name__},
                    )
                    return _updates(state, current.with_(terminal_reason=INFRASTRUCTURE_REASON))
                logger.info(
                    "retrying after an infrastructure failure",
                    extra={
                        "step": str(step),
                        "error": type(error).__name__,
                        "retries": current.infrastructure_retries,
                        "patch_attempts": current.patch_attempts,
                    },
                )
            except PolicyRejectionError as refusal:
                return _updates(state, current.with_(terminal_reason=str(refusal.message)))

    return call


def _updates(before: GraphState, after: GraphState) -> dict[str, object]:
    """Only the fields that changed, shallow.

    Shallow deliberately: `dataclasses.asdict` would walk into `SuiteResult` and the rest and
    hand the graph dictionaries where it expects those types back.
    """
    return {
        field.name: getattr(after, field.name)
        for field in dataclasses.fields(GraphState)
        if getattr(after, field.name) != getattr(before, field.name)
    }


def _rebuild(original: GraphState, final: dict[str, object] | GraphState) -> GraphState:
    """Read the graph's output back into the state type.

    LangGraph hands back a mapping even when the schema is a dataclass, and every consumer of
    this wants the dataclass.
    """
    if isinstance(final, GraphState):
        return final
    known = {field.name for field in dataclasses.fields(GraphState)}
    return original.with_(**{k: v for k, v in final.items() if k in known})


def _with_a_terminal_reason(state: GraphState, now: datetime) -> GraphState:
    """Name why the run stopped, if nothing else has.

    A report whose reason is blank is a report that says "something happened", which is the
    one thing a reader already knows. The deadline is checked here as well as in the node
    wrappers, because a router can reach the report on its own: the wrapper's check never
    runs when the breach is noticed one step earlier.
    """
    if state.terminal_reason:
        return state
    if state.past_deadline(now):
        return state.with_(terminal_reason=DEADLINE_REASON)
    result = state.latest_result
    if result is None:
        return state.with_(terminal_reason=INFRASTRUCTURE_REASON)
    if result.passed:
        return state
    if result.worth_repairing and not state.attempts_remain:
        return state.with_(terminal_reason=ATTEMPTS_REASON)
    if not result.worth_repairing:
        return state.with_(terminal_reason=f"the suite {result.outcome}")
    return state


def _utc_now() -> datetime:
    return datetime.now(UTC)
