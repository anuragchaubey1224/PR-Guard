"""Async external-model client.

Boundary: all model traffic, behind one provider-agnostic port so the provider is a
configuration change. Enforces a per-call timeout, retries only transient classes, returns
token accounting with every call, and raises a typed terminal error when a per-job or daily
budget is exhausted rather than silently truncating the work.

A provider outage is an infrastructure failure and must never be misread as a test failure.
"""

import dataclasses
import json
import logging
import re
import time
from typing import Any, Final

import anthropic

from app.agent import prompts
from app.core.config import Settings
from app.core.exceptions import (
    BudgetExhaustedError,
    ConfigurationError,
    LLMRateLimitedError,
    LLMUnavailableError,
    PolicyRejectionError,
)
from app.core.metrics import Metric, Stopwatch, count, observe
from app.core.ports import Completion, LLMGateway, TokenUsage

logger = logging.getLogger(__name__)

DEFAULT_MODEL: Final = "claude-opus-5-6"
"""Confirmed against the provider's current documentation at the start of this phase, as D2
requires, rather than recalled.

Two things that reading the docs settled and memory would have got wrong: thinking cannot be
switched off on this model (`{"type": "disabled"}` and a token budget are both rejected, so
`effort` is the only control, and its default here is `medium` rather than `high`), and a
forced `tool_choice` is rejected too, which is why structured output goes through
`output_config.format` instead of a tool the model is made to call.
"""

DEFAULT_EFFORT: Final = "medium"
"""The model's own default, set explicitly because it differs from the previous generation's.

Left at the provider's value rather than raised: effort is the first thing to tune against
measured results, and tuning it here before anything has been measured would be a guess
wearing a number.
"""

REFUSAL: Final = "refusal"
SCHEMA_ENFORCEMENT_FAILED: Final = "schema_enforcement_failed"
MAX_TOKENS: Final = "max_tokens"

RETRYABLE_STATUSES: Final = frozenset({408, 409, 429, 500, 502, 503, 504})

CONFIGURATION_ERRORS: Final = (
    anthropic.AuthenticationError,
    anthropic.PermissionDeniedError,
    anthropic.NotFoundError,
    anthropic.BadRequestError,
    anthropic.UnprocessableEntityError,
)
"""Failures that another attempt cannot fix.

A bad key stays bad; a request the provider will not accept stays unacceptable. Retrying
these spends the job's deadline learning nothing, and reporting them as infrastructure
trouble tells whoever reads the comment to look in the wrong place.
"""

TRANSPORT_ERRORS: Final = (
    anthropic.APITimeoutError,
    anthropic.APIConnectionError,
)


class ModelRefusedError(PolicyRejectionError):
    """The provider's safety classifier declined the request.

    Terminal and reported as itself. It is neither a failing test nor an outage, and calling
    it either would be a lie told to make a taxonomy tidy.
    """


class SchemaEnforcementError(LLMUnavailableError):
    """The provider could not make its output match the schema.

    Retryable, not terminal: the provider's guidance is to discard the reply and that a
    resend may succeed. Classed as infrastructure so the failure taxonomy does not blame the
    pull request for something the pull request did not do.
    """


