"""Authenticated access to the GitHub REST API.

Boundary: every outbound call to GitHub, and the only place an installation token exists.
Holds the token in memory, refreshes it before it expires, retries what is worth retrying,
and translates HTTP into the failure taxonomy so callers never read a status code.

The token reaches GitHub in a header and goes nowhere else. It is never put in a URL, an
argument list, an environment variable that a child process inherits, or a log line -- a URL
ends up in proxy logs and `.git/config`, and argv is readable by any process on the host.
"""

import asyncio
import dataclasses
import logging
import pathlib
import random
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Self

import httpx
import jwt

from app.core.config import Settings
from app.core.exceptions import (
    AuthenticationError,
    ConfigurationError,
    GitHubRateLimitedError,
    GitHubUnavailableError,
)

logger = logging.getLogger(__name__)

API_ROOT: Final = "https://api.github.com"
API_VERSION: Final = "2022-11-28"
USER_AGENT: Final = "prguard"
"""A generic client name. The user's identity is not GitHub's business on these calls."""

JWT_LIFETIME_SECONDS: Final = 540
"""Nine minutes. GitHub refuses an app JWT claiming more than ten, and the margin absorbs the
clock skew between this host and theirs."""

JWT_BACKDATE_SECONDS: Final = 60
"""`iat` is set a minute in the past, as GitHub's own documentation advises: a host clock
running slightly fast otherwise issues a token that is not yet valid."""

TOKEN_REFRESH_MARGIN_SECONDS: Final = 300
"""How long before expiry a cached installation token is replaced.

Five minutes, because the token is checked when a request begins and the request may still be
in flight when it would otherwise lapse. Refreshing early costs one extra call an hour;
refreshing late fails a request that was valid when it started."""

MAX_ATTEMPTS: Final = 4
RETRY_BASE_SECONDS: Final = 0.5
RETRY_CAP_SECONDS: Final = 30.0
RETRY_JITTER: Final = 0.25
"""Retry policy for calls worth repeating.

Jitter here, unlike the outbox's deterministic backoff. One dispatcher draining one table is
better off predictable, but GitHub's secondary limits penalise bursts from a single caller
and every retry of ours lands in the same rate-limit window: repeating at exactly the same
offset turns one unlucky moment into a pattern."""

RETRYABLE_STATUSES: Final = frozenset({500, 502, 503, 504})


@dataclasses.dataclass(frozen=True, slots=True)
class InstallationToken:
    """A short-lived credential for one installation."""

    value: str
    expires_at: datetime

    def needs_replacing(self, *, now: datetime) -> bool:
        return now >= self.expires_at - timedelta(seconds=TOKEN_REFRESH_MARGIN_SECONDS)


def _retry_delay(attempt: int) -> float:
    """Exponential backoff with jitter, bounded."""
    base = min(RETRY_BASE_SECONDS * (2**attempt), RETRY_CAP_SECONDS)
    return base * (1 + random.uniform(-RETRY_JITTER, RETRY_JITTER))  # noqa: S311


def _rate_limit_hint(response: httpx.Response) -> float | None:
    """How long GitHub says to wait, if it says anything.

    `Retry-After` first because it is an instruction; the reset timestamp is a deduction from
    a clock that is not ours. Guessing is worse than either -- a client that invents its own
    delay is how a rate limit becomes a ban.
    """
    retry_after = response.headers.get("retry-after")
    if retry_after and retry_after.isdigit():
        return float(retry_after)

    reset = response.headers.get("x-ratelimit-reset")
    if reset and reset.isdigit():
        return max(0.0, float(reset) - time.time())
    return None


def _is_rate_limited(response: httpx.Response) -> bool:
    """Whether a refusal is a limit rather than a permission problem.

    GitHub answers both with 403, and the two could not need more different handling: one is
    an infrastructure delay to wait out, the other is a fatal misconfiguration worth an alert.
    The remaining-requests header, or the explicit instruction to wait, is what separates them.
    """
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    if response.headers.get("retry-after"):
        return True
    return bool(response.headers.get("x-ratelimit-remaining") == "0")


