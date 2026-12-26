"""What gets published, and what cannot be.

The gate is two claims: every variant says verified or unverified without ambiguity, and no
rendered body contains a token, an environment value, a live mention or an unbounded
traceback. Both are checked across every variant rather than one at a time, because the one
that matters is whichever variant nobody wrote a test for.
"""

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from app.agent.state import Finding, GraphState, PullRequest, SuiteResult
from app.core.config import Settings
from app.core.enums import ReportVerdict, SkipReason, SuiteOutcome
from app.core.redaction import REDACTED, Redactor
from app.services import report_formatter as fmt
from app.services.report_formatter import MARKER, NOT_PUSHED, render, sanitize, verdict_of

pytestmark = pytest.mark.unit

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
SHA = "c0ffee" + "0" * 34
PASSED = SuiteResult(outcome=SuiteOutcome.PASSED, stdout="1 passed")
FAILED = SuiteResult(outcome=SuiteOutcome.FAILED, stdout="E assert 4 == 5", exit_code=1)
OOM = SuiteResult(outcome=SuiteOutcome.OUT_OF_MEMORY, exit_code=137)
A_DIFF = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-return a - b\n+return a + b\n"


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


def a_state(**overrides: Any) -> GraphState:
    base: dict[str, Any] = {
        "pull_request": PullRequest(
            job_id=uuid4(),
            repository="owner/repo",
            number=7,
            head_sha=SHA,
            base_sha="b" * 40,
            title="Fix addition",
            body="The sign was wrong.",
        ),
        "deadline_at": NOW + timedelta(minutes=10),
    }
    base.update(overrides)
    return GraphState(**base)


#: One state per variant the plan names, so every test below can run over all of them.
VARIANTS: dict[str, tuple[GraphState, dict[str, Any]]] = {
    "passing_with_review": (
        a_state(
            initial_result=PASSED,
            latest_result=PASSED,
            findings=(Finding(title="Narrow test", detail="Only the happy path is covered."),),
        ),
        {},
    ),
    "repaired_and_verified": (
        a_state(
            initial_result=FAILED,
            latest_result=PASSED,
            verified_diff=A_DIFF,
            patch_attempts=1,
            findings=(Finding(title="Addresses the cause", detail="The operator was wrong."),),
        ),
        {},
    ),
    "unverified_after_three": (
        a_state(
            initial_result=FAILED,
            latest_result=FAILED,
            patch_attempts=3,
            terminal_reason="no patch passed the suite within the attempt limit",
        ),
        {},
    ),
    "no_safe_patch": (
        a_state(
            initial_result=FAILED,
            latest_result=FAILED,
            terminal_reason="dependency change required",
        ),
        {},
    ),
    "infra_degraded": (
        a_state(terminal_reason="the sandbox or a service kept failing", infrastructure_retries=3),
        {},
    ),
    "deadline_exceeded": (
        a_state(
            initial_result=FAILED, latest_result=FAILED, terminal_reason="the job ran out of time"
        ),
        {},
    ),
    "skipped_fork": (a_state(), {"skip_reason": SkipReason.FORK}),
    "skipped_draft": (a_state(), {"skip_reason": SkipReason.DRAFT}),
    "skipped_bot": (a_state(), {"skip_reason": SkipReason.BOT_AUTHOR}),
    "skipped_by_policy": (a_state(), {"policy_note": "The repository is larger than the limit."}),
    "suite_out_of_memory": (a_state(initial_result=OOM, latest_result=OOM), {}),
}


def rendered(name: str, **overrides: Any) -> tuple[str, ReportVerdict]:
    state, kwargs = VARIANTS[name]
    return render(state, settings(**overrides.pop("settings", {})), **{**kwargs, **overrides})


