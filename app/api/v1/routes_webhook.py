"""The GitHub webhook endpoint.

Boundary: the only place untrusted input enters the system, and the only write this process
makes. The order of the checks below is the design, not an implementation detail -- each one
assumes the previous has passed, and several are cheap guards standing in front of expensive
or irreversible work.

What this endpoint owes GitHub is a fast `202` once the delivery is durable. Queueing is the
outbox dispatcher's problem, so Redis being down changes nothing here.

Nothing in this module logs a payload body or a signature header. The body is attacker-
controlled and the header is a credential-equivalent; both are useless in a log and
dangerous in one.
"""

import json
import logging
from typing import Final, Literal
from uuid import UUID

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, ConfigDict, ValidationError

from app.api.dependencies import DatabaseDep, RedactorDep, SettingsDep
from app.api.schemas import PullRequestEvent
from app.api.skip_policy import skip_reason_for
from app.core.enums import SkipReason
from app.core.exceptions import MalformedPayloadError, PayloadTooLargeError
from app.core.logging import log_context
from app.core.metrics import Metric, count
from app.core.redaction import Redactor
from app.core.security import SIGNATURE_HEADER, verify_signature
from app.db import repositories as repo
from app.db.session import Database

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

EVENT_HEADER: Final = "X-GitHub-Event"
DELIVERY_HEADER: Final = "X-GitHub-Delivery"

HANDLED_EVENT: Final = "pull_request"

HANDLED_ACTIONS: Final = frozenset({"opened", "reopened", "synchronize", "ready_for_review"})
"""The actions that mean there is new code to look at.

`edited` changes a title or description, `closed` and `labeled` change nothing we review, and
`converted_to_draft` only matters once a later push arrives. Each of those is acknowledged
and dropped. Deliberately narrow: an action absent from this set costs nothing, while one
wrongly included costs a checkout, a container and model spend.
"""

MAX_DELIVERY_ID_LENGTH: Final = 64
"""The width of the column this becomes. GitHub sends a UUID; anything longer is refused here
rather than failing as a database error after the signature has already been verified."""


class DeliveryOutcome(BaseModel):
    """What was done with a delivery.

    One shape for all three answers, so GitHub's delivery log and our tests read the same way
    whether the work was accepted, skipped or dropped.
    """

    model_config = ConfigDict(frozen=True)

    status: Literal["accepted", "skipped", "ignored"]
    job_id: UUID | None = None
    skip_reason: SkipReason | None = None