@dataclasses.dataclass(slots=True)
class JobBudget:
    """What one job may still spend.

    Mutable and deliberately so: it is the running total, and a frozen copy per call would
    make the one thing it exists to track the one thing it could not do.
    """

    max_calls: int
    max_input_tokens: int
    max_output_tokens: int
    calls: int = 0
    usage: TokenUsage = dataclasses.field(default_factory=TokenUsage)

    @classmethod
    def from_settings(cls, settings: Settings) -> "JobBudget":
        return cls(
            max_calls=settings.llm_max_calls_per_job,
            max_input_tokens=settings.llm_max_input_tokens_per_job,
            max_output_tokens=settings.llm_max_output_tokens_per_job,
        )

    def check_before(self, role: str) -> None:
        """Refuse a call the budget cannot afford, before it is sent.

        Before, not after. A ceiling checked afterwards is a report of an overspend rather
        than a limit on one, and the whole point is that the spend does not happen.
        """
        if self.calls >= self.max_calls:
            count(Metric.LLM_BUDGET_EXHAUSTED, kind="calls", role=str(role))
            raise BudgetExhaustedError(
                "the per-job call budget is spent",
                context={"role": str(role), "calls": self.calls, "limit": self.max_calls},
            )
        if self.usage.input_tokens + self.usage.cache_read_tokens >= self.max_input_tokens:
            count(Metric.LLM_BUDGET_EXHAUSTED, kind="input_tokens", role=str(role))
            raise BudgetExhaustedError(
                "the per-job input token budget is spent",
                context={
                    "role": str(role),
                    "input_tokens": self.usage.input_tokens,
                    "limit": self.max_input_tokens,
                },
            )
        if self.usage.output_tokens >= self.max_output_tokens:
            raise BudgetExhaustedError(
                "the per-job output token budget is spent",
                context={
                    "role": str(role),
                    "output_tokens": self.usage.output_tokens,
                    "limit": self.max_output_tokens,
                },
            )

    def record(self, usage: TokenUsage) -> None:
        self.calls += 1
        self.usage = self.usage + usage

    def remaining_output_tokens(self) -> int:
        return max(0, self.max_output_tokens - self.usage.output_tokens)


