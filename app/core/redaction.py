"""Secret redaction, shared by every path that can leak one.

Boundary: pure string and mapping transformation. No logging configuration, no settings,
no I/O, so the three consumers that need it can share one implementation:

* structured logging (`app.core.logging`),
* sandbox output capture, where a repository's own `.env` or a printed key would otherwise
  reach the database, a prompt and finally a public pull-request comment,
* prompt building, as a last line of defence before text leaves for a model provider.

Two mechanisms, because either alone is insufficient. Redaction *by value* removes known
credentials wherever they appear, including inside a traceback. Redaction *by key* removes
values whose field name says they are sensitive, even when the value itself is unknown.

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
        """Replace every registered secret found anywhere in the string."""
        for secret in self._secrets:
            value = value.replace(secret, REDACTED)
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
