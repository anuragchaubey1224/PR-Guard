"""What the client does with every answer a provider can give.

No network and no key: the provider SDK's own exception classes are raised by a fake
transport, which is the only honest way to test the mapping -- the question is not whether a
rate limit happens but what this system calls it when it does.

The phase gate is `TestTheSuiteNeedsNoCredentials`.
"""

import os
import re
from typing import Any, Final

import anthropic
import httpx2
import pytest
from pydantic import ValidationError

from app.agent import llm_client
from app.agent.llm_client import (
    DEFAULT_MODEL,
    AnthropicClient,
    JobBudget,
    ModelRefusedError,
    SchemaEnforcementError,
    StructuredOutputError,
    complete_json,
)
from app.core.config import Settings
from app.core.enums import AgentRole
from app.core.exceptions import (
    BudgetExhaustedError,
    ConfigurationError,
    InfrastructureError,
    LLMRateLimitedError,
    LLMUnavailableError,
    PolicyRejectionError,
)
from app.core.ports import Completion, LLMGateway, TokenUsage

pytestmark = pytest.mark.unit

REQUEST: Final = httpx2.Request("POST", "https://api.example.invalid/v1/messages")


def status_error(kind: type[anthropic.APIStatusError], status: int, message: str) -> Exception:
    """Build a real SDK exception, through its real constructor.

    Not `__new__`: an exception constructed past its own `__init__` has whatever attributes
    the test remembered to set, which means the test checks the test's idea of the class
    rather than the class. These carry a real response and a real `.message`, so a mapping
    that read a field the SDK renamed would fail here.
    """
    return kind(message, response=httpx2.Response(status, request=REQUEST), body=None)


SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"verdict": {"type": "string"}},
    "required": ["verdict"],
    "additionalProperties": False,
}


class FakeUsage:
    def __init__(self, **fields: int) -> None:
        for name, value in fields.items():
            setattr(self, name, value)


class FakeBlock:
    def __init__(self, kind: str, text: str = "") -> None:
        self.type = kind
        self.text = text


class FakeMessage:
    """What the SDK hands back, with the fields this code reads.

    Built by hand rather than constructed through the SDK's models: the point is to answer
    "what if a field is missing, or a block is of a kind we do not handle", and a validated
    model cannot be put into those states.
    """

    def __init__(
        self,
        *,
        text: str = "ok",
        stop_reason: str = "end_turn",
        usage: Any = None,
        model: str = DEFAULT_MODEL,
        blocks: list[Any] | None = None,
        stop_details: Any = None,
    ) -> None:
        self.content = blocks if blocks is not None else [FakeBlock("text", text)]
        self.stop_reason = stop_reason
        self.model = model
        self.usage = usage if usage is not None else FakeUsage(input_tokens=10, output_tokens=5)
        self.stop_details = stop_details
        self._request_id = "req_fake"


class FakeMessages:
    def __init__(self, answers: list[Any]) -> None:
        self._answers = answers
        self.requests: list[dict[str, Any]] = []

    async def create(self, **request: Any) -> Any:
        self.requests.append(request)
        answer = self._answers[min(len(self.requests) - 1, len(self._answers) - 1)]
        if isinstance(answer, BaseException):
            raise answer
        return answer


class FakeTransport:
    def __init__(self, answers: list[Any]) -> None:
        self.messages = FakeMessages(answers)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {"llm_api_key": "sk-ant-test"}
    base.update(overrides)
    return Settings(_env_file=None, **base)


def client_with(answers: list[Any], **overrides: Any) -> tuple[AnthropicClient, FakeTransport]:
    config = settings(**overrides)
    client = AnthropicClient(config, JobBudget.from_settings(config))
    transport = FakeTransport(answers)
    client._client = transport  # type: ignore[assignment]
    return client, transport


