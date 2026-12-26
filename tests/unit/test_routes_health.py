"""Health endpoints.

Two properties carry real operational weight and are asserted directly: liveness touches no
dependency, and readiness checks PostgreSQL and nothing else. A liveness probe that fails on
a database outage gets the container restarted, which cannot fix a database; a readiness
probe that also checked Redis would remove the instance from ingress during exactly the
outage the transactional outbox exists to survive.
"""

import ast
import pathlib
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI

from app.api.v1 import routes_health
from app.api.v1.routes_health import router
from app.core.exceptions import ConfigurationError, DatabaseUnavailableError

pytestmark = pytest.mark.unit

SOURCE = pathlib.Path(routes_health.__file__)


class FakeDatabase:
    """Counts pings, and fails them on request."""

    def __init__(self, *, healthy: bool = True) -> None:
        self.healthy = healthy
        self.pings = 0

    async def ping(self) -> None:
        self.pings += 1
        if not self.healthy:
            raise DatabaseUnavailableError(
                "database did not answer", context={"timeout_seconds": 2.0}
            )


def build_app(database: FakeDatabase | None) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    if database is not None:
        app.state.database = database
    return app


async def client_for(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://probe") as client:
        yield client


async def get(app: FastAPI, path: str) -> httpx.Response:
    async for client in client_for(app):
        return await client.get(path)
    raise AssertionError("the client was never created")


class TestLiveness:
    async def test_it_answers_alive(self) -> None:
        response = await get(build_app(FakeDatabase()), "/health/live")

        assert response.status_code == 200
        assert response.json() == {"status": "alive"}

    async def test_it_touches_no_dependency(self) -> None:
        # The property, not a side effect of it: a liveness probe that reaches the database
        # turns a database outage into a restart loop.
        database = FakeDatabase()

        await get(build_app(database), "/health/live")

        assert database.pings == 0

    async def test_it_answers_while_the_database_is_down(self) -> None:
        response = await get(build_app(FakeDatabase(healthy=False)), "/health/live")

        assert response.status_code == 200

    async def test_it_answers_with_no_database_configured_at_all(self) -> None:
        # Nothing is injected, which is the strongest form of "touches no dependency".
        response = await get(build_app(None), "/health/live")

        assert response.status_code == 200


class TestReadiness:
    async def test_a_reachable_database_is_ready(self) -> None:
        response = await get(build_app(FakeDatabase()), "/health/ready")

        assert response.status_code == 200
        assert response.json() == {"status": "ready", "checks": {"database": "ok"}}

    async def test_an_unreachable_database_is_not_ready(self) -> None:
        response = await get(build_app(FakeDatabase(healthy=False)), "/health/ready")

        assert response.status_code == 503
        assert response.json() == {
            "status": "unavailable",
            "checks": {"database": "unavailable"},
        }

    async def test_the_database_is_checked_once(self) -> None:
        database = FakeDatabase()

        await get(build_app(database), "/health/ready")

        assert database.pings == 1

    async def test_postgresql_is_the_only_dependency_reported(self) -> None:
        # D13 as an assertion. A second entry here would mean ingress had been gated on
        # something acceptance does not need.
        response = await get(build_app(FakeDatabase()), "/health/ready")

        assert set(response.json()["checks"]) == {"database"}

    async def test_a_failure_says_nothing_about_the_connection(self) -> None:
        # This route is usually the most widely reachable one a service has, and a driver
        # message carries the host, port and user it tried.
        response = await get(build_app(FakeDatabase(healthy=False)), "/health/ready")

        body = response.text.lower()
        for leak in ("postgres", "asyncpg", "127.0.0.1", "localhost", "password", "5432"):
            assert leak not in body, f"the response mentions {leak}"

    async def test_the_detail_goes_to_the_log(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("WARNING"):
            await get(build_app(FakeDatabase(healthy=False)), "/health/ready")

        records = [r for r in caplog.records if r.name == routes_health.__name__]
        assert len(records) == 1
        # Also proves `log_fields()` is accepted as `extra`; the logging module refuses
        # several keys there, and a rejected one would raise inside the handler.
        assert records[0].failure_class == "infra_failure"  # type: ignore[attr-defined]


class TestWiring:
    async def test_a_missing_database_is_a_wiring_mistake(self) -> None:
        # Not a 503: an app assembled without a lifespan is broken, not unready.
        with pytest.raises(ConfigurationError):
            await get(build_app(None), "/health/ready")


class TestDependencyBoundary:
    """D13 is a claim about what this module may reach for."""

    def test_nothing_outside_postgresql_is_imported(self) -> None:
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])

        forbidden = {"redis", "docker", "arq", "langgraph", "langchain_core"}
        assert imported & forbidden == set()