class TestTheSanitizer:
    @pytest.mark.parametrize(
        "text",
        ["@everyone please look", "cc @everyone", "ping @org/team-name", "thanks @alice"],
    )
    def test_a_mention_cannot_notify_anyone(self, text: str) -> None:
        """A crafted `@everyone` in model output would notify a whole organization.

        And the text that produced it came from a pull request a stranger wrote.
        """
        clean = sanitize(text)

        assert not re.search(r"(?<![\w/\u200b])@[A-Za-z0-9]", clean)
        assert "\u200b" in clean

    def test_the_name_is_still_readable(self) -> None:
        # Neutralized, not deleted: a review note about `@alice`'s change should still name
        # her, it just must not ping her.
        clean = sanitize("thanks @alice")

        assert "alice" in clean

    @pytest.mark.parametrize("text", ["see #1", "closes #4321", "fixes #12 and #13"])
    def test_an_issue_reference_cannot_cross_link(self, text: str) -> None:
        # `#1` leaves a backlink in somebody else's thread.
        clean = sanitize(text)

        assert not re.search(r"(?<![\w/\u200b])#\d", clean)

    @pytest.mark.parametrize(
        "text",
        [
            '<img src="https://tracker.invalid/x.png">',
            "<script>alert(1)</script>",
            "<details><summary>hidden</summary>payload</details>",
            '<a href="https://phish.invalid">click</a>',
        ],
    )
    def test_raw_html_is_removed(self, text: str) -> None:
        """An `<img>` whose source is a URL turns a comment into a tracking pixel.

        Fired by everyone who opens the page, which on a busy repository is a lot of people.
        """
        clean = sanitize(text)

        assert "<" not in clean
        assert ">" not in clean

    def test_the_marker_cannot_come_from_the_model(self) -> None:
        """Because the next run finds its own comment by that marker.

        A model that emitted one could make the next run edit a person's comment instead.
        """
        clean = sanitize(f"here is my report {MARKER} end")

        assert MARKER not in clean

    def test_a_secret_goes_before_anything_reshapes_the_text(self) -> None:
        redactor = Redactor()
        token = "ghs_" + "A" * 36
        redactor.add_secret(token)

        clean = sanitize(f"the suite printed {token}", redactor)

        assert token not in clean
        assert REDACTED in clean

    def test_a_secret_nobody_registered_is_still_removed(self) -> None:
        clean = sanitize("key=AKIAIOSFODNN7EXAMPLE", Redactor())

        assert "AKIAIOSFODNN7EXAMPLE" not in clean

    def test_an_email_address_is_not_mangled(self) -> None:
        # The lookbehind exists for this: `a@b.com` is not a mention, and escaping the `@` in
        # an address makes the report wrong about what the code contains.
        assert sanitize("contact dev@example.com") == "contact dev@example.com"

    def test_a_path_is_not_mistaken_for_a_mention(self) -> None:
        assert sanitize("see node_modules/@scope/pkg") == "see node_modules/@scope/pkg"


class TestEveryVariantRenders:
    @pytest.mark.parametrize("name", list(VARIANTS))
    def test_it_carries_the_marker_exactly_once(self, name: str) -> None:
        # Once, because the next run finds the comment by it and two would be ambiguous.
        body, _ = rendered(name)

        assert body.count(MARKER) == 1
        assert body.startswith(MARKER)

    @pytest.mark.parametrize("name", list(VARIANTS))
    def test_it_says_verified_or_not_in_so_many_words(self, name: str) -> None:
        """The gate's first claim.

        A reader must never have to infer it. "The tests passed" and "a patch made them pass"
        are different events and the comment has to distinguish them without being parsed.
        """
        body, _ = rendered(name)

        assert ("verified in a sandbox" in body) or ("not verified" in body)

    @pytest.mark.parametrize("name", list(VARIANTS))
    def test_it_names_the_commit_it_reviewed(self, name: str) -> None:
        body, _ = rendered(name)

        assert SHA in body

    @pytest.mark.parametrize("name", list(VARIANTS))
    def test_it_fits_in_a_comment(self, name: str) -> None:
        body, _ = rendered(name)

        assert len(body) <= settings().comment_max_chars

    @pytest.mark.parametrize("name", list(VARIANTS))
    def test_it_is_not_empty_beyond_the_marker(self, name: str) -> None:
        body, _ = rendered(name)

        assert len(body) > len(MARKER) + 80

    @pytest.mark.parametrize("name", list(VARIANTS))
    def test_rendering_is_deterministic(self, name: str) -> None:
        # A golden snapshot is worth nothing if the same state renders two ways.
        first, _ = rendered(name)
        second, _ = rendered(name)

        assert first == second


class TestTheVerdicts:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("passing_with_review", ReportVerdict.TESTS_PASSED),
            ("repaired_and_verified", ReportVerdict.REPAIRED_AND_VERIFIED),
            ("unverified_after_three", ReportVerdict.UNVERIFIED_AFTER_ATTEMPTS),
            ("no_safe_patch", ReportVerdict.NO_SAFE_PATCH),
            ("infra_degraded", ReportVerdict.INFRA_DEGRADED),
            ("deadline_exceeded", ReportVerdict.DEADLINE_EXCEEDED),
            ("skipped_fork", ReportVerdict.SKIPPED),
            ("skipped_by_policy", ReportVerdict.SKIPPED),
        ],
    )
    def test_the_state_decides_the_label(self, name: str, expected: ReportVerdict) -> None:
        """Derived from the state, never passed in.

        One place the label comes from, and no way for a caller to publish "verified" over a
        run that verified nothing.
        """
        _, verdict = rendered(name)

        assert verdict is expected

    def test_a_pass_without_a_patch_is_not_called_a_repair(self) -> None:
        state = a_state(initial_result=PASSED, latest_result=PASSED)

        assert verdict_of(state) is ReportVerdict.TESTS_PASSED

    def test_a_pass_with_a_verified_patch_is_called_one(self) -> None:
        state = a_state(initial_result=FAILED, latest_result=PASSED, verified_diff=A_DIFF)

        assert verdict_of(state) is ReportVerdict.REPAIRED_AND_VERIFIED

    def test_a_run_with_no_suite_result_blames_the_infrastructure(self) -> None:
        # Not the code. Nothing was learned about the code.
        assert verdict_of(a_state()) is ReportVerdict.INFRA_DEGRADED

    @pytest.mark.parametrize("verdict", list(ReportVerdict))
    def test_every_verdict_has_a_banner(self, verdict: ReportVerdict) -> None:
        headline, explanation = fmt.VERDICT_BANNERS[verdict]

        assert headline
        assert explanation

    @pytest.mark.parametrize("reason", list(SkipReason))
    def test_every_skip_reason_is_explained(self, reason: SkipReason) -> None:
        assert fmt.SKIP_EXPLANATIONS[reason]


