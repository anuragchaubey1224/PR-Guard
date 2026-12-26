"""The ingestion endpoint against real PostgreSQL.

What matters here cannot be asserted against a fake: that the job and its outbox event are
committed *before* the response is written, that GitHub's redelivery of the same event
changes nothing, and that the queue being unreachable changes nothing either -- which is the
entire reason the outbox exists.

The last test in this file is the phase gate: a full request cycle, with its own logging
handler attached, asserting that neither the payload nor the signature reached a log line.
"""

import io
import json
import logging
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.core.enums import JobState, OutboxState, SkipReason
from app.core.security import SIGNATURE_HEADER, compute_signature
from app.db.models import AuditEvent, OutboxEvent, PRJob
from app.main import create_app

pytestmark = pytest.mark.integration

SECRET = "an-integration-webhook-secret"
HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
REPOSITORY_ID = 4242


def body_for(
    *,
    action: str = "opened",
    head_sha: str = HEAD_SHA,
    head_repo_id: int | None = REPOSITORY_ID,
    draft: bool = False,
    author: dict[str, str] | None = None,
    marker: str = "unread-field",
) -> bytes:
    """A delivery, with `marker` planted in fields the system never reads."""
    return json.dumps(
        {
            "action": action,
            "number": 7,
            "repository": {"id": REPOSITORY_ID, "full_name": "acme/widgets"},
            "pull_request": {
                "number": 7,
                "title": marker,
                "body": marker,
                "draft": draft,
                "head": {
                    "sha": head_sha,
                    "ref": marker,
                    "repo": {"id": head_repo_id} if head_repo_id is not None else None,
                },
                "base": {"sha": BASE_SHA, "ref": "main"},
                "user": author or {"login": "dev", "type": "User"},
            },
        }
    ).encode()


def headers_for(body: bytes, *, delivery: str = "d-1", secret: str = SECRET) -> dict[str, str]:
    return {
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": delivery,
        SIGNATURE_HEADER: compute_signature(body, secret),
    }


@pytest.fixture(autouse=True)
def _restore_root_logging() -> Iterator[None]:
    """Each lifespan installs its own handlers; put the suite's back afterwards."""
    root = logging.getLogger()
    handlers = root.handlers[:]
    level = root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest_asyncio.fixture(loop_scope="session")