async def read_body_within(request: Request, limit: int) -> bytes:
    """The raw body, or a refusal before it is all in memory.

    Both checks are needed. `Content-Length` lets an oversized request be refused without
    reading it at all, and the running total catches a request that declares a small body and
    then sends a large one. Reading first and measuring afterwards would make the cap
    decorative: by then the memory is already spent, which on a 1 GB host is the whole
    attack.
    """
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise PayloadTooLargeError(
            "the declared body size exceeds the ingestion cap",
            context={"limit_bytes": limit, "declared_bytes": int(declared)},
        )

    chunks: list[bytes] = []
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > limit:
            raise PayloadTooLargeError(
                "the body exceeds the ingestion cap", context={"limit_bytes": limit}
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _delivery_id_from(request: Request) -> str:
    """The idempotency key, which is a header rather than anything in the payload."""
    delivery_id = request.headers.get(DELIVERY_HEADER)
    if not delivery_id:
        raise MalformedPayloadError(f"the {DELIVERY_HEADER} header is missing")
    if len(delivery_id) > MAX_DELIVERY_ID_LENGTH:
        raise MalformedPayloadError(
            f"the {DELIVERY_HEADER} header is too long",
            context={"limit": MAX_DELIVERY_ID_LENGTH},
        )
    return delivery_id


def _parse(body: bytes) -> dict[str, object]:
    """The body as an object, with the parse failure named rather than escaping as a 500."""
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as error:
        raise MalformedPayloadError("the body is not valid JSON") from error
    if not isinstance(payload, dict):
        raise MalformedPayloadError("the body is not a JSON object")
    return payload


async def _persist(
    database: Database,
    *,
    event: PullRequestEvent,
    delivery_id: str,
    reason: SkipReason | None,
    redactor: Redactor,
) -> DeliveryOutcome:
    """One transaction: the job, its outbox event, the retired siblings and the audit row.

    The replay check runs inside the transaction and before any write. A delivery GitHub is
    redelivering must not retire the newer job that has since been accepted for the same pull
    request -- that would end a live review and then hand back the old job's id as though
    nothing had happened.

    The insert comes before the supersede for the same reason, from the other direction: it
    is what proves this delivery is new. Two copies of one delivery racing here both pass the
    replay check, but only one insert succeeds, and only that one goes on to retire anything.
    """
    new_job = event.as_new_job(delivery_id=delivery_id, event=HANDLED_EVENT)

    async with database.transaction() as session:
        replayed = await repo.get_job_by_delivery_id(session, delivery_id)
        if replayed is not None:
            logger.info("delivery replayed", extra={"job_id": str(replayed.id)})
            return DeliveryOutcome(
                status="skipped" if replayed.skip_reason else "accepted",
                job_id=replayed.id,
                skip_reason=replayed.skip_reason,
            )

        if reason is not None:
            creation = await repo.create_skipped_job(session, new_job, reason=reason)
        else:
            creation = await repo.create_job_with_outbox(session, new_job)

        superseded: list[UUID] = []
        if creation.created:
            # Also when this delivery is skipped. The head has moved, so an earlier job for
            # this pull request would describe code that no longer exists, and a comment
            # about vanished code is worse than no comment.
            superseded = await repo.supersede_open_jobs(
                session,
                repository_full_name=new_job.repository_full_name,
                pr_number=new_job.pr_number,
                keep_job_id=creation.job.id,
            )
            await repo.append_audit_event(
                session,
                job_id=creation.job.id,
                event_type="delivery_skipped" if reason else "delivery_accepted",
                payload={
                    "action": new_job.action,
                    "repository": new_job.repository_full_name,
                    "pr_number": new_job.pr_number,
                    "head_sha": new_job.head_sha,
                    "is_fork": new_job.is_fork,
                    "skip_reason": reason.value if reason else None,
                    "superseded": [str(job_id) for job_id in superseded],
                },
                redactor=redactor,
            )

        job_id = creation.job.id

    logger.info(
        "delivery skipped" if reason else "delivery accepted",
        extra={
            "job_id": str(job_id),
            "action": new_job.action,
            "pr_number": new_job.pr_number,
            "skip_reason": reason.value if reason else None,
            "superseded_count": len(superseded),
        },
    )
    # A skip is an acceptance as far as the edge is concerned: the delivery was verified and
    # answered. `WEBHOOK_REJECTED` counts the ones that never got that far -- a bad signature,
    # an oversized body, an event this system does not handle -- which are counted where they
    # are refused, in the exception handlers.
    count(Metric.WEBHOOK_ACCEPTED, event=new_job.event, action=new_job.action)
    if reason is None:
        count(Metric.JOB_ENQUEUED, repository=new_job.repository_full_name)
    if superseded:
        count(Metric.JOB_SUPERSEDED, len(superseded), repository=new_job.repository_full_name)
    return DeliveryOutcome(
        status="skipped" if reason else "accepted",
        job_id=job_id,
        skip_reason=reason,
    )


@router.post(
    "/github",
    summary="Receive a GitHub webhook delivery",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=DeliveryOutcome,
)
async def receive_github_delivery(
    request: Request,
    response: Response,
    database: DatabaseDep,
    settings: SettingsDep,
    redactor: RedactorDep,
) -> DeliveryOutcome:
    """Accept a delivery, or say honestly why it was not acted on.

    The body is read under a cap, authenticated against the raw bytes, filtered, validated,
    checked for replay and then committed. Everything expensive sits behind the signature
    check, so an unauthenticated request never reaches the parser, the database or the
    skip rule.
    """
    body = await read_body_within(request, settings.max_webhook_body_bytes)

    secret = settings.github_webhook_secret
    verify_signature(
        body,
        request.headers.get(SIGNATURE_HEADER),
        secret.get_secret_value() if secret else None,
    )

    delivery_id = _delivery_id_from(request)

    with log_context(delivery_id=delivery_id):
        event_name = request.headers.get(EVENT_HEADER)
        if event_name != HANDLED_EVENT:
            # Acknowledged rather than refused: GitHub sends `ping` on installation and may
            # send events a future subscription adds, and answering those with an error
            # would make the delivery log look broken when nothing is.
            logger.info("event ignored", extra={"github_event": event_name})
            response.status_code = status.HTTP_202_ACCEPTED
            return DeliveryOutcome(status="ignored")

        payload = _parse(body)

        # Before validation, not after. An action we never act on should be dropped whatever
        # shape its payload has; validating first would turn an uninteresting delivery into
        # a 400 for a field we were never going to read.
        action = payload.get("action")
        if not isinstance(action, str) or action not in HANDLED_ACTIONS:
            logger.info(
                "action ignored", extra={"action": action if isinstance(action, str) else None}
            )
            return DeliveryOutcome(status="ignored")

        try:
            event = PullRequestEvent.model_validate(payload)
        except ValidationError as error:
            # The reason, not the payload: the body is attacker-controlled.
            raise MalformedPayloadError(
                "the payload does not match the expected shape",
                context={"problems": error.error_count()},
            ) from error

        return await _persist(
            database,
            event=event,
            delivery_id=delivery_id,
            reason=skip_reason_for(event, settings),
            redactor=redactor,
        )
