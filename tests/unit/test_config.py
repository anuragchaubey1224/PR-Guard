"""Settings carry the system's invariants, so the invariants are what gets tested.

Type coercion is pydantic's job. These tests cover the rules that would otherwise fail
silently in production: a queue timeout that kills a live job, a mutable sandbox tag, a
long-lived token outside local, and a deadline too short to produce any result at all.
"""

import os
import pathlib
import re
from collections.abc import Iterator
from typing import Any, cast

import pytest
from pydantic import ValidationError

from app.core.config import Environment, Settings, get_settings, unknown_prguard_variables
from app.core.exceptions import ConfigurationError

pytestmark = pytest.mark.unit

ENV_EXAMPLE = pathlib.Path(__file__).parents[2] / ".env.example"
DIGEST = "@sha256:" + "a" * 64
SECRET = "a-sufficiently-long-webhook-secret"

PRODUCTION: dict[str, Any] = {
    "env": "production",
    "github_webhook_secret": SECRET,
    "github_app_id": 1,
    "github_app_private_key_path": "/run/secrets/key.pem",
    "github_installation_id": 2,
    "llm_api_key": "sk-fake-key-value",
    "llm_model": "some-model-id",
    "sandbox_image": f"ghcr.io/x/prguard-sandbox{DIGEST}",
}


@pytest.fixture(autouse=True)
def _hermetic_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A developer's own PRGUARD_ variables must not decide whether these tests pass."""
    for name in [k for k in os.environ if k.startswith("PRGUARD_")]:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def build(**overrides: Any) -> Settings:
    """Settings built from explicit values only, ignoring any local .env file."""
    return Settings(_env_file=None, **overrides)


class TestEnvExampleContract:
    """.env.example is the published contract; drift between it and Settings is a bug."""

    @staticmethod
    def documented_names() -> set[str]:
        text = ENV_EXAMPLE.read_text()
        return {
            match.group(1).lower()
            for match in re.finditer(r"^PRGUARD_([A-Z0-9_]+)=", text, re.MULTILINE)
        }

    def test_every_documented_variable_exists(self) -> None:
        undeclared = self.documented_names() - set(Settings.model_fields)
        assert undeclared == set(), f".env.example documents unknown settings: {undeclared}"

    def test_every_setting_is_documented(self) -> None:
        undocumented = set(Settings.model_fields) - self.documented_names()
        assert undocumented == set(), f"settings missing from .env.example: {undocumented}"

    def test_a_freshly_copied_example_validates(self) -> None:
        # `cp .env.example .env` is the documented first step, so the file as shipped must
        # load: no blank that parses as an empty string, and no placeholder that looks
        # like a real value and trips a cross-field rule.
        settings = Settings(_env_file=str(ENV_EXAMPLE))
        assert settings.env is Environment.LOCAL
        assert settings.secret_values() == ()

    def test_variables_belonging_to_other_services_are_ignored(
        self, tmp_path: pathlib.Path
    ) -> None:
        # A dotenv file is shared with the database container, which reads POSTGRES_*.
        env_file = tmp_path / ".env"
        env_file.write_text("POSTGRES_PASSWORD=whatever\nPRGUARD_SANDBOX_MEMORY=512m\n")
        assert Settings(_env_file=str(env_file)).sandbox_memory == "512m"


class TestDefaults:
    def test_local_needs_no_configuration(self) -> None:
        settings = build()
        assert settings.env is Environment.LOCAL
        assert settings.env.is_local is True

    def test_defaults_match_the_documented_limits(self) -> None:
        settings = build()
        assert settings.max_patch_attempts == 3
        assert settings.job_deadline_seconds == 1_200.0
        assert settings.arq_job_timeout_seconds == 1_800.0
        assert settings.sandbox_memory == "256m"
        assert settings.sandbox_pids_limit == 128
        assert settings.comment_max_chars == 60_000

    def test_misspelled_variables_are_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A typo in a limit name would otherwise leave the default silently in force.
        monkeypatch.setenv("PRGUARD_SANDOX_MEMORY", "512m")
        assert unknown_prguard_variables(env_file=None) == ["PRGUARD_SANDOX_MEMORY"]
        with pytest.raises(ConfigurationError, match="unknown PRGUARD_ variables"):
            get_settings()

    def test_known_variables_pass_the_guard(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PRGUARD_SANDBOX_MEMORY", "512m")
        assert unknown_prguard_variables(env_file=None) == []

    def test_settings_are_frozen(self) -> None:
        # mypy already rejects this statically -- a frozen model exposes read-only
        # properties -- but the runtime guarantee is what stops a drifting process.
        with pytest.raises(ValidationError):
            build().sandbox_memory = "512m"  # type: ignore[misc]


class TestBlankValues:
    """A copied .env.example has bare `NAME=` lines, which mean unset, not empty string."""

    def test_blank_optional_credential_is_absent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PRGUARD_GITHUB_APP_ID", "")
        monkeypatch.setenv("PRGUARD_LLM_API_KEY", "   ")
        settings = Settings(_env_file=None)
        assert settings.github_app_id is None
        assert settings.llm_api_key is None

    def test_blank_allowlist_is_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PRGUARD_BOT_AUTHOR_ALLOWLIST", "")
        assert Settings(_env_file=None).bot_author_allowlist == ()


class TestParsing:
    def test_allowlist_splits_and_trims(self) -> None:
        settings = build(bot_author_allowlist="dependabot[bot], renovate[bot] ,")
        assert settings.bot_author_allowlist == ("dependabot[bot]", "renovate[bot]")

    def test_log_level_is_normalised(self) -> None:
        assert build(log_level="debug").log_level == "DEBUG"

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("log_level", "chatty"),
            ("database_url", "postgresql://prguard@localhost/prguard"),
            ("redis_url", "http://localhost:6379"),
            ("sandbox_memory", "256mb"),
            ("sandbox_tmpfs_size", "big"),
            ("workspace_root", "relative/path"),
            ("github_webhook_secret", "tooshort"),
            ("max_patch_attempts", 4),
            ("comment_max_chars", 70_000),
            ("sandbox_cpus", 0),
        ],
    )
    def test_rejected_values(self, field: str, value: object) -> None:
        with pytest.raises(ValidationError):
            build(**{field: value})

    def test_async_driver_is_required(self) -> None:
        # A synchronous driver blocks the event loop on every query rather than failing.
        settings = build(database_url="postgresql+asyncpg://u:p@db:5432/prguard")
        assert settings.database_url.startswith("postgresql+asyncpg://")