async def reader(dedicated_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """An empty table set, and a separate connection to read back what was committed.

    Separate on purpose: if the handler responded before committing, a read on another
    connection finds nothing, and that is the acceptance contract. Rows are cleared on the
    way in rather than out -- on the way out this session's own transaction is still open,
    and the two would wait on each other.
    """
    async with dedicated_engine.begin() as connection:
        await connection.execute(text("DELETE FROM pr_jobs"))
    async with AsyncSession(dedicated_engine, expire_on_commit=False) as session:
        yield session


def settings_for(database_url: str, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "database_url": database_url,
        "github_webhook_secret": SECRET,
    }
    return Settings(_env_file=None, **{**defaults, **overrides})


@pytest_asyncio.fixture(loop_scope="session")
async def api(dedicated_database: str, reader: AsyncSession) -> AsyncIterator[httpx.AsyncClient]:
    """The real application, lifespan and all, against this module's own database."""
    app = create_app(settings_for(dedicated_database))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
            yield client


async def count_of(session: AsyncSession, model: type[object]) -> int:
    return (await session.scalar(select(func.count()).select_from(model))) or 0


class TestTheHappyPath:
    async def test_the_job_is_committed_before_the_response_is_written(
        self, api: httpx.AsyncClient, reader: AsyncSession
    ) -> None:
        """The acceptance contract.

        Read back on a different connection: if the handler had responded before committing,
        this read would find nothing, and GitHub would have been told the work was durable
        when it was not.
        """
        body = body_for()

        response = await api.post("/webhooks/github", content=body, headers=headers_for(body))

        assert response.status_code == 202
        job_id = response.json()["job_id"]

        job = await reader.get(PRJob, job_id)
        assert job is not None
        assert job.state is JobState.ACCEPTED
        assert job.head_sha == HEAD_SHA
        assert job.repository_full_name == "acme/widgets"

    async def test_the_outbox_event_is_committed_with_it(
        self, api: httpx.AsyncClient, reader: AsyncSession
    ) -> None:
        body = body_for()

        await api.post("/webhooks/github", content=body, headers=headers_for(body))

        event = await reader.scalar(select(OutboxEvent))
        assert event is not None
        assert event.state is OutboxState.PENDING
        assert event.attempts == 0

    async def test_the_acceptance_is_audited(
        self, api: httpx.AsyncClient, reader: AsyncSession
    ) -> None:
        body = body_for()

        await api.post("/webhooks/github", content=body, headers=headers_for(body))

        audit = await reader.scalar(select(AuditEvent))
        assert audit is not None
        assert audit.event_type == "delivery_accepted"


class TestRedelivery:
    async def test_the_same_delivery_twice_yields_one_job(
        self, api: httpx.AsyncClient, reader: AsyncSession
    ) -> None:
        # GitHub redelivers on a timeout, and may be told to redeliver by hand.
        body = body_for()
        headers = headers_for(body)

        first = await api.post("/webhooks/github", content=body, headers=headers)
        second = await api.post("/webhooks/github", content=body, headers=headers)

        assert first.status_code == second.status_code == 202
        assert first.json()["job_id"] == second.json()["job_id"]
        assert await count_of(reader, PRJob) == 1
        assert await count_of(reader, OutboxEvent) == 1

    async def test_a_redelivery_does_not_retire_the_newer_job(
        self, api: httpx.AsyncClient, reader: AsyncSession
    ) -> None:
        """The reason the replay check comes before every write.

        A redelivery arriving after a newer push must not end the review that is running for
        the current head and then hand back the old job's id as though nothing happened.
        """
        old_body = body_for(head_sha="c" * 40)
        old_headers = headers_for(old_body, delivery="d-old")
        await api.post("/webhooks/github", content=old_body, headers=old_headers)

        new_body = body_for(action="synchronize", head_sha="d" * 40)
        new = await api.post(
            "/webhooks/github", content=new_body, headers=headers_for(new_body, delivery="d-new")
        )
        new_job_id = new.json()["job_id"]

        replay = await api.post("/webhooks/github", content=old_body, headers=old_headers)

        assert replay.status_code == 202
        current = await reader.get(PRJob, new_job_id)
        assert current is not None
        assert current.state is JobState.ACCEPTED


class TestSuperseding:
    async def test_a_new_push_retires_the_earlier_job(
        self, api: httpx.AsyncClient, reader: AsyncSession
    ) -> None:
        first_body = body_for(head_sha="c" * 40)
        first = await api.post(
            "/webhooks/github", content=first_body, headers=headers_for(first_body, delivery="d-1")
        )

        second_body = body_for(action="synchronize", head_sha="e" * 40)
        await api.post(
            "/webhooks/github",
            content=second_body,
            headers=headers_for(second_body, delivery="d-2"),
        )

        retired = await reader.get(PRJob, first.json()["job_id"])
        assert retired is not None
        await reader.refresh(retired)
        assert retired.state is JobState.SUPERSEDED
        assert retired.superseded_at is not None


class TestSkips:
    async def test_a_fork_is_recorded_and_never_queued(
        self, api: httpx.AsyncClient, reader: AsyncSession
    ) -> None:
        body = body_for(head_repo_id=999999)

        response = await api.post("/webhooks/github", content=body, headers=headers_for(body))

        assert response.status_code == 202
        assert response.json()["skip_reason"] == SkipReason.FORK.value
        job = await reader.get(PRJob, response.json()["job_id"])
        assert job is not None
        assert job.state is JobState.SKIPPED_FORK
        # No event means no checkout, no container and no model spend.
        assert await count_of(reader, OutboxEvent) == 0

    async def test_a_draft_is_recorded_and_never_queued(
        self, api: httpx.AsyncClient, reader: AsyncSession
    ) -> None:
        body = body_for(draft=True)

        response = await api.post("/webhooks/github", content=body, headers=headers_for(body))

        job = await reader.get(PRJob, response.json()["job_id"])
        assert job is not None
        assert job.state is JobState.SKIPPED_POLICY
        assert job.skip_reason is SkipReason.DRAFT
        assert await count_of(reader, OutboxEvent) == 0


class TestRefusals:
    async def test_a_bad_signature_is_401_and_writes_nothing(
        self, api: httpx.AsyncClient, reader: AsyncSession
    ) -> None:
        body = body_for()
        headers = headers_for(body, secret="the-wrong-secret-entirely")

        response = await api.post("/webhooks/github", content=body, headers=headers)

        assert response.status_code == 401
        assert response.json()["error"] == "invalid_signature"
        assert await count_of(reader, PRJob) == 0

    async def test_an_oversized_body_is_413_and_writes_nothing(
        self, dedicated_database: str, reader: AsyncSession
    ) -> None:
        app = create_app(settings_for(dedicated_database, max_webhook_body_bytes=64))
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
                body = body_for()
                response = await client.post(
                    "/webhooks/github", content=body, headers=headers_for(body)
                )

        assert response.status_code == 413
        assert response.json()["error"] == "payload_too_large"
        assert await count_of(reader, PRJob) == 0

    async def test_an_unreachable_database_is_503(self) -> None:
        # Not a 500. The failure is someone else's outage and retrying could work, which is
        # exactly what the taxonomy exists to say.
        app = create_app(settings_for("postgresql+asyncpg://prguard:prguard@127.0.0.1:1/absent"))
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
                body = body_for()
                response = await client.post(
                    "/webhooks/github", content=body, headers=headers_for(body)
                )

        assert response.status_code == 503
        assert response.json()["error"] == "service_unavailable"


class TestTheQueueIsNotOnThisPath:
    async def test_an_unreachable_redis_still_accepts_the_delivery(
        self, dedicated_database: str, reader: AsyncSession
    ) -> None:
        """The outbox's whole purpose, asserted rather than assumed.

        The queue is pointed at a closed port. Acceptance is a database commit, so the
        delivery is still durable and the dispatcher will find the event whenever Redis
        comes back.
        """
        app = create_app(settings_for(dedicated_database, redis_url="redis://127.0.0.1:1/0"))
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
                body = body_for()
                response = await client.post(
                    "/webhooks/github", content=body, headers=headers_for(body)
                )

        assert response.status_code == 202
        event = await reader.scalar(select(OutboxEvent))
        assert event is not None
        assert event.state is OutboxState.PENDING


class TestThePhaseGate:
    async def test_no_log_line_carries_the_payload_or_the_signature(
        self, dedicated_database: str, reader: AsyncSession
    ) -> None:
        """The gate for this phase.

        Captured through the formatter the application installed, redactor included, so what
        is asserted is what would actually have been written.
        """
        marker = "a-string-that-must-never-be-logged"
        app = create_app(settings_for(dedicated_database))

        async with app.router.lifespan_context(app):
            captured = io.StringIO()
            root = logging.getLogger()
            handler = logging.StreamHandler(captured)
            handler.setFormatter(root.handlers[0].formatter)
            root.addHandler(handler)
            root.setLevel(logging.DEBUG)

            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
                accepted = body_for(marker=marker)
                await client.post(
                    "/webhooks/github", content=accepted, headers=headers_for(accepted)
                )
                # And the refusal path, where an error is most tempted to quote its input.
                await client.post(
                    "/webhooks/github",
                    content=accepted,
                    headers=headers_for(accepted, delivery="d-2", secret="wrong-secret-here"),
                )

            root.removeHandler(handler)

        written = captured.getvalue()
        assert written, "nothing was captured, so this test proves nothing"
        assert marker not in written
        assert compute_signature(accepted, SECRET) not in written
        assert SECRET not in written
