"""Authentication and request handling against GitHub.

Two things carry real weight. That a 403 meaning "slow down" is told apart from a 403 meaning
"you may not" -- GitHub answers both the same way, and one is a delay to wait out while the
other is a fatal misconfiguration. And that the installation token appears in a header and
absolutely nowhere else.
"""

import asyncio
import json
import time
from typing import Any, cast

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import app.services.github_client as client_module
from app.core.config import Settings
from app.core.exceptions import (
    AuthenticationError,
    ConfigurationError,
    FailureClass,
    GitHubRateLimitedError,
    GitHubUnavailableError,
    PullRequestTooLargeError,
)
from app.core.ports import GitHubGateway, PullRequestDetails
from app.services.github_client import (
    MAX_ATTEMPTS,
    TOKEN_REFRESH_MARGIN_SECONDS,
    GitHubClient,
    InstallationToken,
)

pytestmark = pytest.mark.unit

MINTED = "ghs_an_installation_token"

#: Captured before the fixture below replaces it, so the two tests about the policy itself
#: measure the real thing rather than their own stub.
real_retry_delay = client_module._retry_delay


@pytest.fixture(scope="module")
def private_key_path(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A real RSA key, because RS256 is what GitHub requires and a fake one proves nothing."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path = tmp_path_factory.mktemp("keys") / "app.pem"
    path.write_bytes(pem)
    return str(path)


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the retry policy's shape and drop its duration."""
    monkeypatch.setattr(client_module, "_retry_delay", lambda _attempt: 0.0)


def app_settings(private_key_path: str, **overrides: Any) -> Settings:
    return Settings(
        _env_file=None,
        github_app_id=12345,
        github_app_private_key_path=private_key_path,
        github_installation_id=99,
        **overrides,
    )


def token_response(*, expires_in_seconds: int = 3600) -> httpx.Response:
    expires = time.gmtime(time.time() + expires_in_seconds)
    return httpx.Response(
        201,
        json={
            "token": MINTED,
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", expires),
        },
    )


class Recorder:
    """A transport that answers from a script and keeps every request it was given."""

    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self._responses = list(responses)
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        async def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            answer = self._responses[min(len(self.requests) - 1, len(self._responses) - 1)]
            if isinstance(answer, Exception):
                raise answer
            return answer

        return httpx.MockTransport(handle)

    @property
    def mints(self) -> list[httpx.Request]:
        return [r for r in self.requests if "access_tokens" in r.url.path]

    @property
    def calls(self) -> list[httpx.Request]:
        return [r for r in self.requests if "access_tokens" not in r.url.path]


class TestAPersonalToken:
    async def test_it_is_sent_as_given(self) -> None:
        recorder = Recorder(httpx.Response(200, json={"ok": True}))
        settings = Settings(_env_file=None, github_token="ghp_a_personal_token")

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            await client.request("GET", "/repos/acme/widgets")

        assert recorder.requests[0].headers["authorization"] == "Bearer ghp_a_personal_token"

    async def test_no_installation_token_is_minted(self) -> None:
        # The two paths are exclusive; minting as well would be a second credential nobody
        # asked for.
        recorder = Recorder(httpx.Response(200, json={}))
        settings = Settings(_env_file=None, github_token="ghp_a_personal_token")

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            await client.request("GET", "/rate_limit")

        assert recorder.mints == []


class TestTheInstallationToken:
    async def test_it_is_minted_and_used(self, private_key_path: str) -> None:
        recorder = Recorder(token_response(), httpx.Response(200, json={}))

        async with GitHubClient(
            app_settings(private_key_path), transport=recorder.transport()
        ) as client:
            await client.request("GET", "/repos/acme/widgets")

        assert len(recorder.mints) == 1
        assert recorder.calls[0].headers["authorization"] == f"Bearer {MINTED}"

    async def test_it_is_reused_until_it_nears_expiry(self, private_key_path: str) -> None:
        recorder = Recorder(token_response(), httpx.Response(200, json={}))

        async with GitHubClient(
            app_settings(private_key_path), transport=recorder.transport()
        ) as client:
            await client.request("GET", "/one")
            await client.request("GET", "/two")

        assert len(recorder.mints) == 1

    async def test_a_token_close_to_expiry_is_replaced(self, private_key_path: str) -> None:
        # Checked when a request begins, so a token with less than the margin left would
        # otherwise lapse while the request was still in flight.
        recorder = Recorder(
            token_response(expires_in_seconds=TOKEN_REFRESH_MARGIN_SECONDS - 10),
            httpx.Response(200, json={}),
            token_response(),
            httpx.Response(200, json={}),
        )

        async with GitHubClient(
            app_settings(private_key_path), transport=recorder.transport()
        ) as client:
            await client.request("GET", "/one")
            await client.request("GET", "/two")

        assert len(recorder.mints) == 2

    async def test_a_burst_of_calls_mints_one_token(self, private_key_path: str) -> None:
        # Without the lock each concurrent call would mint its own, spending the App's
        # token-creation budget on itself.
        recorder = Recorder(token_response(), httpx.Response(200, json={}))

        async with GitHubClient(
            app_settings(private_key_path), transport=recorder.transport()
        ) as client:
            await asyncio.gather(*(client.request("GET", f"/{n}") for n in range(8)))

        assert len(recorder.mints) == 1

    def test_expiry_is_judged_against_the_margin(self) -> None:
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        fresh = InstallationToken(value="t", expires_at=now + timedelta(hours=1))
        stale = InstallationToken(
            value="t", expires_at=now + timedelta(seconds=TOKEN_REFRESH_MARGIN_SECONDS - 1)
        )

        assert fresh.needs_replacing(now=now) is False
        assert stale.needs_replacing(now=now) is True


class TestAuthenticationFailures:
    @pytest.mark.parametrize("status", [401, 404, 422])
    async def test_a_refused_mint_is_fatal(self, private_key_path: str, status: int) -> None:
        # Not retryable: no number of attempts fixes a key the App does not own or an
        # installation it was removed from.
        recorder = Recorder(httpx.Response(status, json={"message": "no"}))

        async with GitHubClient(
            app_settings(private_key_path), transport=recorder.transport()
        ) as client:
            with pytest.raises(AuthenticationError):
                await client.request("GET", "/repos/acme/widgets")

    async def test_a_server_error_while_minting_is_retryable(self, private_key_path: str) -> None:
        recorder = Recorder(httpx.Response(503, text="unavailable"))

        async with GitHubClient(
            app_settings(private_key_path), transport=recorder.transport()
        ) as client:
            with pytest.raises(GitHubUnavailableError) as caught:
                await client.request("GET", "/repos/acme/widgets")

        assert caught.value.retryable is True

    async def test_missing_app_credentials_are_reported_as_configuration(self) -> None:
        recorder = Recorder(httpx.Response(200, json={}))
        settings = Settings(_env_file=None)

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            with pytest.raises(ConfigurationError):
                await client.request("GET", "/repos/acme/widgets")

    async def test_an_unreadable_key_names_the_path_and_nothing_else(self, tmp_path: Any) -> None:
        missing = tmp_path / "absent.pem"
        settings = Settings(
            _env_file=None,
            github_app_id=1,
            github_app_private_key_path=str(missing),
            github_installation_id=2,
        )
        recorder = Recorder(httpx.Response(200, json={}))

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            with pytest.raises(ConfigurationError) as caught:
                await client.request("GET", "/x")

        assert "could not be read" in str(caught.value)

    async def test_a_key_that_is_not_a_key_is_configuration_not_a_crash(
        self, tmp_path: Any
    ) -> None:
        bogus = tmp_path / "bogus.pem"
        bogus.write_text("this is not a private key")
        settings = Settings(
            _env_file=None,
            github_app_id=1,
            github_app_private_key_path=str(bogus),
            github_installation_id=2,
        )
        recorder = Recorder(httpx.Response(200, json={}))

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            with pytest.raises(ConfigurationError):
                await client.request("GET", "/x")


class TestRateLimiting:
    """GitHub answers "slow down" and "you may not" with the same status."""

    async def test_a_403_with_no_remaining_requests_is_a_limit(self) -> None:
        recorder = Recorder(
            httpx.Response(
                403,
                headers={
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": str(int(time.time()) + 42),
                },
                json={"message": "API rate limit exceeded"},
            )
        )
        settings = Settings(_env_file=None, github_token="ghp_t")

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            with pytest.raises(GitHubRateLimitedError) as caught:
                await client.request("GET", "/repos/acme/widgets")

        assert caught.value.retryable is True
        assert caught.value.retry_after_seconds is not None

    async def test_retry_after_is_preferred_over_the_reset_clock(self) -> None:
        # An instruction beats a deduction from a clock that is not ours.
        recorder = Recorder(
            httpx.Response(
                403,
                headers={"retry-after": "17", "x-ratelimit-reset": str(int(time.time()) + 999)},
                json={"message": "secondary rate limit"},
            )
        )
        settings = Settings(_env_file=None, github_token="ghp_t")

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            with pytest.raises(GitHubRateLimitedError) as caught:
                await client.request("GET", "/x")

        assert caught.value.retry_after_seconds == 17.0

    async def test_a_429_is_a_limit(self) -> None:
        recorder = Recorder(httpx.Response(429, json={}))
        settings = Settings(_env_file=None, github_token="ghp_t")

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            with pytest.raises(GitHubRateLimitedError):
                await client.request("GET", "/x")

    async def test_a_plain_403_is_handed_back_not_raised(self) -> None:
        # A permission problem is the caller's question: whether it means "no such repository"
        # or "the App lost access" is not something this layer can tell.
        recorder = Recorder(httpx.Response(403, json={"message": "Resource not accessible"}))
        settings = Settings(_env_file=None, github_token="ghp_t")

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            response = await client.request("GET", "/x")

        assert response.status_code == 403


class TestRetries:
    async def test_a_server_error_is_retried_and_can_succeed(self) -> None:
        recorder = Recorder(
            httpx.Response(502, text="bad gateway"), httpx.Response(200, json={"ok": 1})
        )
        settings = Settings(_env_file=None, github_token="ghp_t")

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            response = await client.request("GET", "/x")

        assert response.status_code == 200
        assert len(recorder.requests) == 2

    async def test_a_persistent_server_error_becomes_an_infrastructure_failure(self) -> None:
        recorder = Recorder(httpx.Response(500, text="boom"))
        settings = Settings(_env_file=None, github_token="ghp_t")

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            with pytest.raises(GitHubUnavailableError) as caught:
                await client.request("GET", "/x")

        assert len(recorder.requests) == MAX_ATTEMPTS
        assert caught.value.retryable is True

    async def test_a_connection_failure_is_retried(self) -> None:
        recorder = Recorder(httpx.ConnectError("no route"), httpx.Response(200, json={}))
        settings = Settings(_env_file=None, github_token="ghp_t")

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            response = await client.request("GET", "/x")

        assert response.status_code == 200

    async def test_a_timeout_that_never_clears_is_an_infrastructure_failure(self) -> None:
        recorder = Recorder(httpx.ReadTimeout("took too long"))
        settings = Settings(_env_file=None, github_token="ghp_t")

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            with pytest.raises(GitHubUnavailableError):
                await client.request("GET", "/x")

        assert len(recorder.requests) == MAX_ATTEMPTS

    async def test_a_404_is_not_retried(self) -> None:
        # Nothing about a missing resource improves on the second attempt.
        recorder = Recorder(httpx.Response(404, json={}))
        settings = Settings(_env_file=None, github_token="ghp_t")

        async with GitHubClient(settings, transport=recorder.transport()) as client:
            response = await client.request("GET", "/x")

        assert response.status_code == 404
        assert len(recorder.requests) == 1

    def test_the_delay_grows_and_stays_bounded(self) -> None:
        delays = [real_retry_delay(attempt) for attempt in range(10)]

        assert delays[0] < delays[3]
        assert max(delays) <= client_module.RETRY_CAP_SECONDS * (1 + client_module.RETRY_JITTER)

    def test_the_delay_is_not_identical_each_time(self) -> None:
        # Repeating at exactly the same offset turns one unlucky moment into a pattern, and
        # GitHub's secondary limits penalise exactly that.
        samples = {real_retry_delay(3) for _ in range(20)}

        assert len(samples) > 1


class TestTheTokenStaysInTheHeader:
    async def test_it_appears_in_no_url_and_no_other_header(self, private_key_path: str) -> None:
        """A token in a URL reaches proxy logs and `.git/config`; in argv, every process.

        Asserted over the whole request, not just the parts that were meant to be safe.
        """
        recorder = Recorder(token_response(), httpx.Response(200, json={}))

        async with GitHubClient(
            app_settings(private_key_path), transport=recorder.transport()
        ) as client:
            await client.request("GET", "/repos/acme/widgets", params={"per_page": 100})

        call = recorder.calls[0]
        assert MINTED not in str(call.url)
        leaked = [
            name
            for name, value in call.headers.items()
            if name.lower() != "authorization" and MINTED in value
        ]
        assert leaked == []

    async def test_it_is_not_in_the_request_body_either(self, private_key_path: str) -> None:
        recorder = Recorder(token_response(), httpx.Response(200, json={}))

        async with GitHubClient(
            app_settings(private_key_path), transport=recorder.transport()
        ) as client:
            await client.request(
                "POST", "/repos/acme/widgets/issues/1/comments", json={"body": "hi"}
            )

        body = recorder.calls[0].content.decode()
        assert MINTED not in body
        assert json.loads(body) == {"body": "hi"}


def pull_request_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "number": 7,
        "title": "Tidy the parser",
        "state": "open",
        "draft": False,
        "head": {"sha": "a" * 40},
        "base": {"sha": "b" * 40},
        "changed_files": 3,
        "additions": 40,
        "deletions": 12,
    }
    body.update(overrides)
    return body


