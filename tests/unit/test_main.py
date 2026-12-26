"""The application factory.

Two things are asserted beyond wiring: that the failure taxonomy becomes the right status
code, resolved by what an error *is* rather than by a list of names, and that no refusal body
carries the exception's own message. The second is the phase gate -- this endpoint is public,
and our messages name hosts, limits and drivers.
"""

import contextlib
import logging
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

import app.main as main_module
from app.core.config import Settings
from app.core.exceptions import (
    ConfigurationError,
    DatabaseUnavailableError,
    InvalidSignatureError,
    MalformedPayloadError,
    PayloadTooLargeError,
    PolicyRejectionError,
    QueueUnavailableError,
)
from app.main import REQUEST_ID_HEADER, create_app

pytestmark = pytest.mark.unit

RAISERS: dict[str, Exception] = {
    "too-large": PayloadTooLargeError("body too big", context={"limit_bytes": 2048}),
    "bad-signature": InvalidSignatureError("the signature does not match the body"),
    "malformed": MalformedPayloadError("the payload does not match the expected shape"),
    "rejected": PolicyRejectionError("some other rule refused this"),
    "db-down": DatabaseUnavailableError(
        "database did not answer at postgres-host:5432", context={"timeout_seconds": 2.0}
    ),
    "queue-down": QueueUnavailableError("redis did not answer"),
    "misconfigured": ConfigurationError("a setting is wrong"),
}


@pytest.fixture(autouse=True)
def _restore_root_logging() -> Iterator[None]:
    """The lifespan replaces the root handlers; put them back for everyone else."""
    root = logging.getLogger()
    handlers = root.handlers[:]
    level = root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


def build_app(**overrides: Any) -> FastAPI:
    app = create_app(settings(**overrides))

    @app.get("/boom/{kind}")
    async def boom(kind: str) -> None:
        raise RAISERS[kind]

    return app


