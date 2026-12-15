"""Retry policy: exponential backoff with full jitter.

**Full jitter, not a fixed schedule.** Four analysts hit the provider at the same instant. If
they all back off by the same computed delay they retry at the same instant too, and the
thundering herd that caused the rate limit reproduces itself on every attempt - each round
synchronised more tightly than the last. Sleeping a random duration in ``[0, backoff]``
spreads them out, and costs on average half the wait.

**The provider's own hint wins.** When a response carries ``Retry-After``, that is the
server telling us how long it needs. Honouring it is both more polite and more effective
than a schedule invented on the client; jitter is still applied on top so simultaneous
callers do not resynchronise on the server's number either.

**Only retryable failures are retried.** A 429 retried is correct. A 400 retried produces the
same 400, three times, for three times the cost - the request itself is wrong, and no amount
of waiting changes it.

Every attempt is recorded. An operation that succeeds on its fourth try is healthy-looking
and expensive, and the only way to see that is to count.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final, TypeVar

from nettrace.llm.base import LLMError

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: Attempts, including the first. Three means at most two retries.
DEFAULT_MAX_ATTEMPTS: Final = 3

#: Delay before the first retry. Doubles each attempt.
DEFAULT_BASE_DELAY: Final = 0.5

#: Ceiling on a single backoff. An investigation has a wall-clock budget, and a retry that
#: sleeps for a minute spends it on waiting rather than on investigating.
DEFAULT_MAX_DELAY: Final = 8.0

#: Ceiling on how long a provider's Retry-After is honoured. A server asking for five
#: minutes is really saying "not now", and waiting that long inside one agent step would
#: blow the investigation's budget with nothing to show for it.
MAX_HONOURED_RETRY_AFTER: Final = 30.0


class RetriesExhaustedError(RuntimeError):
    """Raised when every attempt failed.

    Carries what was being attempted, the attempt count and the final failure. The
    description matters as much as the count: "gave up after 3 attempts" in a step's detail
    field tells an operator nothing about which call gave up, and the agent name alone does
    not distinguish a tool query from a model call.
    """

    def __init__(self, attempts: int, last_error: Exception, description: str = "") -> None:
        subject = description or "operation"
        super().__init__(f"{subject} gave up after {attempts} attempt(s): {last_error}")
        self.attempts = attempts
        self.last_error = last_error
        self.description = description


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """How hard to try, and how long to wait between attempts."""

    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    base_delay: float = DEFAULT_BASE_DELAY
    max_delay: float = DEFAULT_MAX_DELAY
    #: Honour ``Retry-After`` when the error carries one.
    respect_retry_after: bool = True

    def backoff(self, attempt: int, *, retry_after: float | None = None) -> float:
        """How long to wait before *attempt*, counting from 1.

        Returns a value in ``[0, ceiling]`` where the ceiling is the provider's hint when it
        gave one, and exponential backoff otherwise.
        """
        if retry_after is not None and self.respect_retry_after:
            ceiling = min(retry_after, MAX_HONOURED_RETRY_AFTER)
        else:
            ceiling = min(self.base_delay * (2 ** (attempt - 1)), self.max_delay)
        # Full jitter. Sleeping exactly `ceiling` would have simultaneous callers retry
        # simultaneously, reproducing the burst that caused the failure.
        return random.uniform(0.0, ceiling)


@dataclass(slots=True)
class RetryRecord:
    """What retrying an operation cost.

    Attached to the agent step and exported as a metric: an operation that routinely
    succeeds on its third attempt is working and wasteful, which is invisible unless counted.
    """

    attempts: int = 0
    retries: int = 0
    total_delay_seconds: float = 0.0
    #: Classification of each failure, in order.
    failures: list[str] = field(default_factory=list)

    @property
    def was_retried(self) -> bool:
        return self.retries > 0


def is_retryable(error: Exception) -> bool:
    """Whether *error* is worth another attempt.

    Provider errors carry their own classification. Timeouts and connection failures from
    elsewhere in the stack are retryable for the same reason: nothing about the request is
    wrong, the attempt simply did not land.
    """
    if isinstance(error, LLMError):
        return error.is_retryable
    return isinstance(error, TimeoutError | ConnectionError | OSError)


def _retry_after_of(error: Exception) -> float | None:
    if isinstance(error, LLMError):
        return error.retry_after_seconds
    return None


async def with_retries(
    operation: Callable[[], Awaitable[T]],
    *,
    policy: RetryPolicy | None = None,
    record: RetryRecord | None = None,
    description: str = "operation",
) -> T:
    """Run *operation*, retrying retryable failures with jittered backoff.

    Args:
        operation: Called with no arguments; must be safe to call more than once.
        policy: Attempt and backoff limits.
        record: Mutated with what the attempts cost, when supplied.
        description: Used in log messages.

    Returns:
        Whatever *operation* returned.

    Raises:
        RetriesExhaustedError: If every attempt failed with a retryable error.
        Exception: The original error, unwrapped, when it is not retryable. A caller
            handling a specific failure should not have to unwrap a retry error to find it.
    """
    settings = policy or RetryPolicy()
    tally = record if record is not None else RetryRecord()

    last_error: Exception | None = None
    for attempt in range(1, settings.max_attempts + 1):
        tally.attempts = attempt
        try:
            return await operation()
        except Exception as error:
            tally.failures.append(error.__class__.__name__)
            last_error = error

            if not is_retryable(error):
                # Not a failure of delivery - the request itself is wrong, and will be
                # wrong again. Re-raised unwrapped so the caller sees what it expects.
                logger.debug("%s failed with a terminal error: %s", description, error)
                raise

            if attempt >= settings.max_attempts:
                break

            delay = settings.backoff(attempt, retry_after=_retry_after_of(error))
            tally.retries += 1
            tally.total_delay_seconds += delay
            logger.info(
                "%s failed (attempt %s/%s): %s; retrying in %.2fs",
                description,
                attempt,
                settings.max_attempts,
                error,
                delay,
            )
            await asyncio.sleep(delay)

    # The loop cannot exit without a failure, but an explicit raise beats an assert:
    # asserts vanish under -O, and this is the error path.
    if last_error is None:  # pragma: no cover - unreachable
        raise RuntimeError(f"{description} neither succeeded nor failed")
    raise RetriesExhaustedError(
        attempts=tally.attempts, last_error=last_error, description=description
    )
