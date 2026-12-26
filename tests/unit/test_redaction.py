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


class TestRedactionByShape:
    """Credentials that belong to someone else.

    A key a repository prints from its own `.env` was never registered here and never arrives
    under a field name we chose, so redaction by value and by key both see an ordinary string.
    """

    @pytest.mark.parametrize(
        "secret",
        [
            "ghp_" + "A" * 36,
            "ghs_" + "b" * 36,
            "gho_" + "c" * 36,
            "github_pat_" + "D" * 40,
            "sk-ant-api03-" + "e" * 40,
            "sk-" + "F" * 40,
            "glpat-" + "g" * 20,
            "xoxb-123456789012-" + "h" * 20,
            "AKIAIOSFODNN7EXAMPLE",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r",
        ],
    )
    def test_a_recognisable_credential_is_removed(self, secret: str) -> None:
        redactor = Redactor()

        assert secret not in redactor.text(f"the test printed {secret} to stdout")

    def test_a_whole_private_key_block_goes_not_just_its_header(self) -> None:
        # Redacting the header alone leaves the key itself in the log, which is the opposite
        # of the point.
        body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQ"
        block = f"-----BEGIN RSA PRIVATE KEY-----\n{body}\n-----END RSA PRIVATE KEY-----"

        redacted = Redactor().text(f"before\n{block}\nafter")

        assert body not in redacted
        assert "BEGIN RSA PRIVATE KEY" not in redacted
        assert "before" in redacted
        assert "after" in redacted

    @pytest.mark.parametrize(
        "innocent",
        [
            "9f1c2a3b4d5e6f708192a3b4c5d6e7f809a1b2c3",
            "sha256:" + "a" * 64,
            "https://github.com/acme/widgets/commit/0123456789abcdef0123456789abcdef01234567",
            "collected 128 items in 4.21s",
            "a-fairly-long-branch-name-that-someone-chose",
        ],
    )
    def test_ordinary_text_is_left_alone(self, innocent: str) -> None:
        """Nothing here matches "a long opaque string".

        A forty-character hex digest is a commit SHA. PRGuard logs those deliberately, and a
        redactor that removed them would make every log line useless to whoever reads it.
        """
        assert Redactor().text(innocent) == innocent

    def test_surrounding_output_survives(self) -> None:
        redactor = Redactor()
        token = "ghp_" + "Z" * 36

        redacted = redactor.text(f"FAILED test_auth.py::test_login - token was {token}\n")

        assert redacted.startswith("FAILED test_auth.py::test_login")
        assert token not in redacted
        assert REDACTED in redacted

    def test_several_in_one_string_all_go(self) -> None:
        redactor = Redactor()
        text = f"a={'ghp_' + 'A' * 36} b={'AKIAIOSFODNN7EXAMPLE'}"

        redacted = redactor.text(text)

        assert "ghp_" not in redacted
        assert "AKIA" not in redacted

    def test_a_registered_secret_still_wins(self) -> None:
        # Registered values are certain; shapes are a guess that happens to be a good one.
        redactor = Redactor(["a-password-nobody-could-pattern-match"])

        assert "a-password-nobody-could-pattern-match" not in redactor.text(
            "env: a-password-nobody-could-pattern-match"
        )

    def test_it_reaches_into_nested_structures(self) -> None:
        # Sandbox output arrives as a mapping on its way to the database.
        redactor = Redactor()
        record = {"stdout": ["line one", "key " + "ghp_" + "Q" * 36]}

        scrubbed = redactor.scrub(record)

        assert "ghp_" not in str(scrubbed)