def file_entry(path: str, **overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "filename": path,
        "status": "modified",
        "additions": 5,
        "deletions": 2,
    }
    entry.update(overrides)
    return entry


def token_client(recorder: Recorder, **overrides: Any) -> GitHubClient:
    settings = Settings(_env_file=None, github_token="ghp_t", **overrides)
    return GitHubClient(settings, transport=recorder.transport())


class TestThePortIsSatisfied:
    def test_the_client_is_a_github_gateway(self) -> None:
        # Checked by the type checker on this assignment: a method renamed or a signature
        # drifted from the protocol fails here rather than at the first call in production.
        client: GitHubGateway = GitHubClient(Settings(_env_file=None, github_token="ghp_t"))

        assert client is not None


class TestPullRequestMetadata:
    async def test_it_is_read_from_the_body(self) -> None:
        recorder = Recorder(httpx.Response(200, json=pull_request_body()))

        async with token_client(recorder) as client:
            details = await client.get_pull_request("acme/widgets", 7)

        assert details == PullRequestDetails(
            number=7,
            title="Tidy the parser",
            body="",
            state="open",
            draft=False,
            head_sha="a" * 40,
            base_sha="b" * 40,
            changed_files=3,
            additions=40,
            deletions=12,
        )

    async def test_a_pull_request_over_the_file_cap_is_refused(self) -> None:
        """Refused at the cheapest possible moment.

        One call answers it, before a checkout is fetched, a container starts or a token is
        spent on a model.
        """
        recorder = Recorder(httpx.Response(200, json=pull_request_body(changed_files=21)))

        async with token_client(recorder, diff_max_files=20) as client:
            with pytest.raises(PullRequestTooLargeError) as caught:
                await client.get_pull_request("acme/widgets", 7)

        assert caught.value.failure_class is FailureClass.POLICY_REJECTION
        assert caught.value.retryable is False

    async def test_a_pull_request_at_the_cap_is_allowed(self) -> None:
        # The cap is a maximum, not a threshold to fall short of.
        recorder = Recorder(httpx.Response(200, json=pull_request_body(changed_files=20)))

        async with token_client(recorder, diff_max_files=20) as client:
            details = await client.get_pull_request("acme/widgets", 7)

        assert details.changed_files == 20

    async def test_a_head_sha_that_moved_is_reported_not_corrected(self) -> None:
        # The job's SHA and GitHub's can differ, and when they do the revision has been
        # pushed past. Deciding that is the caller's business; this layer reports.
        recorder = Recorder(httpx.Response(200, json=pull_request_body(head={"sha": "c" * 40})))

        async with token_client(recorder) as client:
            details = await client.get_pull_request("acme/widgets", 7)

        assert details.head_sha == "c" * 40

    async def test_a_missing_pull_request_is_treated_as_lost_access(self) -> None:
        # GitHub answers 404 rather than 403 for something the caller may not see, by design:
        # a 403 would confirm it exists.
        recorder = Recorder(httpx.Response(404, json={"message": "Not Found"}))

        async with token_client(recorder) as client:
            with pytest.raises(AuthenticationError):
                await client.get_pull_request("acme/widgets", 7)


