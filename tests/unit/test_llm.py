"""The provider interface, the fake, and structured output with its one repair attempt."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, Field

from nettrace.llm.base import (
    Effort,
    LLMError,
    LLMErrorKind,
    LLMRequest,
    TokenUsage,
)
from nettrace.llm.fake import (
    FAKE_MODEL,
    MALFORMED_REPLY,
    FakeBehaviour,
    FakeLLM,
    invalid_request,
    overloaded,
    rate_limited,
)
from nettrace.llm.structured_output import (
    MAX_REPAIR_ATTEMPTS,
    StructuredOutputError,
    complete_structured,
    extract_json,
)


class Finding(BaseModel):
    """A minimal agent reply shape, standing in for a real one."""

    summary: str
    confidence: float = Field(ge=0.0, le=1.0)
    entities: list[str] = Field(default_factory=list)


VALID = '{"summary": "cell is locked", "confidence": 0.9, "entities": ["cell:BLR-0142"]}'


def _request(**overrides: object) -> LLMRequest:
    defaults: dict[str, object] = {
        "system": "You are an alarm analyst.",
        "prompt": "Investigate cell:BLR-0142.",
        "agent": "alarm_analyst",
    }
    return LLMRequest(**{**defaults, **overrides})  # type: ignore[arg-type]


# --- error classification --------------------------------------------------------


def test_retryable_and_terminal_errors_are_distinguished() -> None:
    """The whole point of classification: retrying a 400 burns budget for the same answer."""
    assert rate_limited().is_retryable
    assert overloaded().is_retryable
    assert LLMError("x", kind=LLMErrorKind.TIMEOUT).is_retryable
    assert LLMError("x", kind=LLMErrorKind.TRANSPORT).is_retryable

    assert not invalid_request().is_retryable
    assert not LLMError("x", kind=LLMErrorKind.AUTHENTICATION).is_retryable
    assert not LLMError("x", kind=LLMErrorKind.UNKNOWN).is_retryable


def test_an_error_reports_its_retry_after_and_status() -> None:
    """A provider that says how long to wait should be obeyed, not guessed at."""
    error = rate_limited(retry_after_seconds=7.5)
    assert error.retry_after_seconds == 7.5
    assert error.status_code == 429
    rendered = str(error)
    assert "kind=rate_limit" in rendered
    assert "retry_after=7.5s" in rendered


# --- token accounting --------------------------------------------------------------


def test_token_usage_adds_and_totals() -> None:
    first = TokenUsage(input_tokens=100, output_tokens=20)
    second = TokenUsage(input_tokens=50, output_tokens=5)
    combined = first + second

    assert combined.input_tokens == 150
    assert combined.output_tokens == 25
    assert combined.total == 175


# --- the fake provider ----------------------------------------------------------------


async def test_the_fake_returns_the_same_reply_for_the_same_request() -> None:
    """Determinism is the fake's reason to exist."""
    fake = FakeLLM(replies={"alarm_analyst": VALID})

    first = await fake.complete(_request())
    second = await fake.complete(_request())

    assert first.text == second.text == VALID
    assert first.usage == second.usage
    assert first.model == FAKE_MODEL


def test_the_fake_reports_a_model_name_that_cannot_be_mistaken_for_a_real_one() -> None:
    """A report produced by the fake must never look like one produced by Anthropic."""
    assert "fake" in FakeLLM().model
    assert "claude" not in FakeLLM().model.lower()


async def test_the_fake_records_what_each_agent_asked() -> None:
    fake = FakeLLM(default_reply=VALID)

    await fake.complete(_request(agent="triage"))
    await fake.complete(_request(agent="kpi_analyst"))
    await fake.complete(_request(agent="triage"))

    assert fake.call_count == 3
    assert len(fake.calls_by("triage")) == 2
    assert [call.agent for call in fake.calls] == ["triage", "kpi_analyst", "triage"]


async def test_fake_usage_scales_with_the_prompt() -> None:
    """Budget assertions should track something that moves with the prompt."""
    fake = FakeLLM(default_reply=VALID)

    short = await fake.complete(_request(prompt="short"))
    long = await fake.complete(_request(prompt="x" * 4000))

    assert long.usage.input_tokens > short.usage.input_tokens


async def test_a_router_supplies_scenario_aware_replies() -> None:
    """How investigation behaviour is injected without the fake knowing about agents."""
    fake = FakeLLM(router=lambda request: f'{{"summary": "{request.agent}", "confidence": 0.5}}')

    reply = await fake.complete(_request(agent="log_analyst"))
    assert "log_analyst" in reply.text


async def test_scripted_replies_take_priority_over_the_router() -> None:
    fake = FakeLLM(replies={"triage": VALID}, router=lambda _request: "{}")
    assert (await fake.complete(_request(agent="triage"))).text == VALID
    assert (await fake.complete(_request(agent="other"))).text == "{}"


async def test_the_fake_can_raise_a_provider_error() -> None:
    fake = FakeLLM(behaviours={"kpi_analyst": FakeBehaviour(error=overloaded())})

    with pytest.raises(LLMError) as raised:
        await fake.complete(_request(agent="kpi_analyst"))
    assert raised.value.status_code == 503


async def test_the_fake_can_fail_a_fixed_number_of_times_then_succeed() -> None:
    """What a retry-policy test needs: transient failure followed by success."""
    fake = FakeLLM(
        behaviours={"kpi_analyst": FakeBehaviour(error=rate_limited(), fail_times=2, reply=VALID)}
    )

    for _attempt in range(2):
        with pytest.raises(LLMError):
            await fake.complete(_request(agent="kpi_analyst"))

    assert (await fake.complete(_request(agent="kpi_analyst"))).text == VALID