class TestDeadlineInvariants:
    def test_queue_timeout_must_outlive_the_deadline(self) -> None:
        with pytest.raises(ValidationError, match="must exceed job_deadline_seconds"):
            build(job_deadline_seconds=1_800.0, arq_job_timeout_seconds=1_800.0)

    def test_deadline_must_cover_one_test_run(self) -> None:
        with pytest.raises(ValidationError, match="too short for one test run"):
            build(job_deadline_seconds=300.0, arq_job_timeout_seconds=1_800.0)

    def test_tightened_timeouts_allow_a_shorter_deadline(self) -> None:
        settings = build(
            checkout_timeout_seconds=60.0,
            wheel_download_timeout_seconds=60.0,
            deps_install_timeout_seconds=60.0,
            pytest_timeout_seconds=60.0,
            job_deadline_seconds=300.0,
            arq_job_timeout_seconds=600.0,
        )
        assert settings.job_deadline_seconds == 300.0


class TestGitHubAuthModes:
    def test_token_is_allowed_locally(self) -> None:
        assert build(github_token="local-dev-token").github_token is not None

    def test_app_credentials_must_be_complete(self) -> None:
        with pytest.raises(ValidationError, match="needs all of"):
            build(github_app_id=1)

    def test_both_modes_at_once_is_ambiguous(self) -> None:
        with pytest.raises(ValidationError, match="not both"):
            build(
                github_app_id=1,
                github_app_private_key_path="/k.pem",
                github_installation_id=2,
                github_token="t",
            )

    def test_token_is_refused_outside_local(self) -> None:
        values = PRODUCTION | {
            "github_app_id": None,
            "github_app_private_key_path": None,
            "github_installation_id": None,
            "github_token": "long-lived-token",
        }
        with pytest.raises(ValidationError, match="not permitted in production"):
            build(**values)

    def test_credentials_are_required_outside_local(self) -> None:
        values = PRODUCTION | {
            "github_app_id": None,
            "github_app_private_key_path": None,
            "github_installation_id": None,
        }
        with pytest.raises(ValidationError, match="required outside local"):
            build(**values)


class TestProductionHardening:
    def test_a_complete_production_configuration_is_valid(self) -> None:
        settings = build(**PRODUCTION)
        assert settings.env is Environment.PRODUCTION
        assert settings.env.is_local is False

    @pytest.mark.parametrize(
        "omitted",
        ["github_webhook_secret", "llm_api_key", "llm_model", "sandbox_image"],
    )
    def test_safety_settings_are_not_optional(self, omitted: str) -> None:
        with pytest.raises(ValidationError, match="required outside local"):
            build(**(PRODUCTION | {omitted: None}))

    def test_sandbox_image_must_be_digest_pinned(self) -> None:
        # A tag can be repointed after review; the image that runs untrusted code must be
        # the exact bytes CI built.
        with pytest.raises(ValidationError, match="digest"):
            build(**(PRODUCTION | {"sandbox_image": "ghcr.io/x/prguard-sandbox:latest"}))

    def test_a_tag_is_acceptable_locally(self) -> None:
        assert build(sandbox_image="prguard-sandbox:dev").sandbox_image is not None


class TestSecretHandling:
    def test_credentials_do_not_appear_in_repr(self) -> None:
        settings = build(github_webhook_secret=SECRET, llm_api_key="sk-fake-key-value")
        assert SECRET not in repr(settings)
        assert "sk-fake-key-value" not in repr(settings)

    def test_secret_values_feed_the_log_redactor(self) -> None:
        settings = build(github_webhook_secret=SECRET, llm_api_key="sk-fake-key-value")
        assert set(settings.secret_values()) == {SECRET, "sk-fake-key-value"}

    def test_unset_credentials_are_not_registered(self) -> None:
        assert build().secret_values() == ()


class TestGetSettings:
    def test_is_cached(self) -> None:
        assert get_settings() is get_settings()

    def test_invalid_configuration_is_fatal_and_named(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PRGUARD_SANDBOX_MEMORY", "enormous")
        with pytest.raises(ConfigurationError) as caught:
            get_settings()
        errors = cast(list[dict[str, str]], caught.value.context["errors"])
        assert "sandbox_memory" in [entry["field"] for entry in errors]
        assert caught.value.retryable is False
