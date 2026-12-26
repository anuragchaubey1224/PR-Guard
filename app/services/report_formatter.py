"""Report rendering and outbound sanitization.

Boundary: presentation, kept out of the graph and the worker. Produces bounded Markdown
that always states whether a patch was verified, and always states that the patch was not
pushed.

Model output is untrusted on the way out as well: `@mentions` and `#issue` references are
escaped so a generated comment cannot notify people or cross-link issues, raw HTML is
stripped, and a PRGuard marker emitted by the model is never accepted.
"""

import re
from typing import Final

from app.agent.state import Finding, GraphState
from app.core.config import Settings
from app.core.enums import ReportVerdict, SkipReason, SuiteOutcome
from app.core.ports import TokenUsage
from app.core.redaction import Redactor

MARKER: Final = "<!-- prguard:report -->"
"""How the one comment is found again.

An HTML comment, so it is invisible in the rendered body but exact in the source. Finding the
comment by its text instead would mean a person quoting the report could be mistaken for it.
"""

MENTION: Final = re.compile(r"(?<![\w/])@([A-Za-z0-9][A-Za-z0-9-]*)")
ISSUE_REFERENCE: Final = re.compile(r"(?<![\w/])#(\d+)")
HTML_TAG: Final = re.compile(r"<[^>]*>")
BACKTICK_RUN: Final = re.compile(r"`+")

TRUNCATION_NOTICE: Final = "\n\n> The report was truncated to fit GitHub's comment limit."
DIFF_TRUNCATION_NOTICE: Final = "\n...the diff continues; it was truncated for this comment."

NOT_PUSHED: Final = (
    "**This patch was not pushed.** PRGuard has no write access to your branches and never "
    "commits, pushes, merges or approves. Everything below is a suggestion."
)
"""Stated on every report that contains a diff, in those words.

The single most important sentence in the comment. A reader who skims and assumes the agent
already pushed something will act on that assumption, and the first thing they will do is
look for a commit that is not there.
"""

VERDICT_BANNERS: Final = {
    ReportVerdict.TESTS_PASSED: ("Tests passed", "The suite passed as submitted."),
    ReportVerdict.REPAIRED_AND_VERIFIED: (
        "Suggested fix, verified",
        "The suite failed, and the patch below made it pass in a sandbox.",
    ),
    ReportVerdict.UNVERIFIED_AFTER_ATTEMPTS: (
        "Not fixed",
        "The suite failed and no attempted patch made it pass.",
    ),
    ReportVerdict.NO_SAFE_PATCH: (
        "Not fixed",
        "The suite failed and no patch could be proposed within policy.",
    ),
    ReportVerdict.INFRA_DEGRADED: (
        "Could not finish",
        "The sandbox or a service kept failing, so this says nothing about your code.",
    ),
    ReportVerdict.DEADLINE_EXCEEDED: (
        "Could not finish in time",
        "The job ran out of time. What was learned before that is below.",
    ),
    ReportVerdict.SKIPPED: ("Not reviewed", "This pull request was not reviewed."),
}

SKIP_EXPLANATIONS: Final = {
    SkipReason.FORK: (
        "It comes from a fork. PRGuard runs a repository's own tests in a sandbox, and doing "
        "that for code from outside the repository is not something this version does."
    ),
    SkipReason.DRAFT: "It is a draft. Mark it ready for review and PRGuard will run.",
    SkipReason.BOT_AUTHOR: "It was opened by a bot.",
}
"""Why ingestion never started the job, in words a person can act on.

Only the three reasons ingestion actually has. A policy rejection raised later -- a repository
too large, a dependency this version cannot materialize -- is a different thing: the job did
start, and the report says what stopped it rather than why it never began.
"""

POLICY_FALLBACK: Final = "It did not meet the review policy."

OUTCOME_WORDS: Final = {
    SuiteOutcome.PASSED: "passed",
    SuiteOutcome.FAILED: "failed",
    SuiteOutcome.NO_TESTS: "collected no tests",
    SuiteOutcome.INFRASTRUCTURE: "could not start",
    SuiteOutcome.TIMED_OUT: "was still running when its time ran out",
    SuiteOutcome.OUT_OF_MEMORY: "was stopped for using too much memory",
}


