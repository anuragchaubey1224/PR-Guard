"""Analyzer, Patch Generator, Verifier and Code Reviewer node boundaries.

Boundary: one responsibility per node, each receiving only injected ports so nodes stay
independently testable and privilege-free. The verifier is handed a narrowed
verification-only port rather than the sandbox runner itself.
"""

import dataclasses
import logging
from typing import Final, Protocol

from app.agent import prompts
from app.agent.state import Analysis, Finding, GraphState, SuiteResult
from app.core.enums import AgentRole
from app.core.exceptions import UnsafePatchError
from app.core.metrics import Metric, count
from app.core.ports import LLMGateway

logger = logging.getLogger(__name__)

ANALYSIS_SCHEMA: Final[dict[str, object]] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "suspected_files": {"type": "array", "items": {"type": "string"}},
        "repairable": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["summary", "suspected_files", "repairable", "reason"],
    "additionalProperties": False,
}

PATCH_SCHEMA: Final[dict[str, object]] = {
    "type": "object",
    "properties": {
        "diff": {"type": "string"},
        "explanation": {"type": "string"},
        "confident": {"type": "boolean"},
    },
    "required": ["diff", "explanation", "confident"],
    "additionalProperties": False,
}

REVIEW_SCHEMA: Final[dict[str, object]] = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                    "severity": {"type": "string", "enum": ["note", "concern", "blocker"]},
                },
                "required": ["title", "detail", "severity"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["findings"],
    "additionalProperties": False,
}

TRACEBACK_HEAD_LINES: Final = 40
TRACEBACK_TAIL_LINES: Final = 60
DIFF_LINES: Final = 400
SOURCE_LINES: Final = 300

ANALYSIS_OUTPUT_TOKENS: Final = 2_000
PATCH_OUTPUT_TOKENS: Final = 8_000
REVIEW_OUTPUT_TOKENS: Final = 3_000


class PatchValidator(Protocol):
    """Decide whether a generated diff may be applied, and apply it to a copy.

    A port rather than the module, so a node cannot reach the filesystem: a node holding
    `apply_patch` holds a function that writes files, and the whole point of the node
    boundary is that it does not.
    """

    def validate(self, diff: str) -> tuple[str, ...]:
        """Return the paths the diff changes, or raise `UnsafePatchError`."""
        ...


class SuiteRunner(Protocol):
    """Run the suite once, against the export plus an optional patch.

    Narrowed to this, rather than the sandbox runner itself: the verifier needs to run a
    suite, not to start containers of its own choosing.
    """

    async def run_suite(self, diff: str | None) -> SuiteResult: ...


class SourceReader(Protocol):
    """Read a file from the trusted export, by a path the validator would accept."""

    async def read(self, path: str) -> str: ...


@dataclasses.dataclass(frozen=True, slots=True)
class Dependencies:
    """Everything the nodes may touch, and nothing else.

    Passed in rather than imported. A node that imports its collaborators has whatever
    privileges they have, and these nodes are the part of the system that runs text a model
    wrote: the narrower the set, the shorter the answer to "what could a bad patch do?".
    """

    llm: LLMGateway
    validator: PatchValidator
    runner: SuiteRunner
    source: SourceReader


async def initial_test(state: GraphState, deps: Dependencies) -> GraphState:
    """Run the suite against the pull request as it stands.

    Before any model call, and that order is the point: most pull requests pass, and a job
    that asked a model anything before finding that out would spend tokens on every green
    build in the repository.
    """
    result = await deps.runner.run_suite(None)
    return state.with_(initial_result=result, latest_result=result)


async def publish(state: GraphState, deps: Dependencies) -> GraphState:
    """The terminal node: name why the run stopped, if nothing else has.

    A node rather than a bare edge to END, because every path arrives here and exactly one
    of them has already set a reason. A report whose reason is blank says "something
    happened", which is the one thing a reader already knows.
    """
    del deps
    return state


