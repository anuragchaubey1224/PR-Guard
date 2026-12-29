"""Typed, environment-backed settings.

Boundary: the only place the process environment is read. Every limit, timeout and
credential is declared here with validation, so no module invents a magic number.
The names and safe defaults are mirrored in .env.example.

Field names deliberately mirror the environment variables one-for-one: `sandbox_memory`
is `PRGUARD_SANDBOX_MEMORY`. Grouping is by section comment rather than by nested model,
because an operator reading .env.example and a developer reading this file should be
looking at the same names.

Validation here is not type-checking. It encodes the invariants that would otherwise fail
silently in production: a queue timeout below the job deadline, a sandbox image referenced
by a mutable tag, a personal access token in a production deployment, or a deadline too
short for a single test run to finish.
"""

import logging
import os
import pathlib
import re
from enum import StrEnum, unique
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.core.enums import MAX_PATCH_ATTEMPTS
from app.core.exceptions import ConfigurationError

ENV_FILE = ".env"
"""The dotenv file both the settings source and the unknown-variable guard read."""

_DOCKER_SIZE = re.compile(r"^\d+[bkmg]$")
_IMAGE_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")

PositiveInt = Annotated[int, Field(gt=0)]
PositiveFloat = Annotated[float, Field(gt=0)]
NonNegativeInt = Annotated[int, Field(ge=0)]


@unique
class Environment(StrEnum):
    """Which deployment this process is. Drives whether hardening rules are enforced."""

    LOCAL = "local"
    STAGING = "staging"
    PRODUCTION = "production"

    @property
    def is_local(self) -> bool:
        return self is Environment.LOCAL


