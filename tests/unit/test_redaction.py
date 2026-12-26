"""Redaction is the last line of defence before text reaches a log, a prompt or a comment."""

import pytest

from app.core.redaction import REDACTED, Redactor

pytestmark = pytest.mark.unit

SECRET = "ghp_thisisafakegithubtokenvalue"


class TestSensitiveKeys:
    @pytest.mark.parametrize(
        ("key", "sensitive"),
        [
            ("token", True),
            ("github_token", True),
            ("access_token", True),
            ("api_key", True),
            ("llm_api_key", True),
            ("password", True),
            ("webhook_secret", True),
            ("app_private_key", True),
            ("Authorization", True),
            ("X-Hub-Signature-256", True),
            ("body", True),
            ("payload", True),
            # Metrics PRGuard must keep: a blunt substring match would destroy these.
            ("prompt_tokens", False),
            ("output_tokens", False),
            ("total_tokens", False),
            ("token_count", False),
            ("job_id", False),
            ("head_sha", False),
            ("exit_code", False),
        ],
    )
    def test_key_classification(self, key: str, sensitive: bool) -> None:
        assert Redactor().is_sensitive_key(key) is sensitive

    def test_sensitive_key_is_not_recursed_into(self) -> None:
        redacted = Redactor().mapping({"credentials": {"user": "me", "password": "hunter2"}})
        assert redacted == {"credentials": REDACTED}


class TestValueRedaction:
    def test_replaces_a_registered_secret_anywhere_in_text(self) -> None:
        redactor = Redactor([SECRET])
        assert redactor.text(f"auth failed for {SECRET} at line 3") == (
            f"auth failed for {REDACTED} at line 3"
        )

    def test_replaces_every_occurrence(self) -> None:
        redactor = Redactor([SECRET])
        assert redactor.text(f"{SECRET} {SECRET}").count(REDACTED) == 2

    def test_overlapping_secrets_leave_no_fragment(self) -> None:
        # The longer secret must be removed first, or its prefix would remain in the text.
        redactor = Redactor(["abcdefghij", "abcdefghijklmnop"])
        assert redactor.text("x abcdefghijklmnop y") == f"x {REDACTED} y"

    @pytest.mark.parametrize("value", ["", "short", None])
    def test_unusable_secrets_are_ignored(self, value: str | None) -> None:
        # A three-character "secret" would match ordinary prose and ruin every log line.
        redactor = Redactor([value])
        assert redactor.text("short prose stays readable") == "short prose stays readable"

    def test_duplicate_registration_is_harmless(self) -> None:
        redactor = Redactor([SECRET, SECRET])
        redactor.add_secret(SECRET)
        assert redactor.text(SECRET) == REDACTED


class TestMappings:
    def test_recurses_into_nested_structures(self) -> None:
        redactor = Redactor([SECRET])
        result = redactor.mapping(
            {
                "job_id": "j1",
                "stdout": f"export TOKEN={SECRET}",
                "nested": {"deeper": [f"{SECRET} here", "clean"]},
            }
        )
        assert result == {
            "job_id": "j1",
            "stdout": f"export TOKEN={REDACTED}",
            "nested": {"deeper": [f"{REDACTED} here", "clean"]},
        }

    def test_non_string_values_survive(self) -> None:
        result = Redactor([SECRET]).mapping({"exit_code": 1, "ok": False, "duration": 2.5})
        assert result == {"exit_code": 1, "ok": False, "duration": 2.5}

    def test_sequences_normalise_to_lists(self) -> None:
        assert Redactor().scrub(("a", "b")) == ["a", "b"]