class AnthropicClient:
    """The one adapter behind `LLMGateway`.

    Transport retries are the SDK's: it already backs off on the classes worth retrying and
    honours the provider's `retry-after`. A second retry loop here would multiply with that
    one -- four attempts of four attempts, each able to run the full per-call timeout -- and
    a job's deadline would be gone before the first useful answer. What this adds is the part
    the SDK cannot know: which failures are terminal for *this* system, and what a call costs
    against a budget.
    """

    def __init__(self, settings: Settings, budget: JobBudget) -> None:
        key = settings.llm_api_key
        if key is None:
            raise ConfigurationError("llm_api_key is not configured")

        self._settings = settings
        self._budget = budget
        self._model = settings.llm_model or DEFAULT_MODEL
        # `base_url` is passed only when configured, so an unset value keeps the SDK's own
        # default rather than this module having to know what that default is.
        endpoint: dict[str, Any] = {}
        if settings.llm_base_url is not None:
            endpoint["base_url"] = settings.llm_base_url
        self._client = anthropic.AsyncAnthropic(
            api_key=key.get_secret_value(),
            timeout=settings.llm_call_timeout_seconds,
            max_retries=settings.llm_max_attempts - 1,
            **endpoint,
        )

    async def aclose(self) -> None:
        await self._client.close()

    @property
    def model(self) -> str:
        return self._model

    @property
    def budget(self) -> JobBudget:
        return self._budget

    async def complete(
        self,
        *,
        role: str,
        system: str,
        user: str,
        max_output_tokens: int,
        schema: dict[str, object] | None = None,
    ) -> Completion:
        """Send one request. Raises rather than returning a half-answer."""
        self._budget.check_before(role)

        affordable = min(max_output_tokens, self._budget.remaining_output_tokens())
        if affordable <= 0:
            raise BudgetExhaustedError(
                "no output tokens remain for this job",
                context={"role": str(role), "limit": self._budget.max_output_tokens},
            )

        request: dict[str, Any] = {
            "model": self._model,
            "max_tokens": affordable,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }

        if self._settings.llm_supports_output_config:
            request["output_config"] = {"effort": self._settings.llm_effort}
            if schema is not None:
                # Structured output rather than a tool the model is forced to call: a
                # forced `tool_choice` is rejected outright by this model, and the schema
                # is what we actually want enforced.
                request["output_config"]["format"] = {
                    "type": "json_schema",
                    "schema": schema,
                }
        elif schema is not None:
            # The endpoint cannot hold the reply to a schema, so the schema is asked for
            # in words instead. Sent as part of the system prompt rather than the user
            # message, because the user message carries repository data behind fences and
            # an instruction belongs outside them.
            #
            # `effort` is dropped with the rest of `output_config`: it is one field, and
            # sending half of a structure an endpoint has not implemented is how a request
            # fails with an error about something else entirely.
            request["system"] = system + prompts.schema_instruction(schema)

        started = time.monotonic()
        message = await self._send(role, request)
        elapsed_ms = int((time.monotonic() - started) * 1000)

        usage = _usage_of(message)
        self._budget.record(usage)

        logger.info(
            "model call completed",
            extra={
                "role": str(role),
                "model": message.model,
                "stop_reason": message.stop_reason,
                "latency_ms": elapsed_ms,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "job_calls": self._budget.calls,
            },
        )

        _check_stop_reason(role, message)
        observe(Metric.LLM_TOKENS, usage.total, unit="tokens", role=str(role))
        return Completion(
            text=_text_of(message),
            usage=usage,
            stop_reason=str(message.stop_reason or ""),
            model=message.model,
            request_id=getattr(message, "_request_id", None),
        )

    async def _send(self, role: str, request: dict[str, Any]) -> Any:
        """Make the call and translate every provider failure into one of ours."""
        # Timed around the SDK call, which retries internally: what this measures is what the
        # caller waited, not what one HTTP request took. That is the number a deadline is
        # spent against.
        with Stopwatch(Metric.LLM_LATENCY, role=str(role)):
            return await self._send_once(role, request)

    async def _send_once(self, role: str, request: dict[str, Any]) -> Any:
        """The call itself. Split out so the timer wraps it without wrapping the handlers,
        each of which already names the role in the error it raises."""
        try:
            return await self._client.messages.create(**request)
        except anthropic.RateLimitError as error:
            raise LLMRateLimitedError(
                "the model provider is rate limiting us",
                context={"role": str(role)},
            ) from error
        except CONFIGURATION_ERRORS as error:
            # Reported as configuration rather than infrastructure, because that is where the
            # reader should look. The provider's own message is deliberately not forwarded:
            # it can quote the request, and the request contains the repository's code.
            raise ConfigurationError(
                "the model provider rejected the request",
                context={"role": str(role), "status": getattr(error, "status_code", None)},
            ) from error
        except TRANSPORT_ERRORS as error:
            raise LLMUnavailableError(
                "the model provider could not be reached",
                context={"role": str(role)},
            ) from error
        except anthropic.APIStatusError as error:
            if error.status_code in RETRYABLE_STATUSES:
                raise LLMUnavailableError(
                    "the model provider returned a transient error",
                    context={"role": str(role), "status": error.status_code},
                ) from error
            raise ConfigurationError(
                "the model provider refused the request",
                context={"role": str(role), "status": error.status_code},
            ) from error


def _usage_of(message: Any) -> TokenUsage:
    """Read the accounting off a reply, treating every field as optional.

    Read field by field with defaults rather than unpacked: the provider adds fields, and a
    reply with one more key than this code knows about is not a reason to fail a job.
    """
    usage = getattr(message, "usage", None)
    if usage is None:
        return TokenUsage()
    return TokenUsage(
        input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
        output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
        cache_read_tokens=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
        cache_write_tokens=int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
    )


def _text_of(message: Any) -> str:
    """Join the reply's text blocks, ignoring every other kind.

    A reply is a list of blocks, not a string: thinking blocks arrive alongside text on this
    model and reading `content[0].text` would either crash or return the wrong one.
    """
    parts = [
        block.text
        for block in getattr(message, "content", [])
        if getattr(block, "type", None) == "text"
    ]
    return "".join(parts)


