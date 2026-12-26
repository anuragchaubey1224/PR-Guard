"""Structured logging with correlation ids and redaction.

Boundary: logging configuration only. Emits JSON records carrying the delivery id and job
id so an asynchronous run can be followed end to end, and filters known secret values out
of every record.

Raw webhook bodies, authentication headers, environment values and full model prompts are
never logged.

`configure_logging` is explicit: importing this module configures nothing, because a worker
and an API process set up their own logging in their own startup path.
"""

import json
import logging
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import TextIO

from app.core.exceptions import ConfigurationError
from app.core.redaction import Redactor

request_id_var: ContextVar[str | None] = ContextVar("prguard_request_id", default=None)
delivery_id_var: ContextVar[str | None] = ContextVar("prguard_delivery_id", default=None)
job_id_var: ContextVar[str | None] = ContextVar("prguard_job_id", default=None)

_CONTEXT_VARS: dict[str, ContextVar[str | None]] = {
    "request_id": request_id_var,
    "delivery_id": delivery_id_var,
    "job_id": job_id_var,
}

# Collected from a throwaway record so the set tracks the standard library rather than a
# hand-maintained copy of it. `message` and `asctime` are added by formatting, and the
# logging module refuses them in `extra`.
_RESERVED_RECORD_KEYS: frozenset[str] = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", (), None))
) | {"message", "asctime", "taskName"}


def current_log_context() -> dict[str, str]:
    """The correlation ids bound in this execution context."""
    bound: dict[str, str] = {}
    for name, var in _CONTEXT_VARS.items():
        value = var.get()
        if value is not None:
            bound[name] = value
    return bound


@contextmanager
def log_context(
    *,
    request_id: str | None = None,
    delivery_id: str | None = None,
    job_id: str | None = None,
) -> Iterator[None]:
    """Bind correlation ids for the duration of the block.

    Context variables, so the ids follow an `await` and are copied into a worker thread --
    which matters because every blocking Docker and git call is driven off the event loop.
    Only the ids given are bound; the rest keep whatever an enclosing block set.
    """
    tokens: list[tuple[ContextVar[str | None], Token[str | None]]] = []
    for name, value in (
        ("request_id", request_id),
        ("delivery_id", delivery_id),
        ("job_id", job_id),
    ):
        if value is not None:
            var = _CONTEXT_VARS[name]
            tokens.append((var, var.set(value)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


class JsonFormatter(logging.Formatter):
    """Renders one log record as a single JSON object.

    Field precedence is deliberate: ambient correlation ids first, then the call's own
    `extra` fields, then the record's own identity. A caller can therefore override an
    inherited id, but cannot rewrite the level, logger, timestamp or message.
    """

    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, object] = dict(current_log_context())

        extras = {k: v for k, v in record.__dict__.items() if k not in _RESERVED_RECORD_KEYS}
        if extras:
            data.update(self._redactor.mapping(extras))

        data.update(
            {
                "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": self._redactor.text(record.getMessage()),
            }
        )

        if record.exc_info:
            data["exception"] = self._redactor.text(self.formatException(record.exc_info))
        if record.stack_info:
            data["stack"] = self._redactor.text(self.formatStack(record.stack_info))

        return json.dumps(data, default=str, ensure_ascii=False)


def configure_logging(
    level: str = "INFO",
    *,
    secrets: Iterable[str | None] = (),
    stream: TextIO | None = None,
) -> Redactor:
    """Install JSON logging on the root logger and return the redactor it uses.

    The redactor is returned rather than hidden so sandbox output capture and prompt
    building can reuse exactly the same registered secrets.

    Replaces existing handlers, so calling this twice -- a reload, or a test -- cannot
    double every line.
    """
    level_name = level.upper()
    if level_name not in logging.getLevelNamesMapping():
        raise ConfigurationError(
            f"unknown log level {level!r}",
            context={"allowed": sorted(logging.getLevelNamesMapping())},
        )

    redactor = Redactor(secrets)
    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.setFormatter(JsonFormatter(redactor))

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level_name)
    return redactor