class TestChangedFiles:
    async def test_pages_are_followed(self) -> None:
        recorder = Recorder(
            httpx.Response(
                200,
                json=[file_entry("a.py"), file_entry("b.py")],
                headers={
                    "link": "<https://api.github.com/repos/acme/widgets/pulls/7/files"
                    '?page=2&per_page=100>; rel="next"'
                },
            ),
            httpx.Response(200, json=[file_entry("c.py")]),
        )

        async with token_client(recorder) as client:
            files = await client.list_changed_files("acme/widgets", 7)

        assert [f.path for f in files] == ["a.py", "b.py", "c.py"]

    async def test_the_cursor_is_not_sent_twice(self) -> None:
        """The next link already carries the query.

        Passing the original parameters again would have httpx merge them into the absolute
        URL, and GitHub would see two `per_page` values on one request.
        """
        recorder = Recorder(
            httpx.Response(
                200,
                json=[file_entry("a.py")],
                headers={
                    "link": "<https://api.github.com/repos/acme/widgets/pulls/7/files"
                    '?page=2&per_page=100>; rel="next"'
                },
            ),
            httpx.Response(200, json=[]),
        )

        async with token_client(recorder) as client:
            await client.list_changed_files("acme/widgets", 7)

        second = recorder.calls[1]
        assert second.url.params.get_list("per_page") == ["100"]
        assert second.url.params.get_list("page") == ["2"]

    async def test_more_files_than_the_cap_is_refused(self) -> None:
        recorder = Recorder(httpx.Response(200, json=[file_entry(f"f{n}.py") for n in range(25)]))

        async with token_client(recorder, diff_max_files=20) as client:
            with pytest.raises(PullRequestTooLargeError):
                await client.list_changed_files("acme/widgets", 7)

    async def test_paging_stops_once_the_cap_is_passed(self) -> None:
        # A pull request with four hundred files would otherwise cost four round trips to
        # learn what the first page already proved.
        recorder = Recorder(
            httpx.Response(
                200,
                json=[file_entry(f"f{n}.py") for n in range(100)],
                headers={
                    "link": "<https://api.github.com/repos/acme/widgets/pulls/7/files"
                    '?page=2>; rel="next"'
                },
            ),
            httpx.Response(200, json=[file_entry("late.py")]),
        )

        async with token_client(recorder, diff_max_files=20) as client:
            with pytest.raises(PullRequestTooLargeError):
                await client.list_changed_files("acme/widgets", 7)

        assert len(recorder.calls) == 1

    async def test_a_rename_carries_its_old_path(self) -> None:
        # Without it a rename reads as a deletion plus an unrelated addition.
        recorder = Recorder(
            httpx.Response(
                200,
                json=[
                    file_entry("new.py", status="renamed", previous_filename="old.py"),
                    file_entry("kept.py"),
                ],
            )
        )

        async with token_client(recorder) as client:
            files = await client.list_changed_files("acme/widgets", 7)

        assert files[0].previous_path == "old.py"
        assert files[1].previous_path is None


