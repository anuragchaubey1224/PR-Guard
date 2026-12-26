"""Log records must be machine-readable, correlated, and free of credentials."""

import asyncio
import io
import json
import logging
from collections.abc import Iterator
from datetime import datetime

import pytest

from app.core.exceptions import ConfigurationError, SandboxTimeoutError
from app.core.logging import configure_logging, current_log_context, log_context
from app.core.redaction import REDACTED

pytestmark = pytest.mark.unit

SECRET = "ghp_thisisafakegithubtokenvalue"


@pytest.fixture(autouse=True)
def _restore_root_logger() -> Iterator[None]:
    """configure_logging owns the root logger, so give it back untouched."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        yield
    finally:
        root.handlers = handlers
        root.setLevel(level)


@pytest.fixture
def stream() -> io.StringIO:
    buffer = io.StringIO()
    configure_logging("INFO", secrets=[SECRET], stream=buffer)
    return buffer


def records(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line]


def one(stream: io.StringIO) -> dict[str, object]:
    emitted = records(stream)
    assert len(emitted) == 1, f"expected exactly one record, got {len(emitted)}"
    return emitted[0]


class TestRecordShape:
    def test_emits_one_json_object_per_record(self, stream: io.StringIO) -> None:
        logging.getLogger("prguard.test").info("job accepted")
        record = one(stream)
        assert record["level"] == "INFO"
        assert record["logger"] == "prguard.test"
        assert record["message"] == "job accepted"

    def test_timestamp_is_timezone_aware_iso8601(self, stream: io.StringIO) -> None:
        logging.getLogger("prguard.test").info("tick")
        parsed = datetime.fromisoformat(str(one(stream)["ts"]))
        assert parsed.tzinfo is not None

    def test_percent_style_message_is_rendered(self, stream: io.StringIO) -> None:
        logging.getLogger("prguard.test").info("job %s took %ds", "j1", 12)
        assert one(stream)["message"] == "job j1 took 12s"

    def test_extra_fields_are_flattened(self, stream: io.StringIO) -> None:
        logging.getLogger("prguard.test").info("done", extra={"exit_code": 0, "phase": "test"})
        record = one(stream)
        assert record["exit_code"] == 0
        assert record["phase"] == "test"

    def test_error_taxonomy_fields_pass_straight_through(self, stream: io.StringIO) -> None:
        error = SandboxTimeoutError("pytest exceeded its limit", job_id="j1")
        logging.getLogger("prguard.test").error("sandbox failed", extra=error.log_fields())
        record = one(stream)
        assert record["failure_class"] == "infra_failure"
        assert record["retryable"] is True
        assert record["error_message"] == "pytest exceeded its limit"
        assert record["message"] == "sandbox failed"

    def test_record_identity_cannot_be_overwritten(self, stream: io.StringIO) -> None:
        logging.getLogger("prguard.test").warning("real", extra={"level": "DEBUG", "ts": "nope"})
        record = one(stream)
        assert record["level"] == "WARNING"
        assert record["ts"] != "nope"


class TestCorrelation:
    def test_unbound_context_adds_nothing(self, stream: io.StringIO) -> None:
        logging.getLogger("prguard.test").info("no ids")
        assert "job_id" not in one(stream)

    def test_bound_ids_appear_on_every_record(self, stream: io.StringIO) -> None:
        with log_context(delivery_id="d1", job_id="j1"):
            logging.getLogger("prguard.test").info("first")
            logging.getLogger("prguard.test").info("second")
        assert [(r["delivery_id"], r["job_id"]) for r in records(stream)] == [
            ("d1", "j1"),
            ("d1", "j1"),
        ]

    def test_nesting_restores_the_outer_value(self) -> None:
        with log_context(job_id="outer"):
            with log_context(job_id="inner"):
                assert current_log_context()["job_id"] == "inner"
            assert current_log_context()["job_id"] == "outer"
        assert current_log_context() == {}

    def test_partial_binding_keeps_enclosing_ids(self) -> None:
        with log_context(delivery_id="d1", job_id="j1"), log_context(job_id="j2"):
            assert current_log_context() == {"delivery_id": "d1", "job_id": "j2"}

    def test_explicit_extra_overrides_the_ambient_id(self, stream: io.StringIO) -> None:
        with log_context(job_id="ambient"):
            logging.getLogger("prguard.test").info("specific", extra={"job_id": "explicit"})
        assert one(stream)["job_id"] == "explicit"

    async def test_ids_follow_work_moved_off_the_event_loop(self, stream: io.StringIO) -> None:
        # Every blocking Docker and git call runs in a thread, and must stay traceable.
        def blocking() -> None:
            logging.getLogger("prguard.test").info("from a worker thread")

        with log_context(job_id="j1"):
            await asyncio.to_thread(blocking)

        assert one(stream)["job_id"] == "j1"


class TestRedactionInLogs:
    def test_secret_in_a_message_is_removed(self, stream: io.StringIO) -> None:
        logging.getLogger("prguard.test").info("cloning with %s", SECRET)
        assert SECRET not in json.dumps(one(stream))

    def test_secret_in_a_traceback_is_removed(self, stream: io.StringIO) -> None:
        # The realistic leak: a library raises with the credential inside its message.
        try:
            raise RuntimeError(f"401 for token {SECRET}")
        except RuntimeError:
            logging.getLogger("prguard.test").exception("github call failed")

        record = one(stream)
        assert SECRET not in json.dumps(record)
        assert REDACTED in str(record["exception"])

    def test_sensitively_named_field_is_removed_even_if_unknown(self, stream: io.StringIO) -> None:
        logging.getLogger("prguard.test").info("auth", extra={"github_token": "unregistered"})
        assert one(stream)["github_token"] == REDACTED

    def test_token_metrics_survive(self, stream: io.StringIO) -> None:
        logging.getLogger("prguard.test").info("usage", extra={"prompt_tokens": 1234})
        assert one(stream)["prompt_tokens"] == 1234


class TestConfiguration:
    def test_reconfiguring_does_not_duplicate_records(self) -> None:
        buffer = io.StringIO()
        configure_logging("INFO", stream=buffer)
        configure_logging("INFO", stream=buffer)
        logging.getLogger("prguard.test").info("once")
        assert len(records(buffer)) == 1

    def test_level_is_applied(self) -> None:
        buffer = io.StringIO()
        configure_logging("WARNING", stream=buffer)
        logging.getLogger("prguard.test").info("suppressed")
        logging.getLogger("prguard.test").warning("kept")
        assert [r["message"] for r in records(buffer)] == ["kept"]

    def test_unknown_level_is_a_configuration_error(self) -> None:
        with pytest.raises(ConfigurationError):
            configure_logging("CHATTY", stream=io.StringIO())

    def test_returns_a_redactor_for_reuse(self) -> None:
        # Sandbox capture and prompt building reuse the same registered secrets.
        redactor = configure_logging("INFO", secrets=[SECRET], stream=io.StringIO())
        assert redactor.text(SECRET) == REDACTED