class TestTheRequestItSends:
    async def test_the_model_comes_from_configuration_when_set(self) -> None:
        client, transport = client_with([FakeMessage()], llm_model="claude-sonnet-5-6")

        await client.complete(role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100)

        assert transport.messages.requests[0]["model"] == "claude-sonnet-5-6"

    async def test_otherwise_it_is_the_documented_default(self) -> None:
        client, transport = client_with([FakeMessage()])

        await client.complete(role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100)

        assert transport.messages.requests[0]["model"] == DEFAULT_MODEL

    async def test_effort_is_always_stated(self) -> None:
        """Explicitly, because this model's default differs from the previous generation's.

        An omitted `effort` is not "no setting"; it is whichever setting the provider changes
        it to next.
        """
        client, transport = client_with([FakeMessage()], llm_effort="high")

        await client.complete(role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100)

        assert transport.messages.requests[0]["output_config"]["effort"] == "high"

    async def test_no_thinking_budget_is_sent(self) -> None:
        # Both `thinking: disabled` and a token budget are rejected outright by this model,
        # and sending either would turn every call into a 400.
        client, transport = client_with([FakeMessage()])

        await client.complete(role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100)

        request = transport.messages.requests[0]
        assert "thinking" not in request
        assert "budget_tokens" not in str(request)

    async def test_a_schema_goes_through_structured_output(self) -> None:
        # Not through a tool the model is forced to call: a forced `tool_choice` is rejected
        # by this model, and the schema is what we want enforced anyway.
        client, transport = client_with([FakeMessage(text='{"verdict": "ok"}')])

        await client.complete(
            role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100, schema=SCHEMA
        )

        request = transport.messages.requests[0]
        assert request["output_config"]["format"]["schema"] == SCHEMA
        assert "tool_choice" not in request

    async def test_the_output_ceiling_never_exceeds_what_the_budget_allows(self) -> None:
        client, transport = client_with([FakeMessage()], llm_max_output_tokens_per_job=50)

        await client.complete(role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=5000)

        assert transport.messages.requests[0]["max_tokens"] == 50


class TestReadingTheReply:
    async def test_usage_is_recorded_from_every_field(self) -> None:
        usage = FakeUsage(
            input_tokens=100,
            output_tokens=20,
            cache_read_input_tokens=400,
            cache_creation_input_tokens=7,
        )
        client, _ = client_with([FakeMessage(usage=usage)])

        completion = await client.complete(
            role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
        )

        assert completion.usage == TokenUsage(
            input_tokens=100, output_tokens=20, cache_read_tokens=400, cache_write_tokens=7
        )

    async def test_a_missing_usage_field_is_not_a_failure(self) -> None:
        """The provider adds fields, and a reply with one key more or fewer than this code
        expects is not a reason to fail a job."""
        client, _ = client_with([FakeMessage(usage=FakeUsage(input_tokens=3))])

        completion = await client.complete(
            role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
        )

        assert completion.usage.input_tokens == 3
        assert completion.usage.output_tokens == 0

    async def test_text_is_joined_across_blocks(self) -> None:
        client, _ = client_with(
            [FakeMessage(blocks=[FakeBlock("text", "one "), FakeBlock("text", "two")])]
        )

        completion = await client.complete(
            role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
        )

        assert completion.text == "one two"

    async def test_blocks_that_are_not_text_are_skipped(self) -> None:
        """A reply is a list of blocks, not a string.

        Thinking blocks arrive alongside text on this model, and reading `content[0].text`
        would return the wrong one or crash.
        """
        client, _ = client_with(
            [FakeMessage(blocks=[FakeBlock("thinking"), FakeBlock("text", "the answer")])]
        )

        completion = await client.complete(
            role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
        )

        assert completion.text == "the answer"

    async def test_a_truncated_reply_says_so(self) -> None:
        client, _ = client_with([FakeMessage(stop_reason="max_tokens")])

        completion = await client.complete(
            role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
        )

        assert completion.was_truncated is True