@contextlib.asynccontextmanager
async def running(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """The app with its real lifespan run, which is what fills `app.state`."""
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
            yield client


class TestTheLifespan:
    async def test_it_provides_what_the_routes_depend_on(self) -> None:
        app = build_app()

        async with running(app):
            assert app.state.database is not None
            assert app.state.redactor is not None
            assert app.state.settings.env.value == "local"

    async def test_the_engine_is_disposed_on_shutdown(self) -> None:
        # Disposing an engine replaces its pool, so the identity change is the disposal
        # itself rather than a stand-in for it.
        app = build_app()

        async with running(app):
            pool_while_serving = app.state.database.engine.pool

        assert app.state.database.engine.pool is not pool_while_serving

    async def test_startup_opens_no_connection(self) -> None:
        # A database that is briefly down must leave the process up and answering 503,
        # not crash-loop it before it can report anything.
        app = build_app(database_url="postgresql+asyncpg://nobody:nobody@127.0.0.1:1/absent")

        async with running(app) as client:
            response = await client.get("/health/live")

        assert response.status_code == 200

    async def test_the_routes_are_served_the_settings_the_app_was_built_with(self) -> None:
        """Not the process-wide cache.

        A factory that accepted settings while its routes resolved a different object would
        be a split brain, visible only under a non-default configuration -- which is to say,
        in production and never in a test.
        """
        app = build_app(max_webhook_body_bytes=8)

        async with running(app) as client:
            response = await client.post("/webhooks/github", content=b"x" * 64)

        assert response.status_code == 413

    async def test_importing_the_module_builds_nothing(self) -> None:
        # The factory is the only way in, so an import check or a migration job can read
        # this module without opening a connection pool.
        assert not hasattr(main_module, "app")


class TestTheRequestId:
    async def test_one_is_generated_and_returned(self) -> None:
        async with running(build_app()) as client:
            response = await client.get("/health/live")

        assert len(response.headers[REQUEST_ID_HEADER]) == 32

    async def test_a_proxy_id_is_reused(self) -> None:
        async with running(build_app()) as client:
            response = await client.get("/health/live", headers={REQUEST_ID_HEADER: "edge-7f3a2b"})

        assert response.headers[REQUEST_ID_HEADER] == "edge-7f3a2b"

    @pytest.mark.parametrize(
        "supplied",
        ["x" * 65, "has spaces", "line\nbreak", "semi;colon", ""],
        ids=["too long", "spaces", "newline", "punctuation", "empty"],
    )
    async def test_an_unusable_id_is_replaced_not_refused(self, supplied: str) -> None:
        # It is written into every log line this request produces, so it is bounded. A bad
        # header is still no reason to fail a delivery.
        async with running(build_app()) as client:
            response = await client.get("/health/live", headers={REQUEST_ID_HEADER: supplied})

        assert response.status_code == 200
        assert response.headers[REQUEST_ID_HEADER] != supplied

    async def test_a_refusal_carries_the_same_id_as_its_header(self) -> None:
        async with running(build_app()) as client:
            response = await client.get("/boom/malformed")

        assert response.json()["request_id"] == response.headers[REQUEST_ID_HEADER]


class TestTheTaxonomy:
    @pytest.mark.parametrize(
        ("kind", "expected_status", "expected_code"),
        [
            ("too-large", 413, "payload_too_large"),
            ("bad-signature", 401, "invalid_signature"),
            ("malformed", 400, "malformed_payload"),
            ("rejected", 400, "rejected"),
            ("db-down", 503, "service_unavailable"),
            ("queue-down", 503, "service_unavailable"),
            ("misconfigured", 500, "internal_error"),
        ],
    )
    async def test_each_failure_class_becomes_its_status(
        self, kind: str, expected_status: int, expected_code: str
    ) -> None:
        async with running(build_app()) as client:
            response = await client.get(f"/boom/{kind}")

        assert response.status_code == expected_status
        assert response.json()["error"] == expected_code

    async def test_a_subclass_resolves_to_the_more_specific_entry(self) -> None:
        # PayloadTooLargeError is a PolicyRejectionError. Resolving by the exception's MRO is
        # what keeps it a 413 instead of collapsing into the 400 its base class maps to.
        async with running(build_app()) as client:
            specific = await client.get("/boom/too-large")
            general = await client.get("/boom/rejected")

        assert (specific.status_code, general.status_code) == (413, 400)

    async def test_an_error_mapped_only_by_its_base_class_still_resolves(self) -> None:
        # QueueUnavailableError has no entry of its own; it is an InfrastructureError, and
        # that is enough. A new subclass should not need a line in the table.
        async with running(build_app()) as client:
            response = await client.get("/boom/queue-down")

        assert response.status_code == 503

    @pytest.mark.parametrize("kind", sorted(RAISERS))
    async def test_no_refusal_quotes_the_exception(self, kind: str) -> None:
        # The gate. Our messages name hosts, ports, limits and drivers.
        async with running(build_app()) as client:
            response = await client.get(f"/boom/{kind}")

        body = response.text.lower()
        assert set(response.json()) == {"error", "request_id"}
        for leak in ("postgres", "redis", "5432", "signature does not match", "limit_bytes"):
            assert leak not in body, f"the {kind} response mentions {leak}"


class TestTheSurface:
    @pytest.mark.parametrize("path", ["/health/live", "/health/ready"])
    async def test_the_health_routes_are_mounted(self, path: str) -> None:
        async with running(build_app()) as client:
            response = await client.get(path)

        assert response.status_code != 404

    async def test_the_webhook_route_is_mounted(self) -> None:
        async with running(build_app(github_webhook_secret="a-secret-long-enough")) as client:
            response = await client.post("/webhooks/github", content=b"{}")

        # Refused for want of a signature, which means the route exists.
        assert response.status_code == 401

    @pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
    async def test_no_interactive_schema_is_served(self, path: str) -> None:
        # Reachable surface on a public host that buys nothing: the write surface is one
        # endpoint and it requires a signed body.
        async with running(build_app()) as client:
            response = await client.get(path)

        assert response.status_code == 404
