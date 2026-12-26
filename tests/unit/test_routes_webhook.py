"""The webhook endpoint's guards and its order of checks.

What is asserted here is everything that happens *before* the database: the body cap, the
signature, the event and action filters, and the fact that none of the rejected paths opens
a transaction. The accepted and skipped paths are asserted against a real database in the
integration tier, where committing before responding is the thing worth proving.
"""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.api.v1.routes_webhook import (
    DELIVERY_HEADER,
    EVENT_HEADER,
    HANDLED_ACTIONS,
    MAX_DELIVERY_ID_LENGTH,
    router,
)
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    InvalidSignatureError,
    MalformedPayloadError,
    PayloadTooLargeError,
)
from app.core.redaction import Redactor
from app.core.security import SIGNATURE_HEADER, compute_signature

pytestmark = pytest.mark.unit

SECRET = "a-secret-long-enough-to-pass"
HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40


class RefusingTransaction:
    """Fails the moment it is entered, naming what happened."""

    async def __aenter__(self) -> object:
        raise AssertionError("this test should never have reached the database")

    async def __aexit__(self, *exc: object) -> None:
        return None


class SpyDatabase:
    """Counts transactions, so "nothing was written" is asserted rather than assumed.

    The counter rises when a transaction is *asked for*, which is what makes
    `transactions == 0` mean the route stopped before the database rather than merely
    failing inside it.
    """

    def __init__(self) -> None:
        self.transactions = 0

    def transaction(self) -> RefusingTransaction:
        self.transactions += 1
        return RefusingTransaction()


def settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {"github_webhook_secret": SECRET}
    return Settings(_env_file=None, **{**defaults, **overrides})


def build_app(config: Settings | None = None) -> tuple[FastAPI, SpyDatabase]:
    app = FastAPI()
    app.include_router(router)
    database = SpyDatabase()
    app.state.database = database
    app.state.redactor = Redactor()
    app.dependency_overrides[get_settings] = lambda: config or settings()
    return app, database


def delivery_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "action": "opened",
        "repository": {"id": 42, "full_name": "acme/widgets"},
        "pull_request": {
            "number": 7,
            "draft": False,
            "head": {"sha": HEAD_SHA, "repo": {"id": 42}},
            "base": {"sha": BASE_SHA},
            "user": {"login": "dev", "type": "User"},
        },
    }
    return {**body, **overrides}