class TestHowProviderFailuresAreClassified:
    async def test_a_rate_limit_is_retryable(self) -> None:
        client, _ = client_with([status_error(anthropic.RateLimitError, 429, "slow down")])

        with pytest.raises(LLMRateLimitedError) as caught:
            await client.complete(
                role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
            )

        assert isinstance(caught.value, InfrastructureError)

    @pytest.mark.parametrize(
        "kind",
        [
            anthropic.AuthenticationError,
            anthropic.PermissionDeniedError,
            anthropic.NotFoundError,
            anthropic.BadRequestError,
        ],
    )
    async def test_a_rejected_request_is_terminal(
        self, kind: type[anthropic.APIStatusError]
    ) -> None:
        """A bad key stays bad; a request the provider will not accept stays unacceptable.

        Retrying these spends the job's deadline learning nothing, and reporting them as
        infrastructure trouble sends whoever reads the comment to look in the wrong place.
        """
        client, _ = client_with([status_error(kind, 401, "nope")])

        with pytest.raises(ConfigurationError):
            await client.complete(
                role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
            )

    @pytest.mark.parametrize(
        "error",
        [
            anthropic.APITimeoutError(request=REQUEST),
            anthropic.APIConnectionError(request=REQUEST),
        ],
    )
    async def test_a_transport_failure_is_retryable(self, error: Exception) -> None:
        client, _ = client_with([error])

        with pytest.raises(LLMUnavailableError):
            await client.complete(
                role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
            )

    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    async def test_a_server_error_is_retryable(self, status: int) -> None:
        client, _ = client_with([status_error(anthropic.APIStatusError, status, "oops")])

        with pytest.raises(LLMUnavailableError):
            await client.complete(
                role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
            )

    async def test_an_unrecognised_client_error_is_terminal(self) -> None:
        client, _ = client_with([status_error(anthropic.APIStatusError, 418, "teapot")])

        with pytest.raises(ConfigurationError):
            await client.complete(
                role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
            )

    async def test_the_providers_own_message_is_not_forwarded(self) -> None:
        """Because it can quote the request, and the request contains the repository's code.

        An error that echoed the prompt back would carry source into a log and from there
        into a published comment.
        """
        client, _ = client_with(
            [
                status_error(
                    anthropic.BadRequestError,
                    400,
                    "invalid request: system prompt contained SECRET_FROM_THE_REPO",
                )
            ]
        )

        with pytest.raises(ConfigurationError) as caught:
            await client.complete(
                role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
            )

        assert "SECRET_FROM_THE_REPO" not in str(caught.value)
        assert "SECRET_FROM_THE_REPO" not in str(caught.value.context)


class TestAModelThatWillNotAnswer:
    async def test_a_refusal_is_reported_as_itself(self) -> None:
        """Not as a failing suite and not as an outage.

        It is neither, and calling it either would be a lie told to make a taxonomy tidy.
        """
        details = type("D", (), {"category": "cyber", "explanation": "no"})()
        client, _ = client_with([FakeMessage(stop_reason="refusal", stop_details=details)])

        with pytest.raises(ModelRefusedError) as caught:
            await client.complete(
                role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
            )

        assert isinstance(caught.value, PolicyRejectionError)
        assert caught.value.context["category"] == "cyber"

    async def test_a_refusal_without_details_still_raises(self) -> None:
        # `stop_details` is populated only for a refusal, so reading it unguarded elsewhere
        # would crash -- and reading it here must tolerate its absence.
        client, _ = client_with([FakeMessage(stop_reason="refusal", stop_details=None)])

        with pytest.raises(ModelRefusedError):
            await client.complete(
                role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
            )

    async def test_a_schema_the_provider_could_not_enforce_is_retryable(self) -> None:
        client, _ = client_with([FakeMessage(stop_reason="schema_enforcement_failed")])

        with pytest.raises(SchemaEnforcementError) as caught:
            await client.complete(
                role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100, schema=SCHEMA
            )

        assert isinstance(caught.value, InfrastructureError)

    async def test_a_refused_call_is_still_charged_to_the_budget(self) -> None:
        """Because it was still paid for.

        A budget that counted only successes would let a run of refusals spend without limit.
        """
        client, _ = client_with([FakeMessage(stop_reason="refusal")])

        with pytest.raises(ModelRefusedError):
            await client.complete(
                role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100
            )

        assert client.budget.calls == 1
        assert client.budget.usage.output_tokens == 5