class Settings(BaseSettings):
    """The complete PRGuard configuration contract.

    Frozen, so a running process cannot drift from the values it validated at startup.

    Extra inputs are ignored rather than forbidden, because a dotenv file legitimately
    carries variables that belong to other services -- `POSTGRES_PASSWORD` is read by the
    database container, not by this process. Typo protection is not lost: `get_settings`
    rejects any `PRGUARD_` variable that matches no field, which is the case that would
    otherwise leave a default silently in force.
    """

    model_config = SettingsConfigDict(
        env_prefix="PRGUARD_",
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        frozen=True,
    )

    # ------------------------------------------------------------------ runtime ---
    env: Environment = Environment.LOCAL
    log_level: str = "INFO"

    # ----------------------------------------------------------------- database ---
    database_url: str = "postgresql+asyncpg://prguard:prguard@localhost:5432/prguard"
    database_pool_size: PositiveInt = 5
    database_pool_timeout_seconds: PositiveFloat = 10.0

    # -------------------------------------------------------------------- redis ---
    redis_url: str = "redis://localhost:6379/0"

    # ------------------------------------------------------------------- github ---
    github_webhook_secret: SecretStr | None = None
    github_app_id: int | None = None
    github_app_private_key_path: str | None = None
    github_installation_id: int | None = None
    github_token: SecretStr | None = None
    github_api_timeout_seconds: PositiveFloat = 20.0
    # The App's slug, which is how its comments are authored (`<slug>[bot]`). Needed to
    # recognise our own comment again: the marker alone would also match a person quoting it.
    github_app_slug: str = "prguard"

    # ---------------------------------------------------------------------- llm ---
    llm_provider: str = "anthropic"
    llm_model: str | None = None
    llm_api_key: SecretStr | None = None
    # Any endpoint that speaks the Anthropic Messages API: a gateway, a proxy, a local
    # stand-in. Left unset, the SDK's own default is used. Give the host without the
    # version segment -- the SDK appends `/v1/messages` itself.
    llm_base_url: str | None = None
    # Whether that endpoint understands `output_config`, which carries two things this
    # system uses: the effort level, and the JSON schema the reply is held to.
    #
    # It is a separate switch rather than something inferred from the base URL, because
    # "is this Anthropic" and "does this gateway implement the newest fields" are
    # different questions, and a gateway can start supporting them without changing its
    # address. Turned off, the schema is asked for in the prompt instead and the reply is
    # parsed and retried rather than enforced -- weaker, and the reason the default is on.
    llm_supports_output_config: bool = True
    llm_call_timeout_seconds: PositiveFloat = 60.0
    # Attempts in total, not retries after the first. Spent by the provider SDK's own backoff
    # rather than by a loop here: two retry layers multiply, and the product can outlive the
    # job's whole deadline.
    llm_max_attempts: PositiveInt = 3
    # The provider's own default for this model, set explicitly because it differs from the
    # previous generation's and because a silent default is not a decision.
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    llm_max_calls_per_job: PositiveInt = 12
    llm_max_input_tokens_per_job: PositiveInt = 120_000
    llm_max_output_tokens_per_job: PositiveInt = 20_000
    llm_max_tokens_per_day: PositiveInt = 2_000_000

    # ---------------------------------------------------------------- ingestion ---
    max_webhook_body_bytes: PositiveInt = 2_097_152
    skip_forks: bool = True
    skip_drafts: bool = True
    # NoDecode: without it pydantic-settings tries to JSON-decode the variable before any
    # validator runs, so the blank line shipped in .env.example would abort startup.
    bot_author_allowlist: Annotated[tuple[str, ...], NoDecode] = ()

    # ----------------------------------------------------------------- checkout ---
    workspace_root: str = "/var/lib/prguard/workspaces"
    checkout_max_bytes: PositiveInt = 209_715_200
    checkout_max_files: PositiveInt = 20_000
    checkout_timeout_seconds: PositiveFloat = 120.0

    # ------------------------------------------------------------- dependencies ---
    max_requirements: PositiveInt = 200
    max_requirements_bytes: PositiveInt = 65_536
    wheel_download_timeout_seconds: PositiveFloat = 300.0
    wheel_cache_max_bytes: PositiveInt = 262_144_000
    deps_install_timeout_seconds: PositiveFloat = 180.0

    # ------------------------------------------------------------------ sandbox ---
    sandbox_image: str | None = None
    deps_image: str | None = None
    sandbox_memory: str = "256m"
    sandbox_cpus: PositiveFloat = 0.5
    sandbox_pids_limit: PositiveInt = 128
    sandbox_tmpfs_size: str = "64m"
    pytest_timeout_seconds: PositiveFloat = 300.0
    verify_timeout_seconds: PositiveFloat = 300.0
    captured_output_max_bytes: PositiveInt = 262_144
    captured_output_max_lines: PositiveInt = 2_000

    # ------------------------------------------------------------- patch policy ---
    # The ceiling is architectural, not a tuning knob; see app.core.enums.
    max_patch_attempts: Annotated[int, Field(ge=1, le=MAX_PATCH_ATTEMPTS)] = MAX_PATCH_ATTEMPTS
    diff_max_files: PositiveInt = 20
    diff_max_hunks: PositiveInt = 200
    diff_max_bytes: PositiveInt = 65_536

    # ---------------------------------------------------- deadlines and retries ---
    job_deadline_seconds: PositiveFloat = 1_200.0
    arq_job_timeout_seconds: PositiveFloat = 1_800.0
    worker_drain_timeout_seconds: PositiveFloat = 60.0
    infra_retries_per_phase: NonNegativeInt = 2
    infra_retries_per_job: NonNegativeInt = 5
    outbox_poll_interval_seconds: PositiveFloat = 1.0
    outbox_max_attempts: PositiveInt = 10
    outbox_backoff_cap_seconds: PositiveFloat = 60.0

    # -------------------------------------------------------------- publication ---
    # GitHub rejects a comment body over 65536 characters.
    comment_max_chars: Annotated[int, Field(gt=0, le=65_536)] = 60_000

    # ------------------------------------------------------------------ janitor ---
    janitor_interval_seconds: PositiveFloat = 300.0
    janitor_workspace_age_seconds: PositiveFloat = 3_600.0

    # ---------------------------------------------------------------- retention ---
    audit_retention_days: PositiveInt = 30
    report_retention_days: PositiveInt = 180

    # ------------------------------------------------------------------ parsing ---

    @model_validator(mode="before")
    @classmethod
    def _blank_means_unset(cls, data: object) -> object:
        """Treat an empty or whitespace-only variable as absent.

        .env.example ships required credentials as bare `NAME=` lines, so a copied file
        must not be read as "the API key is the empty string".
        """
        if not isinstance(data, dict):
            return data
        return {k: (None if isinstance(v, str) and not v.strip() else v) for k, v in data.items()}

    @field_validator("bot_author_allowlist", mode="before")
    @classmethod
    def _split_allowlist(cls, value: object) -> object:
        if value is None:
            return ()
        if isinstance(value, str):
            return tuple(part.strip() for part in value.split(",") if part.strip())
        return value

    @field_validator("log_level")
    @classmethod
    def _known_log_level(cls, value: str) -> str:
        level = value.upper()
        if level not in logging.getLevelNamesMapping():
            raise ValueError(f"unknown log level {value!r}")
        return level

    @field_validator("database_url")
    @classmethod
    def _async_driver(cls, value: str) -> str:
        # A synchronous driver would block the event loop on every query instead of
        # failing loudly, so the driver is checked rather than assumed.
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("database_url must use the postgresql+asyncpg driver")
        return value

    @field_validator("redis_url")
    @classmethod
    def _redis_scheme(cls, value: str) -> str:
        if not value.startswith(("redis://", "rediss://", "unix://")):
            raise ValueError("redis_url must start with redis://, rediss:// or unix://")
        return value

    @field_validator("sandbox_memory", "sandbox_tmpfs_size")
    @classmethod
    def _docker_size(cls, value: str) -> str:
        if not _DOCKER_SIZE.match(value.lower()):
            raise ValueError("expected a Docker size such as 256m or 1g")
        return value.lower()

    @field_validator("workspace_root")
    @classmethod
    def _absolute_workspace(cls, value: str) -> str:
        if not PurePosixPath(value).is_absolute():
            raise ValueError("workspace_root must be an absolute path")
        return value

    @field_validator("github_webhook_secret")
    @classmethod
    def _usable_webhook_secret(cls, value: SecretStr | None) -> SecretStr | None:
        # Short values are not redactable and are not credible secrets.
        if value is not None and len(value.get_secret_value()) < 16:
            raise ValueError("github_webhook_secret must be at least 16 characters")
        return value

    # ------------------------------------------------------- cross-field rules ---

    @model_validator(mode="after")
    def _queue_timeout_outlives_the_deadline(self) -> Self:
        """The queue must not kill a job the worker is still legitimately running.

        If the ARQ job timeout fires first, the run is abandoned mid-flight and re-executed
        rather than publishing the honest partial report the deadline exists to produce.
        """
        if self.arq_job_timeout_seconds <= self.job_deadline_seconds:
            raise ValueError(
                "arq_job_timeout_seconds must exceed job_deadline_seconds "
                f"({self.arq_job_timeout_seconds} <= {self.job_deadline_seconds})"
            )
        return self

    @model_validator(mode="after")
    def _deadline_allows_one_test_run(self) -> Self:
        """A job must be able to reach its first test result before the clock runs out.

        The deadline is deliberately shorter than the worst case with three patch attempts,
        but if it cannot cover checkout, dependency materialization and one pytest run then
        every job would expire having produced nothing.
        """
        minimum = (
            self.checkout_timeout_seconds
            + self.wheel_download_timeout_seconds
            + self.deps_install_timeout_seconds
            + self.pytest_timeout_seconds
        )
        if self.job_deadline_seconds < minimum:
            raise ValueError(
                "job_deadline_seconds is too short for one test run: needs at least "
                f"{minimum} for checkout, dependencies and pytest"
            )
        return self

    @model_validator(mode="after")
    def _exactly_one_github_auth_mode(self) -> Self:
        """App credentials or a token, never both and never neither.

        A personal access token is a development convenience: it is long-lived and broadly
        scoped, so outside local it is refused in favour of short-lived installation tokens.
        """
        app_fields = (
            self.github_app_id,
            self.github_app_private_key_path,
            self.github_installation_id,
        )
        app_mode = all(field is not None for field in app_fields)
        partial_app = any(field is not None for field in app_fields) and not app_mode
        token_mode = self.github_token is not None

        if partial_app:
            raise ValueError(
                "github app auth needs all of app_id, app_private_key_path, installation_id"
            )
        if app_mode and token_mode:
            raise ValueError("configure either github app credentials or a token, not both")
        if self.env.is_local:
            return self
        if token_mode and not app_mode:
            raise ValueError(f"github_token is not permitted in {self.env}; use app credentials")
        if not app_mode:
            raise ValueError("github app credentials are required outside local")
        return self

    @model_validator(mode="after")
    def _a_custom_endpoint_names_its_own_model(self) -> Self:
        """Point somewhere else and you must say what to ask for.

        The built-in default is an Anthropic model id. Gateways publish their own
        namespaced ids -- `anthropic/claude-haiku-4.5` and the like -- so carrying
        the default over to a custom endpoint produces a 404 from the provider,
        which this system reports as a configuration error with no clue in it.
        """
        if self.llm_base_url is not None and self.llm_model is None:
            raise ValueError(
                "llm_model must be set when llm_base_url is: the default id is Anthropic's"
            )
        return self

    @model_validator(mode="after")
    def _production_requires_hardening(self) -> Self:
        """Outside local, the settings that make the system safe are not optional."""
        if self.env.is_local:
            return self

        missing = [
            name
            for name, value in (
                ("github_webhook_secret", self.github_webhook_secret),
                ("llm_api_key", self.llm_api_key),
                ("llm_model", self.llm_model),
                ("sandbox_image", self.sandbox_image),
            )
            if value is None
        ]
        if missing:
            raise ValueError(f"required outside local: {', '.join(missing)}")

        # A tag can be repointed after review; the sandbox is the one image where the
        # exact bytes that run untrusted code must be the bytes CI built.
        if self.sandbox_image is not None and not _IMAGE_DIGEST.search(self.sandbox_image):
            raise ValueError("sandbox_image must be pinned by @sha256: digest outside local")
        return self

    # ------------------------------------------------------------------ helpers ---

    def secret_values(self) -> tuple[str, ...]:
        """Every configured credential, for registration with the log redactor."""
        secrets = (self.github_webhook_secret, self.github_token, self.llm_api_key)
        return tuple(s.get_secret_value() for s in secrets if s is not None)