async def test_resetting_the_fake_clears_calls_and_counters() -> None:
    behaviour = FakeBehaviour(error=rate_limited(), fail_times=1, reply=VALID)
    fake = FakeLLM(behaviours={"triage": behaviour})

    with pytest.raises(LLMError):
        await fake.complete(_request(agent="triage"))
    fake.reset()

    assert fake.call_count == 0
    assert behaviour.invocations == 0
    # The failure budget is reset too, so the next call fails again.
    with pytest.raises(LLMError):
        await fake.complete(_request(agent="triage"))


# --- JSON extraction ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"a": 1}', '{"a": 1}'),
        ('  {"a": 1}  ', '{"a": 1}'),
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('```\n{"a": 1}\n```', '{"a": 1}'),
        ('Here is the JSON:\n{"a": 1}', '{"a": 1}'),
        ('{"a": 1}\nHope that helps!', '{"a": 1}'),
    ],
)
def test_json_is_extracted_from_the_wrappers_models_actually_add(raw: str, expected: str) -> None:
    """Fences and preambles are cosmetic; correcting them locally beats a round trip."""
    assert extract_json(raw) == expected


# --- structured output and repair -------------------------------------------------------------


async def test_a_valid_reply_is_parsed_without_repair() -> None:
    fake = FakeLLM(replies={"alarm_analyst": VALID})

    result = await complete_structured(fake, _request(), Finding)

    assert result.value.summary == "cell is locked"
    assert result.value.confidence == 0.9
    assert not result.repaired
    assert fake.call_count == 1


async def test_a_fenced_reply_is_parsed_without_repair() -> None:
    """A markdown fence must not cost a provider call to recover from."""
    fake = FakeLLM(replies={"alarm_analyst": f"```json\n{VALID}\n```"})

    result = await complete_structured(fake, _request(), Finding)

    assert result.value.summary == "cell is locked"
    assert fake.call_count == 1


async def test_a_malformed_reply_is_repaired_in_one_attempt() -> None:
    fake = FakeLLM(behaviours={"alarm_analyst": FakeBehaviour(malformed_once=True, reply=VALID)})

    result = await complete_structured(fake, _request(), Finding)

    assert result.repaired
    assert result.value.summary == "cell is locked"
    assert fake.call_count == 2, "exactly one repair attempt"


async def test_the_repair_prompt_carries_the_validation_errors() -> None:
    """A model can only fix what it is told is wrong."""
    fake = FakeLLM(behaviours={"alarm_analyst": FakeBehaviour(malformed_once=True, reply=VALID)})

    await complete_structured(fake, _request(), Finding)

    repair = fake.calls[1]
    assert "YOUR PREVIOUS REPLY WAS REJECTED" in repair.prompt
    assert MALFORMED_REPLY[:40] in repair.prompt
    assert "summary" in repair.prompt
    # The original task is restated, because the provider interface is stateless.
    assert "Investigate cell:BLR-0142." in repair.prompt
    assert repair.agent == "alarm_analyst"
    assert repair.effort is Effort.HIGH


async def test_repair_stops_after_one_attempt() -> None:
    """Unbounded repair turns a malformed reply into a budget leak."""
    fake = FakeLLM(behaviours={"alarm_analyst": FakeBehaviour(malformed=True)})

    with pytest.raises(StructuredOutputError) as raised:
        await complete_structured(fake, _request(), Finding)

    assert fake.call_count == MAX_REPAIR_ATTEMPTS + 1 == 2
    assert raised.value.attempts == 2
    assert len(raised.value.raw_replies) == 2
    assert raised.value.usage.total > 0, "a failed step still costs tokens"


async def test_a_semantically_invalid_reply_is_rejected() -> None:
    """Valid JSON in the wrong shape must not reach the context fabric."""
    fake = FakeLLM(replies={"alarm_analyst": '{"summary": "ok", "confidence": 5.0}'})

    with pytest.raises(StructuredOutputError, match="invalid output twice"):
        await complete_structured(fake, _request(), Finding)


async def test_usage_accumulates_across_the_repair_attempt() -> None:
    """A repaired step costs two calls, and the budget must see both."""
    fake = FakeLLM(behaviours={"alarm_analyst": FakeBehaviour(malformed_once=True, reply=VALID)})

    result = await complete_structured(fake, _request(), Finding)

    single = FakeLLM(replies={"alarm_analyst": VALID})
    plain = await complete_structured(single, _request(), Finding)

    assert result.usage.total > plain.usage.total


async def test_provider_errors_propagate_rather_than_being_repaired() -> None:
    """A transport failure is the retry policy's business, not the repair path's."""
    fake = FakeLLM(behaviours={"alarm_analyst": FakeBehaviour(error=rate_limited())})

    with pytest.raises(LLMError):
        await complete_structured(fake, _request(), Finding)
    assert fake.call_count == 1, "no repair attempt for a transport failure"


async def test_the_schema_is_passed_to_the_provider_when_supplied() -> None:
    """Constraining the shape at the provider beats validating it afterwards."""
    fake = FakeLLM(replies={"alarm_analyst": VALID})
    schema = Finding.model_json_schema()

    await complete_structured(fake, _request(response_schema=schema), Finding)

    assert fake.calls[0].response_schema == schema