class TestTheJobBudget:
    def test_a_fresh_budget_allows_a_call(self) -> None:
        budget = JobBudget.from_settings(settings())

        budget.check_before(AgentRole.ANALYZER)

    def test_the_call_ceiling_stops_the_next_call(self) -> None:
        budget = JobBudget(max_calls=2, max_input_tokens=1000, max_output_tokens=1000)
        budget.record(TokenUsage(input_tokens=1, output_tokens=1))
        budget.record(TokenUsage(input_tokens=1, output_tokens=1))

        with pytest.raises(BudgetExhaustedError) as caught:
            budget.check_before(AgentRole.ANALYZER)

        assert caught.value.context["limit"] == 2

    def test_the_input_ceiling_counts_cached_reads(self) -> None:
        """Cached input is cheaper, not free.

        A ceiling that ignored it would let a long cached prefix run unbounded, which is
        exactly the shape of a loop that re-sends a whole repository each turn.
        """
        budget = JobBudget(max_calls=99, max_input_tokens=100, max_output_tokens=1000)
        budget.record(TokenUsage(input_tokens=10, cache_read_tokens=95))

        with pytest.raises(BudgetExhaustedError):
            budget.check_before(AgentRole.ANALYZER)

    def test_the_output_ceiling_stops_the_next_call(self) -> None:
        budget = JobBudget(max_calls=99, max_input_tokens=1000, max_output_tokens=30)
        budget.record(TokenUsage(output_tokens=30))

        with pytest.raises(BudgetExhaustedError):
            budget.check_before(AgentRole.ANALYZER)

    async def test_the_breach_happens_before_the_call_is_sent(self) -> None:
        """Before, not after.

        A ceiling checked afterwards reports an overspend rather than preventing one, and
        preventing it is the entire purpose.
        """
        client, transport = client_with([FakeMessage()], llm_max_calls_per_job=1)
        await client.complete(role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=10)

        with pytest.raises(BudgetExhaustedError):
            await client.complete(
                role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=10
            )

        assert len(transport.messages.requests) == 1

    async def test_a_job_with_no_output_tokens_left_sends_nothing(self) -> None:
        client, transport = client_with([FakeMessage()], llm_max_output_tokens_per_job=5)
        await client.complete(role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=5)

        with pytest.raises(BudgetExhaustedError):
            await client.complete(
                role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=5
            )

        assert len(transport.messages.requests) == 1

    def test_a_breach_is_terminal_not_retryable(self) -> None:
        # Retrying a spent budget spends more of the deadline arriving at the same answer.
        assert issubclass(BudgetExhaustedError, PolicyRejectionError)