class GitHubClient:
    """One HTTP client, one token, for the lifetime of a worker process.

    Built with the settings rather than reading them, and closed by whoever built it. The
    private key is read on first use, not at construction: a worker that never needs GitHub
    should not fail to start because a key file is missing.
    """

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None):
        self._settings = settings
        self._token: InstallationToken | None = None
        self._private_key: str | None = None
        # One lock, so a burst of concurrent calls mints one token rather than one each.
        self._token_lock = asyncio.Lock()
        self._http = httpx.AsyncClient(
            base_url=API_ROOT,
            timeout=settings.github_api_timeout_seconds,
            transport=transport,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": USER_AGENT,
            },
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---------------------------------------------------------------- authentication ---

    def _app_credentials(self) -> tuple[int, str, int]:
        """The three App settings, or a clear refusal.

        Checked together because they are only meaningful together, and the configuration
        layer already refuses a partial set.
        """
        settings = self._settings
        if (
            settings.github_app_id is None
            or settings.github_app_private_key_path is None
            or settings.github_installation_id is None
        ):
            raise ConfigurationError("no GitHub App credentials are configured")
        return (
            settings.github_app_id,
            settings.github_app_private_key_path,
            settings.github_installation_id,
        )

    def _read_private_key(self, path: str) -> str:
        if self._private_key is None:
            key_file = pathlib.Path(path)
            try:
                self._private_key = key_file.read_text(encoding="utf-8")
            except OSError as error:
                # The path, not the contents, and not the underlying message either.
                raise ConfigurationError(
                    "the GitHub App private key could not be read", context={"path": path}
                ) from error
        return self._private_key

    def _app_jwt(self) -> str:
        """A signed assertion that we are this App.

        Short-lived by design: it is only ever exchanged for an installation token, and that
        exchange is the one call it can make.
        """
        app_id, key_path, _installation = self._app_credentials()
        issued_at = int(time.time()) - JWT_BACKDATE_SECONDS
        try:
            return jwt.encode(
                {
                    "iat": issued_at,
                    "exp": issued_at + JWT_LIFETIME_SECONDS,
                    "iss": str(app_id),
                },
                self._read_private_key(key_path),
                algorithm="RS256",
            )
        except (ValueError, TypeError, jwt.PyJWTError) as error:
            # A file that is not an RSA key, or is one PyJWT cannot use. Fatal either way:
            # nothing about a signing key improves on a retry. The underlying message is not
            # carried through -- it can quote the file.
            raise ConfigurationError(
                "the GitHub App private key is not a usable RSA key"
            ) from error

    async def _mint_installation_token(self) -> InstallationToken:
        _app_id, _key_path, installation_id = self._app_credentials()
        response = await self._http.post(
            f"/app/installations/{installation_id}/access_tokens",
            headers={"Authorization": f"Bearer {self._app_jwt()}"},
        )
        if response.status_code == 401:
            raise AuthenticationError("GitHub rejected the App credentials")
        if response.status_code == 404:
            raise AuthenticationError(
                "the App is not installed on that installation",
                context={"installation_id": installation_id},
            )
        if response.status_code >= 500:
            raise GitHubUnavailableError(
                "GitHub could not issue an installation token",
                context={"status": response.status_code},
            )
        if response.status_code != 201:
            raise AuthenticationError(
                "GitHub refused to issue an installation token",
                context={"status": response.status_code},
            )

        body = response.json()
        expires_at = datetime.fromisoformat(str(body["expires_at"]).replace("Z", "+00:00"))
        logger.info("installation token issued", extra={"expires_at": expires_at.isoformat()})
        return InstallationToken(value=str(body["token"]), expires_at=expires_at)

    async def authorization(self) -> str:
        """The `Authorization` header value for a call, minting or refreshing as needed.

        A configured personal token is used as-is. It is the simpler path and the worse one:
        it belongs to a person, carries their whole access, and expires when someone
        remembers. The App path is what production uses, and the configuration layer refuses
        a token outside local.
        """
        token = self._settings.github_token
        if token is not None:
            return f"Bearer {token.get_secret_value()}"

        async with self._token_lock:
            now = datetime.now(UTC)
            if self._token is None or self._token.needs_replacing(now=now):
                self._token = await self._mint_installation_token()
            return f"Bearer {self._token.value}"

    # ------------------------------------------------------------------------ requests ---

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """One API call, retried while retrying could help.

        Returns the response rather than its body: the callers in the next step need headers
        for pagination, and a wrapper that hid them would have to grow a way to expose them
        again.

        A 4xx that is not a rate limit is returned, not raised. Whether a 404 means "no such
        pull request" or "the App lost access" is the caller's question, and a client that
        decided it here would be guessing.
        """
        last_error: Exception | None = None

        for attempt in range(MAX_ATTEMPTS):
            headers = {**kwargs.pop("headers", {}), "Authorization": await self.authorization()}
            try:
                response = await self._http.request(method, path, headers=headers, **kwargs)
            except httpx.HTTPError as error:
                # A timeout or a connection failure. Retrying is the whole point of the
                # taxonomy's infrastructure class.
                last_error = error
                if attempt == MAX_ATTEMPTS - 1:
                    break
                await asyncio.sleep(_retry_delay(attempt))
                continue

            if _is_rate_limited(response):
                hint = _rate_limit_hint(response)
                raise GitHubRateLimitedError(
                    "GitHub rate-limited the request",
                    retry_after_seconds=hint,
                    context={"status": response.status_code, "path": path},
                )

            if response.status_code in RETRYABLE_STATUSES and attempt < MAX_ATTEMPTS - 1:
                logger.warning(
                    "retrying a GitHub server error",
                    extra={"status": response.status_code, "attempt": attempt + 1, "path": path},
                )
                await asyncio.sleep(_retry_delay(attempt))
                continue

            if response.status_code in RETRYABLE_STATUSES:
                raise GitHubUnavailableError(
                    "GitHub kept returning a server error",
                    context={"status": response.status_code, "attempts": MAX_ATTEMPTS},
                )

            return response

        raise GitHubUnavailableError(
            "GitHub could not be reached",
            context={"attempts": MAX_ATTEMPTS, "error": type(last_error).__name__},
        )