async def post(
    app: FastAPI,
    *,
    body: bytes,
    event: str | None = "pull_request",
    delivery: str | None = "d-1",
    signature: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> httpx.Response:
    headers = dict(extra_headers or {})
    if event is not None:
        headers[EVENT_HEADER] = event
    if delivery is not None:
        headers[DELIVERY_HEADER] = delivery
    headers[SIGNATURE_HEADER] = (
        signature if signature is not None else compute_signature(body, SECRET)
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
    async with httpx.AsyncClient(transport=transport, base_url="http://hook") as client:
        return await client.post("/webhooks/github", content=body, headers=headers)


class TestTheBodyCap:
    async def test_an_oversized_body_is_refused(self) -> None:
        app, database = build_app(settings(max_webhook_body_bytes=64))

        with pytest.raises(PayloadTooLargeError):
            await post(app, body=b"x" * 128)

        assert database.transactions == 0

    async def test_a_body_at_the_limit_is_read(self) -> None:
        # Off-by-one in the other direction would refuse a legitimate delivery.
        body = json.dumps(delivery_body()).encode()
        app, _ = build_app(settings(max_webhook_body_bytes=len(body)))

        response = await post(app, body=body, event="ping")

        assert response.status_code == 202

    async def test_a_body_that_understates_its_length_is_still_refused(self) -> None:
        # The running total, not the header, is what makes the cap real.
        app, _ = build_app(settings(max_webhook_body_bytes=16))
        body = b"x" * 128

        with pytest.raises(PayloadTooLargeError):
            await post(app, body=body, extra_headers={"content-length": "8"})

    async def test_a_large_body_is_refused_before_all_of_it_is_read(self) -> None:
        """What makes the cap real rather than decorative.

        Sent as chunks with no `Content-Length`, so only the running total can stop it. If
        the handler buffered first and measured afterwards, every chunk would be pulled and
        the memory would already be spent by the time the request was refused -- which on a
        1 GB host is the whole attack.
        """
        app, _ = build_app(settings(max_webhook_body_bytes=1024))
        pulled = 0

        async def chunks() -> AsyncIterator[bytes]:
            nonlocal pulled
            for _ in range(1000):
                pulled += 1024
                yield b"x" * 1024

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
        async with httpx.AsyncClient(transport=transport, base_url="http://hook") as client:
            with pytest.raises(PayloadTooLargeError):
                await client.post(
                    "/webhooks/github",
                    content=chunks(),
                    headers={
                        EVENT_HEADER: "pull_request",
                        DELIVERY_HEADER: "d-1",
                        SIGNATURE_HEADER: "sha256=" + "0" * 64,
                    },
                )

        assert pulled <= 2048, f"read {pulled} bytes to refuse a 1024-byte cap"

    async def test_the_cap_is_applied_before_the_signature(self) -> None:
        # Cheapest guard first: an oversized body must not be buffered just to find out it
        # was unsigned.
        app, _ = build_app(settings(max_webhook_body_bytes=16))

        with pytest.raises(PayloadTooLargeError):
            await post(app, body=b"x" * 128, signature="sha256=" + "0" * 64)


class TestTheSignature:
    async def test_a_wrong_signature_is_refused(self) -> None:
        app, database = build_app()

        with pytest.raises(InvalidSignatureError):
            await post(
                app, body=json.dumps(delivery_body()).encode(), signature="sha256=" + "0" * 64
            )

        assert database.transactions == 0

    async def test_a_missing_signature_is_refused(self) -> None:
        app, _ = build_app()
        body = json.dumps(delivery_body()).encode()

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
        async with httpx.AsyncClient(transport=transport, base_url="http://hook") as client:
            with pytest.raises(InvalidSignatureError):
                await client.post(
                    "/webhooks/github",
                    content=body,
                    headers={EVENT_HEADER: "pull_request", DELIVERY_HEADER: "d-1"},
                )

    async def test_the_signature_is_checked_before_the_payload_is_parsed(self) -> None:
        # A body that is not JSON at all still fails on the signature, which is what keeps
        # the parser behind authentication.
        app, _ = build_app()

        with pytest.raises(InvalidSignatureError):
            await post(app, body=b"not json", signature="sha256=" + "0" * 64)


class TestTheDeliveryId:
    async def test_a_missing_delivery_header_is_refused(self) -> None:
        app, _ = build_app()
        body = json.dumps(delivery_body()).encode()

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
        async with httpx.AsyncClient(transport=transport, base_url="http://hook") as client:
            with pytest.raises(MalformedPayloadError):
                await client.post(
                    "/webhooks/github",
                    content=body,
                    headers={
                        EVENT_HEADER: "pull_request",
                        SIGNATURE_HEADER: compute_signature(body, SECRET),
                    },
                )

    async def test_an_overlong_delivery_id_is_refused_before_the_database(self) -> None:
        # The column is 64 characters. Refused here, not as a database error after the
        # signature has already been verified.
        app, database = build_app()

        with pytest.raises(MalformedPayloadError):
            await post(
                app,
                body=json.dumps(delivery_body()).encode(),
                delivery="d" * (MAX_DELIVERY_ID_LENGTH + 1),
            )

        assert database.transactions == 0


class TestTheEventFilter:
    @pytest.mark.parametrize("event", ["ping", "push", "issues", "installation"])
    async def test_another_event_is_acknowledged_and_dropped(self, event: str) -> None:
        # Answering GitHub's installation ping with an error would make a working
        # subscription look broken.
        app, database = build_app()

        response = await post(app, body=json.dumps(delivery_body()).encode(), event=event)

        assert response.status_code == 202
        assert response.json() == {"status": "ignored", "job_id": None, "skip_reason": None}
        assert database.transactions == 0

    async def test_a_missing_event_header_is_dropped(self) -> None:
        app, _ = build_app()

        response = await post(app, body=json.dumps(delivery_body()).encode(), event=None)

        assert response.json()["status"] == "ignored"


class TestTheActionFilter:
    @pytest.mark.parametrize("action", sorted(HANDLED_ACTIONS))
    async def test_a_handled_action_gets_past_the_filter(self, action: str) -> None:
        # It reaches the database, which this fake refuses -- which is the proof it was not
        # dropped by the filter.
        app, _ = build_app()
        body = json.dumps(delivery_body(action=action)).encode()

        with pytest.raises(AssertionError, match="never have reached the database"):
            await post(app, body=body)

    @pytest.mark.parametrize(
        "action", ["edited", "closed", "labeled", "converted_to_draft", "assigned"]
    )
    async def test_an_unhandled_action_is_acknowledged_and_dropped(self, action: str) -> None:
        app, database = build_app()
        body = json.dumps(delivery_body(action=action)).encode()

        response = await post(app, body=body)

        assert response.status_code == 202
        assert response.json()["status"] == "ignored"
        assert database.transactions == 0

    async def test_an_unhandled_action_is_dropped_before_validation(self) -> None:
        # The ordering property. GitHub's payload for an action we never act on may well
        # lack a field we require, and turning that into a 400 would be our bug, not theirs.
        app, _ = build_app()
        body = json.dumps({"action": "labeled", "label": {"name": "bug"}}).encode()

        response = await post(app, body=body)

        assert response.json()["status"] == "ignored"

    async def test_a_non_string_action_is_dropped(self) -> None:
        app, _ = build_app()
        body = json.dumps(delivery_body(action={"nested": "object"})).encode()

        assert (await post(app, body=body)).json()["status"] == "ignored"


class TestValidation:
    async def test_a_body_that_is_not_json_is_refused(self) -> None:
        app, _ = build_app()

        with pytest.raises(MalformedPayloadError, match="not valid JSON"):
            await post(app, body=b"{not json")

    @pytest.mark.parametrize("body", [b"[1, 2, 3]", b'"a string"', b"42", b"null"])
    async def test_a_body_that_is_not_an_object_is_refused(self, body: bytes) -> None:
        app, _ = build_app()

        with pytest.raises(MalformedPayloadError, match="not a JSON object"):
            await post(app, body=body)

    async def test_a_handled_action_with_a_broken_payload_is_refused(self) -> None:
        app, database = build_app()
        body = json.dumps({"action": "opened", "repository": {"id": 1}}).encode()

        with pytest.raises(MalformedPayloadError, match="expected shape"):
            await post(app, body=body)

        assert database.transactions == 0

    async def test_the_refusal_does_not_quote_the_payload(self) -> None:
        # The gate for this phase: the body is attacker-controlled and belongs in no log or
        # error message.
        app, _ = build_app()
        secret_marker = "do-not-echo-this-value"
        body = json.dumps({"action": "opened", "repository": {"full_name": secret_marker}}).encode()

        with pytest.raises(MalformedPayloadError) as caught:
            await post(app, body=body)

        rendered = str(caught.value) + json.dumps(caught.value.log_fields(), default=str)
        assert secret_marker not in rendered