class TestThePatchIsNeverPresentedAsApplied:
    def test_a_report_with_a_diff_says_it_was_not_pushed(self) -> None:
        """The single most important sentence in the comment.

        A reader who skims and assumes the agent already pushed will go looking for a commit
        that is not there.
        """
        body, _ = rendered("repaired_and_verified")

        assert NOT_PUSHED in body
        assert "never commits, pushes, merges or approves" in body

    def test_the_diff_is_fenced_as_a_diff(self) -> None:
        body, _ = rendered("repaired_and_verified")

        assert "```diff" in body
        assert "+return a + b" in body

    def test_a_diff_containing_a_fence_cannot_end_the_block_early(self) -> None:
        """CommonMark closes a fence on a run of backticks, so the wrapper has to be longer.

        A three-backtick wrapper would let the rest of the diff spill into the comment as
        prose, which is both unreadable and a way to smuggle rendered Markdown out of a code
        block.
        """
        hostile = "--- a/x.md\n+++ b/x.md\n@@ -1 +1 @@\n-a\n+```\n+# Injected heading\n"
        state = a_state(initial_result=FAILED, latest_result=PASSED, verified_diff=hostile)

        body, _ = render(state, settings())

        opening = re.search(r"^(`{3,})diff$", body, re.MULTILINE)
        assert opening is not None
        assert len(opening.group(1)) >= 4

    def test_a_report_without_a_diff_does_not_claim_one(self) -> None:
        body, _ = rendered("unverified_after_three")

        assert "```diff" not in body
        assert "Suggested patch" not in body


class TestNothingUnboundedGetsIn:
    def test_an_enormous_traceback_does_not_reach_the_comment(self) -> None:
        """The gate's second claim.

        The suite's raw output is never published at all -- the report says what the suite
        did, and a reader who wants the traceback has the Actions log.
        """
        huge = "\n".join(f'  File "frame_{n}.py", line {n}' for n in range(50_000))
        state = a_state(
            initial_result=SuiteResult(outcome=SuiteOutcome.FAILED, stdout=huge, exit_code=1),
            latest_result=SuiteResult(outcome=SuiteOutcome.FAILED, stdout=huge, exit_code=1),
            patch_attempts=3,
        )

        body, _ = render(state, settings())

        assert "frame_40000.py" not in body
        assert len(body) < 5_000

    def test_an_enormous_diff_is_truncated_with_a_notice(self) -> None:
        state = a_state(
            initial_result=FAILED,
            latest_result=PASSED,
            verified_diff="+x = 1\n" * 50_000,
            patch_attempts=1,
        )

        body, _ = render(state, settings())

        assert len(body) <= settings().comment_max_chars
        assert "truncated" in body

    def test_a_body_over_the_limit_is_cut_and_says_so(self) -> None:
        # Silent truncation would leave a reader wondering what they were not shown.
        state = a_state(
            initial_result=FAILED,
            latest_result=PASSED,
            verified_diff=A_DIFF,
            findings=tuple(Finding(title=f"note {n}", detail="x" * 200) for n in range(500)),
            patch_attempts=1,
        )
        tiny = settings(comment_max_chars=2_000)

        body, _ = render(state, tiny)

        assert len(body) <= 2_000
        assert fmt.TRUNCATION_NOTICE.strip() in body

    def test_a_finding_cannot_rearrange_the_table(self) -> None:
        """A pipe starts a new cell and a newline ends the row.

        A finding containing either would silently restructure the table around it, which is
        how a generated note comes to look like a column heading.
        """
        state = a_state(
            initial_result=PASSED,
            latest_result=PASSED,
            findings=(
                Finding(title="a | b", detail="line one\nline two\n| --- | --- |", severity="note"),
            ),
        )

        body, _ = render(state, settings())

        table = [line for line in body.splitlines() if line.startswith("| ")]

        assert len(table) == 3  # the header, its rule, and one row
        # Counting unescaped pipes, which are the ones that make cells: an escaped `\|` is a
        # literal character in a cell and must not open another.
        assert all(len(re.findall(r"(?<!\\)\|", line)) == 4 for line in table)