def sanitize(text: str, redactor: Redactor | None = None) -> str:
    """Make model-written text safe to publish. Never call anything else on the way out.

    Four things, in this order, and the order matters:

    1. Redaction, because a secret must go before anything else can reshape the text around
       it.
    2. HTML removed. GitHub's renderer accepts a subset, and an `<img>` whose source is a URL
       turns a comment into a tracking pixel fired by everyone who opens the page.
    3. Mentions neutralized. `@everyone` in a generated comment notifies a whole organization,
       and the text that produced it came from a pull request a stranger wrote.
    4. Issue references neutralized, because `#1` cross-links and leaves a backlink in
       somebody else's thread.

    The marker is removed too: a model that emitted it could make the next run find the wrong
    comment and overwrite a person's.
    """
    clean = redactor.text(text) if redactor is not None else text
    clean = clean.replace(MARKER, "")
    clean = HTML_TAG.sub("", clean)
    # A zero-width space after the sigil: it still reads as @name and GitHub does not link it.
    clean = MENTION.sub("@\u200b\\1", clean)
    clean = ISSUE_REFERENCE.sub("#\u200b\\1", clean)
    return clean.strip()


def _as_table_cell(text: str) -> str:
    """Flatten text for a Markdown table cell.

    A newline ends a table row, and a pipe starts a new cell, so a finding containing either
    would silently rearrange the table around it.
    """
    return text.replace("|", "\\|").replace("\n", " ").strip()


def verdict_of(
    state: GraphState,
    skip_reason: SkipReason | None = None,
    policy_note: str | None = None,
) -> ReportVerdict:
    """Decide what the report says happened.

    Derived from the state rather than passed in, so there is one place the label comes from
    and no way for a caller to publish "verified" over a run that verified nothing.
    """
    if skip_reason is not None or policy_note is not None:
        return ReportVerdict.SKIPPED

    result = state.latest_result
    if result is not None and result.passed and state.verified_diff is not None:
        return ReportVerdict.REPAIRED_AND_VERIFIED
    if result is not None and result.passed:
        return ReportVerdict.TESTS_PASSED

    if state.terminal_reason == "the job ran out of time":
        return ReportVerdict.DEADLINE_EXCEEDED
    if state.terminal_reason == "the sandbox or a service kept failing" or result is None:
        return ReportVerdict.INFRA_DEGRADED
    if state.patch_attempts > 0:
        return ReportVerdict.UNVERIFIED_AFTER_ATTEMPTS
    return ReportVerdict.NO_SAFE_PATCH


def render(
    state: GraphState,
    settings: Settings,
    *,
    redactor: Redactor | None = None,
    skip_reason: SkipReason | None = None,
    policy_note: str | None = None,
) -> tuple[str, ReportVerdict]:
    """Build the whole comment. Returns the body and the verdict it states.

    Every section that can contain model text goes through `sanitize`, and every section that
    can be long is bounded before it is joined -- truncating at the end would cut mid-sentence
    somewhere a reader cannot see, and might cut away the "not pushed" line.
    """
    verdict = verdict_of(state, skip_reason, policy_note)
    headline, explanation = VERDICT_BANNERS[verdict]

    sections = [
        MARKER,
        f"## PRGuard: {headline}",
        "",
        explanation,
    ]

    if skip_reason is not None or policy_note is not None:
        note = (
            sanitize(policy_note, redactor)
            if policy_note is not None
            else SKIP_EXPLANATIONS.get(skip_reason, POLICY_FALLBACK)  # type: ignore[arg-type]
        )
        sections += ["", note, "", _metadata(state, verdict)]
        return _bounded("\n".join(sections), settings), verdict

    sections += ["", _suite_section(state)]

    if state.findings:
        sections += ["", _findings_table(state.findings, redactor)]

    if state.verified_diff is not None:
        sections += ["", _diff_section(state.verified_diff, settings)]
        sections += ["", NOT_PUSHED]
    elif verdict in {ReportVerdict.UNVERIFIED_AFTER_ATTEMPTS, ReportVerdict.NO_SAFE_PATCH}:
        sections += ["", _why_there_is_no_patch(state, redactor)]

    sections += ["", _metadata(state, verdict)]
    return _bounded("\n".join(sections), settings), verdict