def unknown_prguard_variables(env_file: str | None = ENV_FILE) -> list[str]:
    """`PRGUARD_` variables that match no field.

    Almost always a typo in a limit name, which would otherwise leave the documented
    default quietly in force. Both the process environment and the dotenv file are
    inspected, because in local development the value usually comes from the file.
    """
    known = {f"PRGUARD_{name.upper()}" for name in Settings.model_fields}
    seen = {name.upper() for name in os.environ if name.upper().startswith("PRGUARD_")}

    if env_file is not None:
        path = pathlib.Path(env_file)
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped.startswith("PRGUARD_") and "=" in stripped:
                    seen.add(stripped.split("=", 1)[0].strip().upper())

    return sorted(seen - known)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """The process-wide settings, built on first use.

    Construction failures are raised as `ConfigurationError` so a startup path can treat
    them as what they are: fatal, not retryable. Tests that change the environment should
    call `get_settings.cache_clear()`.
    """
    unknown = unknown_prguard_variables()
    if unknown:
        raise ConfigurationError(
            "unknown PRGUARD_ variables; check for a typo",
            context={"variables": unknown},
        )

    try:
        return Settings()
    except ValidationError as exc:
        raise ConfigurationError(
            "invalid configuration",
            context={
                "errors": [
                    {"field": ".".join(str(p) for p in error["loc"]), "problem": error["msg"]}
                    for error in exc.errors()
                ]
            },
        ) from exc