class TestModelTextIsSanitizedOnTheWayOut:
    @pytest.mark.parametrize("name", list(VARIANTS))
    def test_no_variant_leaves_a_live_mention(self, name: str) -> None:
        body, _ = rendered(name)

        assert not re.search(r"(?<![\w/\u200b])@[A-Za-z0-9]", body)

    def test_a_finding_full_of_mentions_is_neutralized(self) -> None:
        state = a_state(
            initial_result=PASSED,
            latest_result=PASSED,
            findings=(
                Finding(
                    title="@everyone",
                    detail="cc @org/security and see #1337",
                    severity="blocker",
                ),
            ),
        )

        body, _ = render(state, settings())

        assert not re.search(r"(?<![\w/\u200b])@[A-Za-z0-9]", body)
        assert not re.search(r"(?<![\w/\u200b])#\d", body)
        assert "everyone" in body  # still readable, just not a ping

    def test_a_secret_in_a_finding_is_redacted(self) -> None:
        redactor = Redactor()
        token = "ghp_" + "B" * 36
        redactor.add_secret(token)
        state = a_state(
            initial_result=PASSED,
            latest_result=PASSED,
            findings=(Finding(title="leak", detail=f"the config holds {token}"),),
        )

        body, _ = render(state, settings(), redactor=redactor)

        assert token not in body
        assert REDACTED in body

    @pytest.mark.parametrize("name", list(VARIANTS))
    def test_no_variant_contains_an_environment_value(self, name: str) -> None:
        """Nothing from `Settings` reaches a report.

        Checked by rendering with recognisable values in every secret field and looking for
        them, rather than by reading the code -- a template that interpolated one would pass
        any test that did not happen to set it.
        """
        marked = settings(
            llm_api_key="sk-ant-CANARY-LLM",
            github_webhook_secret="CANARY-WEBHOOK-SECRET-VALUE",
            postgres_dsn="postgresql+asyncpg://u:CANARY-PG@localhost/db",
            redis_dsn="redis://localhost:6379/0",
        )
        state, kwargs = VARIANTS[name]

        body, _ = render(state, marked, **kwargs)

        assert "CANARY" not in body

    def test_html_in_a_finding_is_stripped(self) -> None:
        state = a_state(
            initial_result=PASSED,
            latest_result=PASSED,
            findings=(Finding(title="x", detail='<img src="https://tracker.invalid/p.gif">'),),
        )

        body, _ = render(state, settings())

        assert "tracker.invalid" not in body or "<img" not in body
        assert "<img" not in body


class TestGoldenSnapshots:
    """The whole body for each variant, so an accidental rewording is visible in a diff.

    Snapshots of the structure rather than byte-for-byte prose: a test that pins every word
    is a test that gets regenerated without being read, and then it pins nothing.
    """

    @pytest.mark.parametrize(
        ("name", "must_contain"),
        [
            ("passing_with_review", ["Tests passed", "the suite passed", "Review notes"]),
            (
                "repaired_and_verified",
                ["Suggested fix, verified", "```diff", "not pushed", "Patches attempted: 1"],
            ),
            ("unverified_after_three", ["Not fixed", "Patches attempted: 3", "no patch passed"]),
            ("no_safe_patch", ["Not fixed", "dependency change required"]),
            ("infra_degraded", ["Could not finish", "says nothing about your code"]),
            ("deadline_exceeded", ["Could not finish in time", "ran out of time"]),
            ("skipped_fork", ["Not reviewed", "comes from a fork"]),
            ("skipped_draft", ["Not reviewed", "Mark it ready for review"]),
            ("skipped_by_policy", ["Not reviewed", "larger than the limit"]),
            ("suite_out_of_memory", ["too much memory"]),
        ],
    )
    def test_the_body_says_what_it_should(self, name: str, must_contain: list[str]) -> None:
        body, _ = rendered(name)
        lowered = body.lower()

        for phrase in must_contain:
            assert phrase.lower() in lowered, f"{name} is missing {phrase!r}"

    def test_a_passing_report_mentions_no_patch_attempts(self) -> None:
        body, _ = rendered("passing_with_review")

        assert "Patches attempted" not in body

    def test_an_infrastructure_report_does_not_blame_the_code(self) -> None:
        """Because it learned nothing about the code.

        A comment that said "your tests failed" after a Docker outage would be a lie, and the
        kind that makes people stop reading the agent's comments.
        """
        body, _ = rendered("infra_degraded")

        assert "says nothing about your code" in body
        assert "Suggested patch" not in body
