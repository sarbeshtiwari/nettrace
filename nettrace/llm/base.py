"""The LLM provider interface.

One interface, two implementations: Anthropic for real investigations and a deterministic
fake for every automated test. Nothing above this module imports a provider SDK, so
swapping providers - or running the whole system with no API key - changes one line of
configuration rather than any agent code.

The interface is deliberately narrow. NetTrace does not need streaming, tool calling or
multi-turn conversations from its provider: each agent makes one request, gets one
structured answer, and records what it cost. Everything else - what the agent looked at,
what it concluded, how its conclusion scored - lives in the context fabric, where it can be
replayed and audited. A richer provider interface would move state out of the fabric and
into provider-specific plumbing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol


class Effort(StrEnum):
    """How much reasoning effort to spend on a request."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class LLMErrorKind(StrEnum):
    """Why a provider call failed.

    The distinction that matters is retryable versus not. Retrying a rate limit is correct;
    retrying a malformed request burns budget to get the same answer.
    """

    RATE_LIMIT = "rate_limit"
    OVERLOADED = "overloaded"
    TIMEOUT = "timeout"
    TRANSPORT = "transport"
    INVALID_REQUEST = "invalid_request"
    AUTHENTICATION = "authentication"
    UNKNOWN = "unknown"


#: Failures worth retrying. Everything else means the request itself is wrong, and the same
#: request will fail the same way however many times it is sent.
RETRYABLE_ERRORS: frozenset[LLMErrorKind] = frozenset(
    {
        LLMErrorKind.RATE_LIMIT,
        LLMErrorKind.OVERLOADED,
        LLMErrorKind.TIMEOUT,
        LLMErrorKind.TRANSPORT,
    }
)


class LLMError(RuntimeError):
    """A provider call failed.

    Carries the classification and any ``Retry-After`` the provider supplied, so the retry
    policy in milestone 4 can honour the provider's own backoff rather than guessing.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: LLMErrorKind = LLMErrorKind.UNKNOWN,
        retry_after_seconds: float | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.retry_after_seconds = retry_after_seconds
        self.status_code = status_code

    @property
    def is_retryable(self) -> bool:
        return self.kind in RETRYABLE_ERRORS

    def __str__(self) -> str:
        parts = [super().__str__(), f"kind={self.kind.value}"]
        if self.status_code is not None:
            parts.append(f"status={self.status_code}")
        if self.retry_after_seconds is not None:
            parts.append(f"retry_after={self.retry_after_seconds}s")
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """What one call consumed.

    Tracked per call rather than estimated, because the project's token budget is enforced
    against real numbers and the evaluation harness reports tokens per investigation as a measured
    figure.
    """

    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
        )


@dataclass(frozen=True, slots=True)
class LLMRequest:
    """One request to a provider."""

    system: str
    prompt: str
    #: Expected shape of the reply, as a JSON schema. The provider is told to answer in this
    #: shape; validation against it happens in :mod:`nettrace.llm.structured_output`.
    response_schema: dict[str, object] | None = None
    #: Generous by default because adaptive thinking consumes part of this budget, and a
    #: reply truncated mid-JSON costs a whole repair round trip to recover.
    max_tokens: int = 8192
    #: How hard the model should think, where the provider supports it. Analysts reasoning
    #: over contradictory evidence get "high"; mechanical summarisation gets less.
    effort: Effort = Effort.HIGH
    #: Identifies the calling agent in logs, traces and the fake provider's routing.
    agent: str = "unknown"

    # There is deliberately no temperature. Current Claude models removed the sampling
    # controls - sending temperature returns a 400 - so reproducibility cannot come from
    # pinning it to zero. Repeatable runs come from the fake provider, which every
    # automated test and the CI evaluation use; a real-provider investigation is inherently
    # non-reproducible, and the evaluation report says which provider produced it.


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """One reply from a provider."""

    text: str
    usage: TokenUsage = field(default_factory=TokenUsage)
    model: str = "unknown"
    #: True when the reply was cut off by the token limit. A truncated reply is usually
    #: invalid JSON, and knowing why makes the repair attempt sensible rather than puzzling.
    truncated: bool = False


class LLMProvider(Protocol):
    """A language-model provider."""

    @property
    def model(self) -> str:
        """Identifier of the model being used, for traces and reports."""
        ...

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Send *request* and return the reply.

        Raises:
            LLMError: On any provider failure, classified for the retry policy.
        """
        ...