class TestStructuredOutput:
    async def test_a_valid_object_is_returned(self) -> None:
        client, _ = client_with([FakeMessage(text='{"verdict": "looks fine"}')])

        result = await complete_json(
            client,
            role=AgentRole.CODE_REVIEWER,
            system="s",
            user="u",
            max_output_tokens=100,
            schema=SCHEMA,
        )

        assert result == {"verdict": "looks fine"}

    async def test_a_fenced_object_is_unwrapped(self) -> None:
        """Models fence JSON even when told not to.

        Refusing a reply that is correct inside a fence would spend the one repair attempt on
        formatting rather than on content.
        """
        client, _ = client_with([FakeMessage(text='```json\n{"verdict": "ok"}\n```')])

        result = await complete_json(
            client,
            role=AgentRole.CODE_REVIEWER,
            system="s",
            user="u",
            max_output_tokens=100,
            schema=SCHEMA,
        )

        assert result == {"verdict": "ok"}

    async def test_a_bad_reply_gets_exactly_one_repair_attempt(self) -> None:
        client, transport = client_with(
            [FakeMessage(text="not json at all"), FakeMessage(text='{"verdict": "ok"}')]
        )

        result = await complete_json(
            client,
            role=AgentRole.CODE_REVIEWER,
            system="s",
            user="u",
            max_output_tokens=100,
            schema=SCHEMA,
        )

        assert result == {"verdict": "ok"}
        assert len(transport.messages.requests) == 2
        assert "not valid JSON" in transport.messages.requests[1]["messages"][0]["content"]

    async def test_two_failures_give_up(self) -> None:
        """One repair, not a loop.

        A model that failed twice is not converging, and each further attempt spends a budget
        the verification run needs. "It gave up after two tries" is an honest report; a loop
        that eventually succeeds hides what it cost.
        """
        client, transport = client_with([FakeMessage(text="still not json")])

        with pytest.raises(StructuredOutputError):
            await complete_json(
                client,
                role=AgentRole.CODE_REVIEWER,
                system="s",
                user="u",
                max_output_tokens=100,
                schema=SCHEMA,
            )

        assert len(transport.messages.requests) == 2

    @pytest.mark.parametrize(
        "reply", ["[1, 2, 3]", '"a string"', "42", "null", "", "   ", "{not: json}"]
    )
    async def test_anything_that_is_not_an_object_is_refused(self, reply: str) -> None:
        # Strictly, with no coercion. The value of a schema is that something downstream can
        # rely on the shape without checking it again.
        client, _ = client_with([FakeMessage(text=reply)])

        with pytest.raises(StructuredOutputError):
            await complete_json(
                client,
                role=AgentRole.CODE_REVIEWER,
                system="s",
                user="u",
                max_output_tokens=100,
                schema=SCHEMA,
            )

    async def test_a_truncated_reply_is_not_retried(self) -> None:
        """Asking again with the same ceiling produces the same stub.

        A truncated reply is not a parse failure to retry blindly: the reply ran out of room.
        """
        client, transport = client_with(
            [FakeMessage(text='{"verdict": "ok', stop_reason="max_tokens")]
        )

        with pytest.raises(StructuredOutputError) as caught:
            await complete_json(
                client,
                role=AgentRole.CODE_REVIEWER,
                system="s",
                user="u",
                max_output_tokens=100,
                schema=SCHEMA,
            )

        assert "ceiling" in str(caught.value)
        assert len(transport.messages.requests) == 1

    async def test_the_repair_attempt_is_charged_to_the_budget(self) -> None:
        client, _ = client_with([FakeMessage(text="nope")])

        with pytest.raises(StructuredOutputError):
            await complete_json(
                client,
                role=AgentRole.CODE_REVIEWER,
                system="s",
                user="u",
                max_output_tokens=100,
                schema=SCHEMA,
            )

        assert client.budget.calls == 2


class TestTheSuiteNeedsNoCredentials:
    """The phase gate: every test above ran without an API key present."""

    def test_no_provider_key_is_in_the_environment(self) -> None:
        # If one were, a test that accidentally built a real client would quietly reach the
        # network, and the suite would pass on this machine and fail in CI.
        assert "ANTHROPIC_API_KEY" not in os.environ

    def test_constructing_a_client_without_a_key_is_a_configuration_error(self) -> None:
        config = Settings(_env_file=None)

        with pytest.raises(ConfigurationError):
            AnthropicClient(config, JobBudget.from_settings(config))

    def test_the_client_satisfies_the_port(self) -> None:
        # Structurally, so that the graph can depend on `LLMGateway` and never on this class.
        assert isinstance(AnthropicClient, type)
        assert hasattr(AnthropicClient, "complete")

    def test_a_fake_satisfies_the_port_too(self) -> None:
        class FakeLLM:
            async def complete(
                self,
                *,
                role: str,
                system: str,
                user: str,
                max_output_tokens: int,
                schema: dict[str, object] | None = None,
            ) -> Completion:
                return Completion(
                    text="{}", usage=TokenUsage(), stop_reason="end_turn", model="fake"
                )

        assert isinstance(FakeLLM(), LLMGateway)

    def test_the_default_model_is_a_current_identifier(self) -> None:
        """Confirmed against the provider's documentation at the start of this phase, as D2
        requires, rather than recalled.

        The shape matters: an identifier with a date suffix appended -- the form a model is
        most likely to remember -- is not accepted.
        """
        assert DEFAULT_MODEL == "claude-opus-5-6"
        # No date suffix. The dated form is the one a model is most likely to recall, and
        # the provider does not accept it.
        assert not re.search(r"-\d{8}$", DEFAULT_MODEL)
        assert llm_client.DEFAULT_MODEL == DEFAULT_MODEL


