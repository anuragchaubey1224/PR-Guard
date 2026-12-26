"""Secret redaction, shared by every path that can leak one.

Boundary: pure string and mapping transformation. No logging configuration, no settings,
no I/O, so the three consumers that need it can share one implementation:

* structured logging (`app.core.logging`),
* sandbox output capture, where a repository's own `.env` or a printed key would otherwise
  reach the database, a prompt and finally a public pull-request comment,
* prompt building, as a last line of defence before text leaves for a model provider.

Three mechanisms, because no one of them is sufficient. Redaction *by value* removes known
credentials wherever they appear, including inside a traceback. Redaction *by key* removes
values whose field name says they are sensitive, even when the value itself is unknown.
Redaction *by shape* removes strings that are recognisably credentials but belong to someone
else -- a key a repository prints from its own `.env` was never registered here and never
arrives under a field name we chose, so without it the first two see an ordinary string.

Redaction is a safety net, not a licence: the rule remains that credentials are not passed
to places that log.
"""

import re
from collections.abc import Iterable, Mapping

REDACTED = "***redacted***"
"""Replacement marker. Deliberately conspicuous so a reader can see something was removed."""

MIN_REDACTABLE_LENGTH = 8
"""Values shorter than this are ignored.

A three-character "secret" would match ordinary prose and destroy the usefulness of every
log line it touched. Such a value is not a credential worth protecting; configuration
validation is the place to reject one.
"""

DEFAULT_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "body",
        "cookie",
        "credential",
        "credentials",
        "key",
        "passwd",
        "password",
        "payload",
        "private_key",
        "secret",
        "signature",
        "token",
        "x_hub_signature_256",
    }
)
"""Field names whose values never belong in a log record.

`body` and `payload` are included because a raw webhook payload is never something PRGuard
intends to log, and `x_hub_signature_256` is spelled out because normalising it does not
end in `signature`.
"""

_NON_ALNUM = re.compile(r"[^a-z0-9]+")

SECRET_SHAPES: tuple[re.Pattern[str], ...] = (
    # A whole private key block, not just its header: redacting the header alone leaves the
    # key itself in the log, which is the opposite of the point.
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    # GitHub's own prefixes, which exist precisely so that a leaked token can be recognised.
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,255}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,255}"),
    # Model providers, which is what a repository's test suite is most likely to print.
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9]{32,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # An `Authorization` header's value. The exception to the rule below: the token itself is
    # an opaque string and would never be matched on its own, but a string that follows
    # `Authorization: Bearer` is a credential by construction -- no other thing appears
    # there. A test suite that prints a failing request's headers leaks one this way, and
    # that is a common enough way to debug an API client that it is worth the pattern.
    # No capture group: `sub` replaces the whole match, so the header name goes too. That is
    # the right trade -- a line reading `[REDACTED]` is unambiguous, and keeping the name
    # would need a variable-length lookbehind that `re` does not support.
    re.compile(r"(?i)\bauthorization\s*:\s*(?:bearer|token|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    # A JSON Web Token: three base64url segments. Anchored on the `eyJ` that a base64-encoded
    # `{"` always produces, so it does not match base64 in general.
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)
"""Shapes that are credentials whoever owns them.

Every one is anchored on a prefix its issuer chose to make leaks recognisable, or on a
structure that is not plausibly anything else. Nothing here matches "a long opaque string":
a 40-character hex digest is a commit SHA, PRGuard logs those deliberately, and a redactor
that removed them would make every log line useless to the person reading it.

False negatives are the accepted cost. This is a safety net under the rule that credentials
are not passed to places that log, not a replacement for it.
"""


class Redactor:
    """Removes known secret values and sensitively-named fields from text and mappings."""

    def __init__(
        self,
        secrets: Iterable[str | None] = (),
        *,
        sensitive_keys: Iterable[str] = DEFAULT_SENSITIVE_KEYS,
    ) -> None:
        self._secrets: list[str] = []
        self._keys = frozenset(self._normalise(k) for k in sensitive_keys)
        for secret in secrets:
            self.add_secret(secret)

    @staticmethod
    def _normalise(key: str) -> str:
        return _NON_ALNUM.sub("_", key.lower()).strip("_")

    def add_secret(self, value: str | None) -> None:
        """Register a literal credential. Short, empty and duplicate values are ignored."""
        if value is None or len(value) < MIN_REDACTABLE_LENGTH or value in self._secrets:
            return
        self._secrets.append(value)
        # Longest first, so an overlapping secret cannot leave a fragment behind.
        self._secrets.sort(key=len, reverse=True)

    def is_sensitive_key(self, key: str) -> bool:
        """Whether a field name declares its value sensitive.

        Matches the whole normalised name or a trailing `_<word>` segment, so `github_token`
        is sensitive while `prompt_tokens` -- a metric PRGuard must keep -- is not.
        """
        normalised = self._normalise(key)
        if normalised in self._keys:
            return True
        return any(normalised.endswith(f"_{word}") for word in self._keys)

    def text(self, value: str) -> str:
        """Replace every registered secret and every recognisable credential shape.

        Registered values first, because they are certain; shapes afterwards, over whatever is
        left. A value that matched both ends up redacted once either way.
        """
        for secret in self._secrets:
            value = value.replace(secret, REDACTED)
        for shape in SECRET_SHAPES:
            value = shape.sub(REDACTED, value)
        return value

    def mapping(self, data: Mapping[str, object]) -> dict[str, object]:
        """Redact a structured record, recursing into nested mappings and sequences."""
        return {key: self._field(key, value) for key, value in data.items()}

    def _field(self, key: str, value: object) -> object:
        if self.is_sensitive_key(key):
            return REDACTED
        return self.scrub(value)

    def scrub(self, value: object) -> object:
        """Redact a value of unknown shape by its content alone."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, Mapping):
            return self.mapping({str(k): v for k, v in value.items()})
        if isinstance(value, list | tuple | set | frozenset):
            return [self.scrub(item) for item in value]
        return value