async def analyzer(state: GraphState, deps: Dependencies) -> GraphState:
    """Read the failure and say what broke.

    Says only that. Proposing a fix here would mean the same call both diagnosed and
    prescribed, and a wrong diagnosis would arrive already dressed as a solution.
    """
    result = state.latest_result
    if result is None:  # pragma: no cover -- the graph only routes here after a run
        raise ValueError("the analyzer was reached with no suite result")

    user = "\n\n".join(
        [
            prompts.fence(
                "TEST OUTPUT",
                prompts.head_and_tail(
                    f"{result.stdout}\n{result.stderr}".strip(),
                    head_lines=TRACEBACK_HEAD_LINES,
                    tail_lines=TRACEBACK_TAIL_LINES,
                ),
            ),
            prompts.fence(
                "PULL REQUEST TITLE AND DESCRIPTION",
                f"{state.pull_request.title}\n\n{state.pull_request.body}",
            ),
            "Say what broke and whether editing this pull request could fix it.",
        ]
    )

    answer = await _ask(
        deps,
        role=AgentRole.ANALYZER,
        user=user,
        schema=ANALYSIS_SCHEMA,
        max_output_tokens=ANALYSIS_OUTPUT_TOKENS,
    )

    analysis = Analysis(
        summary=str(answer.get("summary", "")),
        suspected_files=_string_list(answer.get("suspected_files")),
        repairable=bool(answer.get("repairable", False)),
        reason=str(answer.get("reason", "")),
    )
    return state.with_(analysis=analysis)


async def patch_generator(state: GraphState, deps: Dependencies) -> GraphState:
    """Write a diff, and keep it only if the validator accepts it.

    Validation happens here rather than in the verifier, because an invalid diff must not
    cost a patch attempt: the attempt counter exists to bound how many times the *suite* is
    run, and a diff that never reaches the suite has not used one.
    """
    analysis = state.analysis
    if analysis is None:  # pragma: no cover -- the graph only routes here after an analysis
        raise ValueError("the patch generator was reached with no analysis")

    sources = await _read_suspected_sources(deps, analysis.suspected_files)
    user = "\n\n".join(
        [
            prompts.fence("WHAT BROKE", analysis.summary),
            *sources,
            "Write the smallest unified diff that makes the failing test pass.",
        ]
    )

    answer = await _ask(
        deps,
        role=AgentRole.PATCH_GENERATOR,
        user=user,
        schema=PATCH_SCHEMA,
        max_output_tokens=PATCH_OUTPUT_TOKENS,
    )

    # Kept exactly as the model wrote it. Stripping it first would mean the validator is
    # tested on something other than what arrives, and the validator is the component that
    # decides whether a diff is well formed.
    diff = str(answer.get("diff", ""))
    if not diff.strip():
        count(Metric.PATCH_REFUSED, reason="empty")
        return state.with_(candidate_diff=None, terminal_reason="the model proposed no change")

    try:
        changed = deps.validator.validate(diff)
    except UnsafePatchError as refusal:
        # Discarded rather than repaired. A diff refused for touching a lockfile is not one
        # edit away from being acceptable, and trying again with the same analysis produces
        # the same diff.
        logger.info(
            "generated patch refused",
            extra={"reason": refusal.context.get("reason"), "attempt": state.patch_attempts},
        )
        count(Metric.PATCH_REFUSED, reason=str(refusal.context.get("reason", "unknown")))
        return state.with_(
            candidate_diff=None,
            terminal_reason=str(refusal.context.get("reason", "the patch was not acceptable")),
        )

    logger.info("generated patch accepted", extra={"paths": list(changed)})
    count(Metric.PATCH_PROPOSED, files=len(changed))
    return state.with_(candidate_diff=diff, terminal_reason="")