class TestTheDiff:
    async def test_it_is_requested_as_a_diff_and_returned(self) -> None:
        patch = "diff --git a/x.py b/x.py\n+print('hi')\n"
        recorder = Recorder(httpx.Response(200, text=patch))

        async with token_client(recorder) as client:
            diff = await client.get_diff("acme/widgets", 7)

        assert diff == patch
        assert recorder.calls[0].headers["accept"] == "application/vnd.github.diff"

    async def test_a_declared_length_over_the_cap_is_refused_before_reading(self) -> None:
        recorder = Recorder(httpx.Response(200, content=b"x" * 500))

        async with token_client(recorder, diff_max_bytes=100) as client:
            with pytest.raises(PullRequestTooLargeError) as caught:
                await client.get_diff("acme/widgets", 7)

        assert caught.value.context["bytes"] == 500

    async def test_a_chunked_diff_over_the_cap_is_abandoned_mid_stream(self) -> None:
        """No `Content-Length`, so the cap has to hold while the bytes arrive.

        Buffering first would mean a forty-megabyte diff is already in memory by the time the
        cap is consulted, which is the bug the webhook's body reader exists to avoid.
        """

        async def many_chunks() -> Any:
            for _ in range(50):
                yield b"y" * 100

        recorder = Recorder(httpx.Response(200, content=many_chunks()))

        async with token_client(recorder, diff_max_bytes=250) as client:
            with pytest.raises(PullRequestTooLargeError) as caught:
                await client.get_diff("acme/widgets", 7)

        # Stopped as soon as the cap was passed, not after the whole 5,000 bytes.
        assert cast(int, caught.value.context["bytes_read"]) <= 350

    async def test_a_diff_at_the_cap_is_returned(self) -> None:
        recorder = Recorder(httpx.Response(200, content=b"z" * 100))

        async with token_client(recorder, diff_max_bytes=100) as client:
            diff = await client.get_diff("acme/widgets", 7)

        assert len(diff) == 100

    async def test_githubs_own_refusal_is_read_as_too_large(self) -> None:
        # It stops rendering a diff past roughly twenty thousand lines. Its refusal and ours
        # mean the same thing.
        recorder = Recorder(httpx.Response(406, json={"message": "too large"}))

        async with token_client(recorder) as client:
            with pytest.raises(PullRequestTooLargeError):
                await client.get_diff("acme/widgets", 7)

    async def test_a_server_error_is_retried(self) -> None:
        recorder = Recorder(
            httpx.Response(503, text="unavailable"), httpx.Response(200, text="diff --git\n")
        )

        async with token_client(recorder) as client:
            diff = await client.get_diff("acme/widgets", 7)

        assert diff == "diff --git\n"
        assert len(recorder.calls) == 2

    async def test_a_rate_limit_is_raised_as_one(self) -> None:
        recorder = Recorder(
            httpx.Response(403, headers={"retry-after": "9"}, json={"message": "slow down"})
        )

        async with token_client(recorder) as client:
            with pytest.raises(GitHubRateLimitedError) as caught:
                await client.get_diff("acme/widgets", 7)

        assert caught.value.retry_after_seconds == 9.0
