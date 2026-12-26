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
    PullRequestTooLargeError,
)
from app.core.ports import ChangedFile, PullRequestDetails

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

PER_PAGE: Final = 100
PR_BODY_MAX_CHARS: Final = 8_000

MAX_COMMENTS_SCANNED: Final = 300
"""How far back to look for our own comment.

Bounded because the search runs on every publication, and a thread with two thousand comments
would cost twenty round trips before anything is written. Our comment is edited in place every
run, so on a pull request this agent has reviewed it is recent by definition.
"""
"""GitHub's maximum. Fewer would mean more round trips for the same answer."""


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

    # ----------------------------------------------------------------- pull requests ---

    async def _paginate(
        self, path: str, *, params: dict[str, Any], stop_after: int
    ) -> list[dict[str, Any]]:
        """Follow `Link: rel="next"` until the pages run out or enough has been collected.

        `stop_after` is a hard stop rather than a slice of a full read: a pull request with
        four hundred files would otherwise cost four round trips to learn something the first
        page already proved.
        """
        collected: list[dict[str, Any]] = []
        next_path: str | None = path
        query: dict[str, Any] | None = {**params, "per_page": PER_PAGE}

        while next_path is not None and len(collected) <= stop_after:
            response = await self.request("GET", next_path, params=query)
            if response.status_code == 404:
                raise AuthenticationError(
                    "GitHub says that resource does not exist, which it also says when the "
                    "App may not see it",
                    context={"path": path},
                )
            response.raise_for_status()
            page = response.json()
            if not isinstance(page, list):
                raise GitHubUnavailableError(
                    "GitHub returned something other than a list", context={"path": path}
                )
            collected.extend(page)
            link = response.links.get("next", {}).get("url")
            # The next URL is absolute and already carries the query, so the parameters must
            # not be sent again -- httpx would merge them and GitHub would see a cursor twice.
            next_path, query = (str(link), None) if link else (None, None)

        return collected

    async def get_pull_request(self, repository: str, number: int) -> PullRequestDetails:
        """What GitHub says about this pull request, refused if it is too big to review.

        The size check happens here because this is the cheapest moment to find out. One call
        answers it, before a checkout is fetched, before a container starts and before a token
        is spent on a model.
        """
        response = await self.request("GET", f"/repos/{repository}/pulls/{number}")
        if response.status_code == 404:
            # GitHub answers 404 rather than 403 for a resource the caller may not see, by
            # design: a 403 would confirm it exists. So this is the permission signal, and
            # for a pull request we were told about it means access was lost.
            raise AuthenticationError(
                "the pull request is not visible to this App",
                context={"repository": repository, "pr_number": number},
            )
        response.raise_for_status()
        body = response.json()

        details = PullRequestDetails(
            number=int(body["number"]),
            title=str(body.get("title") or ""),
            # Truncated here rather than in the prompt: this is the read that crosses the
            # network, and a description can be any length a person cares to type.
            body=str(body.get("body") or "")[:PR_BODY_MAX_CHARS],
            state=str(body.get("state") or ""),
            draft=bool(body.get("draft", False)),
            head_sha=str(body["head"]["sha"]),
            base_sha=str(body["base"]["sha"]),
            changed_files=int(body.get("changed_files") or 0),
            additions=int(body.get("additions") or 0),
            deletions=int(body.get("deletions") or 0),
        )

        limit = self._settings.diff_max_files
        if details.changed_files > limit:
            raise PullRequestTooLargeError(
                "the pull request changes more files than the review cap allows",
                context={
                    "repository": repository,
                    "pr_number": number,
                    "changed_files": details.changed_files,
                    "limit": limit,
                },
            )
        return details

    async def list_changed_files(self, repository: str, number: int) -> tuple[ChangedFile, ...]:
        """Every changed file, or a refusal once there are more than the cap allows."""
        limit = self._settings.diff_max_files
        entries = await self._paginate(
            f"/repos/{repository}/pulls/{number}/files", params={}, stop_after=limit
        )
        if len(entries) > limit:
            raise PullRequestTooLargeError(
                "the pull request changes more files than the review cap allows",
                context={"repository": repository, "pr_number": number, "limit": limit},
            )
        return tuple(
            ChangedFile(
                path=str(entry["filename"]),
                status=str(entry.get("status") or ""),
                additions=int(entry.get("additions") or 0),
                deletions=int(entry.get("deletions") or 0),
                previous_path=(
                    str(entry["previous_filename"]) if entry.get("previous_filename") else None
                ),
            )
            for entry in entries
        )

    async def get_diff(self, repository: str, number: int) -> str:
        """The unified diff, read with the cap applied as it arrives.

        Streamed rather than fetched and then measured. Buffering first would mean a
        forty-megabyte diff is already in memory by the time the cap is consulted, which is
        the shape of the bug the webhook's body reader exists to avoid.
        """
        limit = self._settings.diff_max_bytes
        path = f"/repos/{repository}/pulls/{number}"
        headers = {"Accept": "application/vnd.github.diff"}
        last_error: Exception | None = None

        for attempt in range(MAX_ATTEMPTS):
            request_headers = {**headers, "Authorization": await self.authorization()}
            try:
                async with self._http.stream("GET", path, headers=request_headers) as response:
                    if _is_rate_limited(response):
                        await response.aread()
                        raise GitHubRateLimitedError(
                            "GitHub rate-limited the diff request",
                            retry_after_seconds=_rate_limit_hint(response),
                            context={"repository": repository, "pr_number": number},
                        )
                    if response.status_code in RETRYABLE_STATUSES:
                        await response.aread()
                        if attempt < MAX_ATTEMPTS - 1:
                            await asyncio.sleep(_retry_delay(attempt))
                            continue
                        raise GitHubUnavailableError(
                            "GitHub kept failing to return the diff",
                            context={"status": response.status_code},
                        )
                    if response.status_code == 406:
                        # GitHub's own ceiling: it refuses to render a diff past roughly
                        # twenty thousand lines. Its refusal and ours mean the same thing.
                        raise PullRequestTooLargeError(
                            "GitHub refused to render a diff this large",
                            context={"repository": repository, "pr_number": number},
                        )
                    if response.status_code == 404:
                        raise AuthenticationError(
                            "the pull request is not visible to this App",
                            context={"repository": repository, "pr_number": number},
                        )

                    declared = response.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > limit:
                        # Refused before a single byte is read, when GitHub says how big it is.
                        raise PullRequestTooLargeError(
                            "the diff is larger than the review cap allows",
                            context={"bytes": int(declared), "limit": limit},
                        )

                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > limit:
                            # Abandoned mid-stream. A truncated diff is worse than none: a
                            # model shown half a change reports confidently on the half.
                            raise PullRequestTooLargeError(
                                "the diff is larger than the review cap allows",
                                context={"bytes_read": total, "limit": limit},
                            )
                        chunks.append(chunk)
                    return b"".join(chunks).decode("utf-8", errors="replace")
            except httpx.HTTPError as error:
                last_error = error
                if attempt == MAX_ATTEMPTS - 1:
                    break
                await asyncio.sleep(_retry_delay(attempt))

        raise GitHubUnavailableError(
            "the diff could not be fetched",
            context={"attempts": MAX_ATTEMPTS, "error": type(last_error).__name__},
        )

    async def list_issue_comments(self, repository: str, number: int) -> tuple[dict[str, Any], ...]:
        """Every comment on the pull request's conversation, up to a bound.

        Pull-request review comments live at a different endpoint and are not these: the
        report is one comment on the conversation, not a note attached to a line.
        """
        pages = await self._paginate(
            f"/repos/{repository}/issues/{number}/comments",
            params={},
            stop_after=MAX_COMMENTS_SCANNED,
        )
        return tuple(page for page in pages if isinstance(page, dict))

    async def create_issue_comment(self, repository: str, number: int, body: str) -> int:
        """Post the report. The one write this App is permitted to make."""
        response = await self.request(
            "POST", f"/repos/{repository}/issues/{number}/comments", json={"body": body}
        )
        return self._comment_id(response, f"/repos/{repository}/issues/{number}/comments")

    async def update_issue_comment(self, repository: str, comment_id: int, body: str) -> int:
        """Edit the report in place.

        A 404 is raised as `LookupError` rather than as an outage: somebody deleting the
        comment is an ordinary thing for them to do, and the caller's answer to it is to look
        for another one rather than to retry.
        """
        path = f"/repos/{repository}/issues/comments/{comment_id}"
        response = await self.request("PATCH", path, json={"body": body})
        if response.status_code == 404:
            raise LookupError(f"comment {comment_id} is gone")
        return self._comment_id(response, path)

    @staticmethod
    def _comment_id(response: httpx.Response, path: str) -> int:
        if response.status_code >= 400:
            raise GitHubUnavailableError(
                "GitHub refused the comment",
                context={"path": path, "status": response.status_code},
            )
        payload = response.json()
        identifier = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(identifier, int):
            raise GitHubUnavailableError(
                "GitHub accepted the comment but returned no id", context={"path": path}
            )
        return identifier
