"""Liveness and readiness endpoints.

Boundary: bounded dependency checks for container health probes. Readiness verifies
PostgreSQL only, because that is the acceptance dependency; gating ingress on Redis would
recreate exactly the outage the transactional outbox exists to survive, and the API process
deliberately has no Docker socket. The worker reports its own health separately.

The paths are unversioned even though this module sits under `v1`. A probe, a load balancer
and a deploy script should not have to know which version of the API is current in order to
ask whether the process is alive.
"""

import logging
from typing import Literal

from fastapi import APIRouter, Response, status
from pydantic import BaseModel, ConfigDict

from app.api.dependencies import DatabaseDep
from app.core.exceptions import DatabaseUnavailableError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/health", tags=["health"])


class LivenessResponse(BaseModel):
    """Answered from the process alone."""

    model_config = ConfigDict(frozen=True)

    status: Literal["alive"] = "alive"


class ReadinessResponse(BaseModel):
    """Answered after checking what acceptance actually depends on.

    `checks` names each dependency and whether it answered -- never why it did not. A driver
    message can carry the host, the port and the user it tried, and a readiness endpoint is
    typically the most widely reachable route a service has.
    """

    model_config = ConfigDict(frozen=True)

    status: Literal["ready", "unavailable"]
    checks: dict[str, Literal["ok", "unavailable"]]


@router.get(
    "/live",
    summary="Whether the process is running",
    response_model=LivenessResponse,
)
async def live() -> LivenessResponse:
    """Answer from the process alone, touching nothing.

    Deliberately checks no dependency. A liveness probe that fails when the database is
    unreachable gets the container killed and restarted, which cannot fix a database and
    costs the in-flight requests that were still being served -- the outage spreads from
    one dependency to the whole service.
    """
    return LivenessResponse()


@router.get(
    "/ready",
    summary="Whether this instance can accept work",
    response_model=ReadinessResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse}},
)
async def ready(database: DatabaseDep, response: Response) -> ReadinessResponse:
    """Check PostgreSQL, and only PostgreSQL.

    Accepting a webhook means committing a job and its outbox row; nothing else has to be
    reachable for that to be durable. Redis being down delays dispatch and changes no
    answer this endpoint gives, which is the whole point of the outbox.

    The failure is handled here rather than left to the application's exception handlers.
    A probe needs a body it can read on every call, including the ones that say no, and a
    readiness failure during startup or a brief database blip is an expected answer rather
    than an error worth paging about.
    """
    try:
        await database.ping()
    except DatabaseUnavailableError as error:
        # The detail belongs in the log, where the driver's own message is reachable through
        # the exception chain, not in a response.
        logger.warning("readiness check failed", extra=error.log_fields())
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return ReadinessResponse(status="unavailable", checks={"database": "unavailable"})

    return ReadinessResponse(status="ready", checks={"database": "ok"})