class TestPointingAtSomethingOtherThanAnthropic:
    """The port is only provider-agnostic if the endpoint is a setting.

    Any gateway that speaks the Anthropic Messages API can serve this system,
    but the newest fields are not uniformly implemented. `output_config` carries
    the effort level and the JSON schema the reply is held to, and a gateway
    that has not implemented it either ignores the field -- so the reply is
    prose and every parse fails -- or rejects the request outright.
    """

    def test_the_base_url_is_left_to_the_sdk_when_unset(self) -> None:
        config = settings()
        client = AnthropicClient(config, JobBudget.from_settings(config))

        assert config.llm_base_url is None
        assert client._client.base_url is not None, "the SDK should supply its own default"

    def test_a_configured_base_url_is_used(self) -> None:
        config = settings(
            llm_base_url="https://openrouter.ai/api", llm_model="anthropic/claude-haiku-4.5"
        )
        client = AnthropicClient(config, JobBudget.from_settings(config))

        assert "openrouter.ai" in str(client._client.base_url)

    def test_a_custom_endpoint_must_name_its_model(self) -> None:
        """The built-in default is an Anthropic id and 404s anywhere else."""
        with pytest.raises(ValidationError, match="llm_model must be set"):
            settings(llm_base_url="https://openrouter.ai/api")

    async def test_output_config_is_dropped_whole_when_unsupported(self) -> None:
        """Half a structure the endpoint does not implement is worse than none."""
        client, transport = client_with(
            [FakeMessage()],
            llm_supports_output_config=False,
            llm_base_url="https://openrouter.ai/api",
            llm_model="anthropic/claude-haiku-4.5",
        )

        await client.complete(role=AgentRole.ANALYZER, system="s", user="u", max_output_tokens=100)

        assert "output_config" not in transport.messages.requests[0]

    async def test_the_schema_moves_into_the_prompt_when_unsupported(self) -> None:
        schema: dict[str, object] = {
            "type": "object",
            "properties": {"verdict": {"type": "string"}},
        }
        client, transport = client_with(
            [FakeMessage(text='{"verdict": "ok"}')],
            llm_supports_output_config=False,
            llm_base_url="https://openrouter.ai/api",
            llm_model="anthropic/claude-haiku-4.5",
        )

        await client.complete(
            role=AgentRole.ANALYZER,
            system="be careful",
            user="u",
            max_output_tokens=100,
            schema=schema,
        )

        sent = transport.messages.requests[0]["system"]
        assert sent.startswith("be careful"), "the original prompt must survive"
        assert "one JSON object and nothing else" in sent
        assert '"verdict"' in sent, "the schema itself has to be in there"

    async def test_the_prompt_is_untouched_when_the_schema_is_enforced(self) -> None:
        """The Anthropic path must not pay for the fallback's existence."""
        schema: dict[str, object] = {
            "type": "object",
            "properties": {"verdict": {"type": "string"}},
        }
        client, transport = client_with([FakeMessage(text='{"verdict": "ok"}')])

        await client.complete(
            role=AgentRole.ANALYZER,
            system="be careful",
            user="u",
            max_output_tokens=100,
            schema=schema,
        )

        request = transport.messages.requests[0]
        assert request["system"] == "be careful"
        assert request["output_config"]["format"]["schema"] == schema