async def verifier(state: GraphState, deps: Dependencies) -> GraphState:
    """Run the suite against the patched tree, and count the attempt.

    The counter is incremented here, before the run, and only here. Counting afterwards
    would miss an attempt whose run crashed; counting in the generator would charge for a
    diff the validator threw away.
    """
    diff = state.candidate_diff
    if diff is None:  # pragma: no cover -- the graph only routes here with a validated diff
        raise ValueError("the verifier was reached with no candidate diff")

    counted = state.with_(patch_attempts=state.patch_attempts + 1)
    result = await deps.runner.run_suite(diff)

    if result.passed:
        return counted.with_(latest_result=result, verified_diff=diff, candidate_diff=None)
    return counted.with_(latest_result=result, candidate_diff=None)


async def code_reviewer(state: GraphState, deps: Dependencies) -> GraphState:
    """Say whether what is being reported is a real fix.

    Runs on a passing suite, whether it passed on its own or after a patch. A suite that
    passes because an assertion was weakened also passes, and the exit code cannot tell the
    difference.
    """
    sections = [
        prompts.fence(
            "PULL REQUEST TITLE AND DESCRIPTION",
            f"{state.pull_request.title}\n\n{state.pull_request.body}",
        )
    ]
    if state.verified_diff is not None:
        sections.append(
            prompts.fence(
                "THE DIFF THIS AGENT PROPOSES",
                prompts.first_lines(state.verified_diff, limit=DIFF_LINES),
            )
        )
    sections.append("Say whether this is a genuine fix or a suppressed symptom.")

    answer = await _ask(
        deps,
        role=AgentRole.CODE_REVIEWER,
        user="\n\n".join(sections),
        schema=REVIEW_SCHEMA,
        max_output_tokens=REVIEW_OUTPUT_TOKENS,
    )

    raw = answer.get("findings")
    findings = tuple(
        Finding(
            title=str(item.get("title", "")),
            detail=str(item.get("detail", "")),
            severity=str(item.get("severity", "note")),
        )
        for item in (raw if isinstance(raw, list) else [])
        if isinstance(item, dict)
    )
    return state.with_(findings=findings)


def _string_list(value: object) -> tuple[str, ...]:
    """Read a list of strings out of model output, or get an empty one.

    Narrowed rather than trusted. The schema asks for an array of strings, and the provider
    enforces it -- but a repair attempt or a future schema change can put something else
    here, and the cost of being wrong is a crash inside a node rather than a missing file.
    """
    if not isinstance(value, list):
        return ()
    return tuple(str(item) for item in value if isinstance(item, str))


async def _read_suspected_sources(deps: Dependencies, paths: tuple[str, ...]) -> list[str]:
    """Fetch the files the analyzer named, refusing the ones it should not have named.

    The analyzer's output is model text, so a path it returns is a request, not an
    instruction. Each goes through the same validator the diff does, so "please show me
    ../../etc/passwd" is refused by the one component that decides such things.
    """
    sections: list[str] = []
    for path in paths[:5]:
        try:
            deps.validator.validate(_a_probe_diff(path))
        except UnsafePatchError:
            logger.info("refused to read a suspected file", extra={"path": path})
            continue
        try:
            text = await deps.source.read(path)
        except (OSError, ValueError):
            continue
        sections.append(
            prompts.fence(f"FILE {path}", prompts.first_lines(text, limit=SOURCE_LINES))
        )
    return sections


def _a_probe_diff(path: str) -> str:
    """A minimal diff naming one path, so the path can be run past the real validator.

    Asking the validator rather than reimplementing its rules here: two copies of a path
    policy are two policies, and the second one is always the weaker.
    """
    return f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-x\n+x\n"


async def _ask(
    deps: Dependencies,
    *,
    role: AgentRole,
    user: str,
    schema: dict[str, object],
    max_output_tokens: int,
) -> dict[str, object]:
    """One model call, parsed strictly.

    Imported lazily so that `nodes` keeps depending on the port rather than the adapter --
    the layering test asserts it, and the reason the test exists is that a node holding the
    real client holds a network connection.
    """
    from app.agent.llm_client import complete_json

    return await complete_json(
        deps.llm,
        role=role,
        system=prompts.system_prompt(role),
        user=user,
        max_output_tokens=max_output_tokens,
        schema=schema,
    )
