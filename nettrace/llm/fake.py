"""A deterministic fake provider.

Every automated test and the CI evaluation run against this. It makes no network calls,
needs no API key, and returns the same reply for the same request every time.

That last property is what the real provider cannot offer. Current Claude models removed the
sampling controls, so a real-provider investigation cannot be pinned to a reproducible
output - which makes it useless as a regression baseline. The fake is where repeatability
comes from, and the evaluation report always states which provider produced its numbers.

The fake knows nothing about agents or incidents. It routes on the request and returns
whatever its router gives it, so the scenario-aware investigation logic lives with the
agents that define those shapes rather than inverting the dependency. What this module adds
is the provider contract plus the failure modes a reliability test needs: provider errors,
rate limits with a ``Retry-After``, malformed output that exercises the repair path, and
"fail N times then succeed" for retry policies.

Token usage is derived from the request rather than invented, so budget arithmetic in tests
tracks something that moves with the prompt - a test asserting that a long handoff costs
more than a short one is then testing real behaviour.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final

from nettrace.llm.base import (
    LLMError,
    LLMErrorKind,
    LLMRequest,
    LLMResponse,
    TokenUsage,
)

#: Characters per token, matching the handoff estimator so budget assertions line up.
_CHARS_PER_TOKEN: Final = 4

#: Model identifier the fake reports. Deliberately not a real model name: a report or trace
#: that came from the fake must never be mistakable for one that came from Anthropic.
FAKE_MODEL: Final = "fake-deterministic-v1"

#: Returned when no router or scripted reply covers a request.
DEFAULT_REPLY: Final = "{}"

#: A reply that is confidently not JSON, for exercising the repair path.
MALFORMED_REPLY: Final = (
    "I looked at the evidence and concluded that the cell is down. "
    "Let me know if you would like more detail."
)

Router = Callable[[LLMRequest], str]


@dataclass(slots=True)
class FakeBehaviour:
    """How the fake should respond to one agent.

    Attributes are applied in order: *error* wins over *malformed*, which wins over
    *reply*. ``fail_times`` counts down across calls, so a behaviour can fail twice and then
    succeed - which is what a retry-policy test needs.
    """

    reply: str | None = None
    error: LLMError | None = None
    #: Return prose instead of JSON, exercising the structured-output repair path. When
    #: ``malformed_once`` is set the malformed reply is returned only on the first call, so a
    #: test can assert that the repair attempt succeeds.
    malformed: bool = False
    malformed_once: bool = False
    #: Raise *error* this many times, then behave normally.
    fail_times: int = 0

    #: How many times this behaviour has been invoked. Public because it is mutable
    #: test state the fake advances, not an implementation detail to hide.
    invocations: int = 0


class FakeLLM:
    """A deterministic :class:`~nettrace.llm.base.LLMProvider` for tests and evaluation."""

    def __init__(
        self,
        *,
        router: Router | None = None,
        replies: Mapping[str, str] | None = None,
        behaviours: Mapping[str, FakeBehaviour] | None = None,
        default_reply: str = DEFAULT_REPLY,
        model: str = FAKE_MODEL,
    ) -> None:
        """Build the fake.

        Args:
            router: Called with the request to produce a reply. This is how scenario-aware
                investigation behaviour is supplied without this module knowing about it.
            replies: Fixed reply per agent name, consulted before the router.
            behaviours: Failure injection per agent name, consulted before everything else.
            default_reply: Returned when nothing else matches.
            model: Identifier to report.
        """
        self._router = router
        self._replies = dict(replies or {})
        self._behaviours = dict(behaviours or {})
        self._default_reply = default_reply
        self._model = model
        self._calls: list[LLMRequest] = []

    @property
    def model(self) -> str:
        """Identifier of the model being used."""
        return self._model

    @property
    def calls(self) -> list[LLMRequest]:
        """Every request received, in order. For assertions about what agents asked."""
        return list(self._calls)

    def calls_by(self, agent: str) -> list[LLMRequest]:
        """Requests made by one agent."""
        return [call for call in self._calls if call.agent == agent]

    @property
    def call_count(self) -> int:
        """How many requests have been received."""
        return len(self._calls)

    def reset(self) -> None:
        """Forget recorded calls and reset behaviour counters."""
        self._calls.clear()
        for behaviour in self._behaviours.values():
            behaviour.invocations = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Return the scripted reply for *request*.

        Raises:
            LLMError: When a behaviour is configured to fail for this agent.
        """
        self._calls.append(request)

        behaviour = self._behaviours.get(request.agent)
        if behaviour is not None:
            behaviour.invocations += 1
            call_number = behaviour.invocations

            if behaviour.error is not None and (
                behaviour.fail_times == 0 or call_number <= behaviour.fail_times
            ):
                raise behaviour.error

            if behaviour.malformed or (behaviour.malformed_once and call_number == 1):
                return self._respond(request, MALFORMED_REPLY)

            if behaviour.reply is not None:
                return self._respond(request, behaviour.reply)

        scripted = self._replies.get(request.agent)
        if scripted is not None:
            return self._respond(request, scripted)

        if self._router is not None:
            return self._respond(request, self._router(request))

        return self._respond(request, self._default_reply)

    def _respond(self, request: LLMRequest, text: str) -> LLMResponse:
        """Wrap *text* in a response with usage derived from the request."""
        prompt_chars = len(request.system) + len(request.prompt)
        return LLMResponse(
            text=text,
            usage=TokenUsage(
                input_tokens=max(1, prompt_chars // _CHARS_PER_TOKEN),
                output_tokens=max(1, len(text) // _CHARS_PER_TOKEN),
            ),
            model=self._model,
        )

    async def aclose(self) -> None:
        """No-op. Present so callers can close any provider uniformly."""
        return None


def rate_limited(retry_after_seconds: float = 2.0) -> LLMError:
    """A rate-limit error carrying a ``Retry-After``, for retry-policy tests."""
    return LLMError(
        "provider rate limited the request",
        kind=LLMErrorKind.RATE_LIMIT,
        retry_after_seconds=retry_after_seconds,
        status_code=429,
    )


def overloaded() -> LLMError:
    """A 503, for the chaos test that requires one."""
    return LLMError(
        "provider returned 503: overloaded",
        kind=LLMErrorKind.OVERLOADED,
        status_code=503,
    )


def invalid_request() -> LLMError:
    """A non-retryable 400, to prove the retry policy distinguishes the two."""
    return LLMError(
        "provider rejected the request",
        kind=LLMErrorKind.INVALID_REQUEST,
        status_code=400,
    )
