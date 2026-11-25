"""The Anthropic provider.

The only module in NetTrace that imports the Anthropic SDK. Everything above it talks to
:class:`nettrace.llm.base.LLMProvider`, so running the whole system on the fake provider -
in every test, in CI, and in the reproducible demo - needs no API key and touches no
network.

Two details of the current API shape are worth knowing, because both contradict what older
examples show:

* **Sampling controls are gone.** ``temperature``, ``top_p`` and ``top_k`` are rejected with
  a 400 on current models. Reasoning depth is steered with ``output_config.effort`` instead.
  This is why NetTrace does not claim reproducibility from a pinned temperature.
* **Thinking is adaptive and on by default.** Thinking tokens come out of ``max_tokens``,
  which is why the default budget here is generous: a reply truncated mid-JSON costs a whole
  repair round trip.

Structured replies use ``output_config.format`` where a schema is supplied, so the provider
constrains the shape at the source rather than leaving it to validation afterwards. The
repair path in :mod:`nettrace.llm.structured_output` still exists - it covers the fake
provider, older models, and the case where a constrained reply is valid JSON but
semantically wrong.
"""

from __future__ import annotations

from typing import Final

import anthropic
from anthropic.types import (
    JSONOutputFormatParam,
    MessageParam,
    OutputConfigParam,
)

from nettrace.llm.base import (
    Effort,
    LLMError,
    LLMErrorKind,
    LLMRequest,
    LLMResponse,
    TokenUsage,
)

#: Default model. Opus is the capable tier; incident investigation is reasoning work over
#: contradictory evidence, which is where capability shows.
DEFAULT_MODEL: Final = "claude-opus-5"

#: How long a single call may take before the SDK gives up, in seconds. Generous because
#: adaptive thinking on a hard investigation genuinely takes time, but bounded so an agent
#: step cannot hang an investigation indefinitely.
DEFAULT_TIMEOUT_SECONDS: Final = 120.0

#: Retries are handled by NetTrace's own policy, which records attempts and honours the
#: provider's Retry-After. Letting the SDK also retry would double the attempts and hide
#: them from the metrics.
_SDK_RETRIES: Final = 0


def _retry_after(error: anthropic.APIStatusError) -> float | None:
    """Read the provider's own backoff hint, if it sent one.

    Honouring ``Retry-After`` rather than guessing is the difference between backing off
    for as long as the provider asked and hammering it on a schedule of our own invention.
    """
    response = getattr(error, "response", None)
    if response is None:
        return None
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        # Retry-After may be an HTTP date rather than seconds. Rather than parse it, fall
        # back to the caller's own backoff - which is bounded - instead of guessing wrong.
        return None


def _classify(error: Exception) -> LLMError:
    """Translate an SDK exception into a classified :class:`LLMError`.

    The classification exists to answer one question: should this be retried. Typed SDK
    exceptions are matched most-specific first; a single broad handler would lose the
    distinction between a rate limit worth waiting out and a malformed request that will
    fail identically forever.
    """
    if isinstance(error, anthropic.RateLimitError):
        return LLMError(
            "provider rate limited the request",
            kind=LLMErrorKind.RATE_LIMIT,
            retry_after_seconds=_retry_after(error),
            status_code=error.status_code,
        )
    if isinstance(error, anthropic.AuthenticationError | anthropic.PermissionDeniedError):
        return LLMError(
            "provider rejected the credentials",
            kind=LLMErrorKind.AUTHENTICATION,
            status_code=error.status_code,
        )
    if isinstance(error, anthropic.BadRequestError | anthropic.NotFoundError):
        return LLMError(
            f"provider rejected the request: {error.message}",
            kind=LLMErrorKind.INVALID_REQUEST,
            status_code=error.status_code,
        )
    if isinstance(error, anthropic.APITimeoutError):
        return LLMError("provider call timed out", kind=LLMErrorKind.TIMEOUT)
    if isinstance(error, anthropic.APIConnectionError):
        return LLMError(
            f"could not reach the provider: {error.__class__.__name__}",
            kind=LLMErrorKind.TRANSPORT,
        )
    if isinstance(error, anthropic.APIStatusError):
        # 5xx is the provider's problem and worth retrying; other unmatched statuses are
        # ours and are not.
        overloaded = error.status_code >= 500
        return LLMError(
            f"provider returned {error.status_code}: {error.message}",
            kind=LLMErrorKind.OVERLOADED if overloaded else LLMErrorKind.UNKNOWN,
            retry_after_seconds=_retry_after(error),
            status_code=error.status_code,
        )
    return LLMError(f"unexpected provider failure: {error!r}", kind=LLMErrorKind.UNKNOWN)


class AnthropicProvider:
    """An :class:`~nettrace.llm.base.LLMProvider` backed by the Anthropic Messages API."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = DEFAULT_MODEL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        """Build the provider.

        Args:
            api_key: Explicit key. When ``None`` the SDK resolves credentials from the
                environment, which also picks up an ``ant auth login`` profile.
            model: Model identifier.
            timeout_seconds: Per-call timeout.
        """
        self._model = model
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key or None,
            timeout=timeout_seconds,
            max_retries=_SDK_RETRIES,
        )

    @property
    def model(self) -> str:
        """Identifier of the model being used."""
        return self._model

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Send *request* to the Messages API.

        Raises:
            LLMError: On any provider failure, classified for the retry policy.
        """
        # The SDK's typed params rather than plain dicts, so a wrong key or a stale field
        # name is a type error here instead of a 400 at runtime.
        output_config: OutputConfigParam = {"effort": request.effort.value}
        if request.response_schema is not None:
            # Constrains the reply's shape at the provider rather than hoping for it.
            output_config["format"] = JSONOutputFormatParam(
                type="json_schema",
                schema=request.response_schema,
            )
        messages: list[MessageParam] = [{"role": "user", "content": request.prompt}]

        try:
            message = await self._client.messages.create(
                model=self._model,
                max_tokens=request.max_tokens,
                system=request.system,
                messages=messages,
                output_config=output_config,
            )
        except Exception as error:
            raise _classify(error) from error

        if message.stop_reason == "refusal":
            # A safety decline arrives as HTTP 200, so it has to be checked explicitly
            # rather than caught. Not retryable: the same request declines the same way.
            details = getattr(message, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            raise LLMError(
                f"provider declined the request (category={category})",
                kind=LLMErrorKind.INVALID_REQUEST,
            )

        text = "".join(block.text for block in message.content if block.type == "text")

        return LLMResponse(
            text=text,
            usage=TokenUsage(
                input_tokens=message.usage.input_tokens,
                output_tokens=message.usage.output_tokens,
            ),
            model=message.model,
            truncated=message.stop_reason == "max_tokens",
        )

    async def aclose(self) -> None:
        """Release the underlying HTTP connections."""
        await self._client.close()


def build_provider(
    *,
    api_key: str,
    model: str = DEFAULT_MODEL,
    effort: Effort = Effort.HIGH,
) -> AnthropicProvider:
    """Construct a provider, failing loudly when no key is configured.

    Raises:
        LLMError: If *api_key* is empty. An investigation that silently fell back to a fake
            provider would produce results indistinguishable from real ones, which is
            exactly the confusion the evaluation harness must not have.
    """
    if not api_key.strip():
        raise LLMError(
            "ANTHROPIC_API_KEY is not set; set it or select the fake provider explicitly "
            "with LLM_PROVIDER=fake",
            kind=LLMErrorKind.AUTHENTICATION,
        )
    del effort  # Carried on each request rather than on the client.
    return AnthropicProvider(api_key=api_key, model=model)
