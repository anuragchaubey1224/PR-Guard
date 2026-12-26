"""FastAPI application factory and HTTP lifespan.

Boundary: HTTP startup only. Creates the app, registers routers, installs the correlation-id
middleware and the exception handlers, and owns engine setup and teardown for the API
process.

The API process must not import worker, agent or Docker code: that is both a layering rule
and a memory budget, and it is asserted by tests/unit/test_import_hygiene.py.

Importing this module has no side effects -- there is no module-level application. The
process entry point builds one with `--factory`, so a test, a migration job or an import
check can read this module without opening a connection pool.
"""

import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Final

from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import SecretStr

from app.api.v1 import routes_health, routes_webhook
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    InfrastructureError,
    InvalidSignatureError,
    MalformedPayloadError,
    PayloadTooLargeError,
    PolicyRejectionError,
    PRGuardError,
)
from app.core.logging import configure_logging, log_context, request_id_var
from app.core.metrics import Metric, count
from app.db.session import Database

logger = logging.getLogger(__name__)

APPLICATION_NAME: Final = "api"

REQUEST_ID_HEADER: Final = "X-Request-ID"

_SAFE_REQUEST_ID: Final = re.compile(r"\A[A-Za-z0-9._-]{1,64}\Z")
"""What an inbound correlation id may look like.

A proxy's id is reused so one request can be followed across hops, but it arrives from
outside: an unbounded or newline-bearing value would be written into every log line this
request produces. Anything else is replaced with one of ours rather than refused, because a
malformed header is no reason to fail a delivery.
"""


def _secret_values(settings: Settings) -> tuple[str | None, ...]:
    """Everything the redactor should scrub from logs and audit rows.

    The connection URLs are registered alongside the credentials because a driver error
    quoting a DSN is the realistic way a password reaches a log line.
    """

    def value(secret: SecretStr | None) -> str | None:
        return secret.get_secret_value() if secret is not None else None

    return (
        value(settings.github_webhook_secret),
        value(settings.github_token),
        value(settings.llm_api_key),
        settings.database_url,
        settings.redis_url,
    )


def _problem(status_code: int, code: str) -> JSONResponse:
    """The body every refusal returns.

    A stable code and the request id, and nothing else. The status already says what kind of
    failure this was, while the exception's own message may name a host, a limit or a driver
    -- that belongs in the log, which is reachable from the same request id.
    """
    return JSONResponse(
        status_code=status_code,
        content={"error": code, "request_id": request_id_var.get()},
    )


def _refusal_handler(
    status_code: int, code: str, level: int
) -> Callable[[Request, Exception], Awaitable[Response]]:
    async def handle(_request: Request, exc: Exception) -> Response:
        fields = exc.log_fields() if isinstance(exc, PRGuardError) else {}
        logger.log(
            level,
            "request refused",
            extra={**fields, "http_status": status_code, "error_code": code},
            exc_info=exc if level >= logging.ERROR else None,
        )
        # Every refusal, not only the webhook's: a 413 on a health path and a bad signature
        # are both requests this system turned away, and distinguishing them is what the
        # `error_code` field is for.
        count(Metric.WEBHOOK_REJECTED, error_code=code, http_status=status_code)
        return _problem(status_code, code)

    return handle


HTTP_TAXONOMY: Final = (
    (
        PayloadTooLargeError,
        status.HTTP_413_CONTENT_TOO_LARGE,
        "payload_too_large",
        logging.WARNING,
    ),
    (InvalidSignatureError, status.HTTP_401_UNAUTHORIZED, "invalid_signature", logging.WARNING),
    (MalformedPayloadError, status.HTTP_400_BAD_REQUEST, "malformed_payload", logging.WARNING),
    (PolicyRejectionError, status.HTTP_400_BAD_REQUEST, "rejected", logging.WARNING),
    (
        InfrastructureError,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "service_unavailable",
        logging.ERROR,
    ),
    (PRGuardError, status.HTTP_500_INTERNAL_SERVER_ERROR, "internal_error", logging.ERROR),
)
"""The failure taxonomy as HTTP.

Registered against the taxonomy's own base classes, so a new error subclass is mapped by
what it *is* rather than needing a line here. Starlette resolves a handler by walking the
exception's MRO, which means the most specific entry wins: `PayloadTooLargeError` is a
`PolicyRejectionError`, and gets 413 rather than 400.

A client error is logged at warning and without a traceback -- a wrong signature is a normal
event on a public endpoint, and a stack trace for each one buries the ones that matter.
Infrastructure and fatal errors carry theirs.
"""


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the API application.

    Settings are a parameter so a test can run the real lifespan against its own
    configuration, rather than the process-wide cached one.
    """
    config = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Own the engine for exactly as long as the process serves requests.

        Logging is configured first so engine construction and any startup failure are
        already structured and already redacted.
        """
        redactor = configure_logging(config.log_level, secrets=_secret_values(config))
        database = Database.create(config, application_name=APPLICATION_NAME)

        app.state.settings = config
        app.state.redactor = redactor
        app.state.database = database

        # No connection is opened here, and readiness is not asserted. A database that is
        # briefly down should leave the process up and answering `/health/ready` with 503,
        # not crash-loop it before it can report anything.
        logger.info("api started", extra={"environment": config.env.value})
        try:
            yield
        finally:
            await database.dispose()
            logger.info("api stopped")

    app = FastAPI(
        title="PRGuard",
        version="1.0.0",
        lifespan=lifespan,
        # The write surface is one endpoint with a signed body; an interactive schema page
        # on a public host is reachable surface that buys nothing.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.middleware("http")
    async def bind_request_id(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Give every request an id, bind it for the duration, and return it.

        Outside the exception handlers rather than inside them, so a refusal carries the same
        id as the log line that explains it and the caller can quote one number.
        """
        incoming = request.headers.get(REQUEST_ID_HEADER)
        request_id = incoming if incoming and _SAFE_REQUEST_ID.match(incoming) else uuid.uuid4().hex

        with log_context(request_id=request_id):
            response = await call_next(request)

        response.headers[REQUEST_ID_HEADER] = request_id
        return response

    for error_type, status_code, code, level in HTTP_TAXONOMY:
        app.add_exception_handler(error_type, _refusal_handler(status_code, code, level))

    app.include_router(routes_health.router)
    app.include_router(routes_webhook.router)

    return app
