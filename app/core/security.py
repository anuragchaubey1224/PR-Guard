"""Webhook authentication.

Boundary: signature verification only, kept out of route logic. Computes HMAC-SHA256 over
the exact raw request body, accepts only the `sha256=<hex>` form, and compares in constant
time. Missing, malformed and mismatched signatures are all rejected without logging the
body.

Two properties this module exists to protect:

* The signature covers the bytes GitHub sent. A body that has been parsed and re-serialized
  is a different sequence of bytes -- a reordered key or one removed space is enough -- and
  verifying against it would mean verifying nothing. The caller must read the raw body
  before any parsing and pass it here unchanged.
* The comparison does not stop at the first differing byte. A comparison that returns early
  tells an attacker how much of a guessed signature was correct, which turns forgery from
  guessing a digest into guessing it one byte at a time.
"""

import hashlib
import hmac
import re
from typing import Final

from app.core.exceptions import ConfigurationError, InvalidSignatureError

SIGNATURE_HEADER: Final = "X-Hub-Signature-256"
"""The header GitHub signs with. Its value is a credential: never log it."""

SIGNATURE_PREFIX: Final = "sha256="

_HEX_DIGEST: Final = re.compile(r"\A[0-9a-f]{64}\Z")
"""A SHA-256 digest as GitHub renders it: 64 lowercase hex characters."""


def compute_signature(body: bytes, secret: str | None) -> str:
    """The value GitHub would send for this exact body, as `sha256=<hex>`.

    `secret` is optional in shape because the setting is: it is required outside local, so a
    development instance can be configured without one. A request still cannot be verified
    without it, so that case is refused here rather than treated as a signature mismatch.
    """
    if not secret:
        # Not an authentication failure: with no secret every signature is forgeable by
        # anyone who can guess the body, so this is a fault in PRGuard, and it fails closed.
        raise ConfigurationError("no webhook secret is configured; signatures cannot be verified")
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"{SIGNATURE_PREFIX}{digest}"


def verify_signature(body: bytes, signature_header: str | None, secret: str | None) -> None:
    """Accept the body, or raise.

    Raising rather than returning a boolean, because a returned `False` can be ignored by a
    caller and an unverified webhook must not be able to proceed by omission.

    The expected signature is computed first, so a deployment that cannot verify anything
    says so instead of reporting every arriving request as a bad one. Judging the request
    before admitting our own fault would turn one misconfiguration into a flood of
    authentication failures.

    The shape of the header is then checked before the digests are compared. Nothing about
    the expected length or alphabet is secret, so rejecting a malformed header early leaks
    nothing, and it keeps a header that is not ASCII from reaching `compare_digest`, which
    raises `TypeError` on one.
    """
    expected = compute_signature(body, secret)

    if not signature_header:
        raise InvalidSignatureError("the signature header is missing")

    prefix, _, digest = signature_header.partition("=")
    if f"{prefix}=" != SIGNATURE_PREFIX or not _HEX_DIGEST.match(digest):
        raise InvalidSignatureError("the signature header is malformed")

    if not hmac.compare_digest(expected, signature_header):
        # Deliberately says nothing more. The caller gets "rejected"; which byte differed,
        # what was expected and what the body contained are not the sender's business.
        raise InvalidSignatureError("the signature does not match the body")