def _check_stop_reason(role: str, message: Any) -> None:
    """Refuse to treat a reply that did not finish as one that did.

    Checked after the usage is recorded, because a refused or truncated call was still paid
    for, and a budget that only counted successes would not be a budget.
    """
    stop = str(getattr(message, "stop_reason", "") or "")

    if stop == REFUSAL:
        details = getattr(message, "stop_details", None)
        raise ModelRefusedError(
            "the model declined to answer",
            context={
                "role": str(role),
                "category": getattr(details, "category", None),
            },
        )

    if stop == SCHEMA_ENFORCEMENT_FAILED:
        # The provider could not make the output match the schema. Its own guidance is to
        # discard the reply and that a resend may succeed, so this is retryable rather than
        # terminal -- but it is the caller's one repair attempt, not a transport retry.
        raise SchemaEnforcementError(
            "the model could not produce output matching the schema",
            context={"role": str(role)},
        )


JSON_FENCE: Final = re.compile(r"```(?:json)?\s*(?P<body>.*?)```", re.DOTALL)

REPAIR_INSTRUCTION: Final = (
    "Your previous reply was not valid JSON matching the required schema. "
    "Reply with the JSON object alone: no prose before it, no prose after it, and no code "
    "fence. The error was: {error}"
)


class StructuredOutputError(PolicyRejectionError):
    """The model would not produce parseable output, twice.

    Terminal. Reported as itself rather than as a failing suite or an outage, because what
    happened is that the model could not do the task, and that is worth saying plainly.
    """


async def complete_json(
    client: LLMGateway,
    *,
    role: str,
    system: str,
    user: str,
    max_output_tokens: int,
    schema: dict[str, object],
) -> dict[str, Any]:
    """Ask for JSON, parse it strictly, and allow exactly one repair attempt.

    One, not a loop. A model that failed the schema twice is not converging, and each further
    attempt spends a budget the verification run needs; "it gave up after two tries" is an
    honest report, while a loop that eventually succeeds hides how much it cost.

    Strictly means no coercion: a reply that is not a JSON object fails, rather than being
    massaged into one. The whole value of a schema is that something downstream can rely on
    the shape without checking it again.
    """
    attempt_user = user
    last_error = ""

    for attempt in (1, 2):
        completion = await client.complete(
            role=role,
            system=system,
            user=attempt_user,
            max_output_tokens=max_output_tokens,
            schema=schema,
        )

        if completion.was_truncated:
            # Truncated output is not a parse failure to retry blindly: the reply ran out of
            # room, so asking again with the same ceiling produces the same stub.
            raise StructuredOutputError(
                "the model's reply hit the output ceiling before it finished",
                context={"role": str(role), "limit": max_output_tokens},
            )

        try:
            return _parse_object(completion.text)
        except ValueError as error:
            last_error = str(error)
            logger.warning(
                "model output did not parse",
                extra={"role": str(role), "attempt": attempt, "reason": last_error},
            )
            attempt_user = f"{user}\n\n{REPAIR_INSTRUCTION.format(error=last_error)}"

    raise StructuredOutputError(
        "the model did not produce parseable output in two attempts",
        context={"role": str(role), "reason": last_error},
    )


def _parse_object(text: str) -> dict[str, Any]:
    """Read a JSON object out of a reply, or raise `ValueError`.

    A fenced block is unwrapped first. Models fence JSON even when told not to, and refusing
    a reply that is correct inside a fence would spend a repair attempt on formatting rather
    than on content -- but nothing beyond the fence is forgiven, because every further
    allowance is a guess about what the model meant.
    """
    candidate = text.strip()
    fenced = JSON_FENCE.search(candidate)
    if fenced is not None:
        candidate = fenced.group("body").strip()

    if not candidate:
        raise ValueError("the reply was empty")

    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as error:
        raise ValueError(f"not valid JSON: {error.msg} at position {error.pos}") from error

    if not isinstance(parsed, dict):
        raise ValueError(f"expected a JSON object, got {type(parsed).__name__}")
    return parsed