def _suite_section(state: GraphState) -> str:
    """What the suite did, stated as a fact rather than a number.

    "exit code 1" means nothing to most readers; "the suite failed" does, and the exit code is
    in the run metadata for anyone who wants it.
    """
    initial = state.initial_result
    if initial is None:
        return "### Tests\n\nThe suite never ran."

    lines = [
        "### Tests",
        "",
        f"- On arrival, the suite {OUTCOME_WORDS.get(initial.outcome, str(initial.outcome))}.",
    ]
    latest = state.latest_result
    if latest is not None and latest is not initial:
        word = OUTCOME_WORDS.get(latest.outcome, str(latest.outcome))
        lines.append(f"- After the last attempted patch, the suite {word}.")
    if state.patch_attempts:
        lines.append(
            f"- Patches attempted: {state.patch_attempts} "
            f"(each one run against the full suite in a fresh sandbox)."
        )
    return "\n".join(lines)


def _findings_table(findings: tuple[Finding, ...], redactor: Redactor | None) -> str:
    """The reviewer's notes, as a table of sanitized cells."""
    rows = [
        "### Review notes",
        "",
        "| Severity | What | Detail |",
        "| --- | --- | --- |",
    ]
    for finding in findings:
        severity = _as_table_cell(sanitize(finding.severity, redactor))
        title = _as_table_cell(sanitize(finding.title, redactor))
        detail = _as_table_cell(sanitize(finding.detail, redactor))
        rows.append(f"| {severity} | {title} | {detail} |")
    return "\n".join(rows)


def _diff_section(diff: str, settings: Settings) -> str:
    """The suggested patch, fenced as a diff and bounded.

    Not sanitized. A diff is checked by the patch validator, which is a far stricter reader
    than this, and escaping it would corrupt the one thing a person is meant to apply. It is
    fenced instead, in a fence longer than anything inside it.
    """
    budget = max(500, settings.comment_max_chars // 2)
    body = diff
    notice = ""
    if len(body) > budget:
        body = body[:budget]
        notice = DIFF_TRUNCATION_NOTICE

    # Longer than the longest run of backticks in the content, which is what CommonMark says
    # closes a fence. Rewriting the content instead would corrupt the one thing a person is
    # meant to apply, and a fixed three-backtick fence lets a diff containing one end the
    # block early and spill the rest into the comment as prose.
    fence = "`" * max(3, _longest_backtick_run(body) + 1)
    return f"### Suggested patch\n\n{fence}diff\n{body}{notice}\n{fence}"


def _longest_backtick_run(text: str) -> int:
    runs = BACKTICK_RUN.findall(text)
    return max((len(run) for run in runs), default=0)


def _why_there_is_no_patch(state: GraphState, redactor: Redactor | None) -> str:
    reason = sanitize(state.terminal_reason, redactor) or "no patch could be proposed"
    return f"### Why there is no patch here\n\n{reason}"


def _metadata(state: GraphState, verdict: ReportVerdict) -> str:
    """The run's own numbers, and the verified/unverified word in plain sight.

    Repeated here as well as in the banner because this is the part people quote.
    """
    usage: TokenUsage = state.usage
    verified = "verified in a sandbox" if state.verified_diff is not None else "not verified"
    return "\n".join(
        [
            "<details><summary>Run details</summary>",
            "",
            f"- Commit reviewed: `{state.pull_request.head_sha}`",
            f"- Verdict: `{verdict}` ({verified})",
            f"- Patch attempts: {state.patch_attempts}",
            f"- Infrastructure retries: {state.infrastructure_retries}",
            f"- Model tokens: {usage.input_tokens} in, {usage.output_tokens} out",
            "",
            "</details>",
        ]
    )


def _bounded(body: str, settings: Settings) -> str:
    """Keep the comment under the limit, and say so when it was cut.

    A body over GitHub's limit is rejected outright, which would turn a finished review into
    no review at all.
    """
    limit = settings.comment_max_chars
    if len(body) <= limit:
        return body
    keep = limit - len(TRUNCATION_NOTICE)
    return body[:keep] + TRUNCATION_NOTICE
