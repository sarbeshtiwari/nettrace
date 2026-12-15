"""Timeouts, and the wall-clock budget an investigation runs inside.

Two layers, because they answer different questions.

**Per-operation timeouts** bound one tool call, one model call, one agent step. A tool that
hangs must not hang the investigation; it must record that the evidence could not be
collected and let the investigation continue with a gap it knows about. An investigation that
reports high confidence while a source silently never answered is the failure mode this
prevents.

**A wall-clock budget** bounds the whole investigation. Per-operation timeouts alone cannot:
three rounds of seven agents each retrying twice, every one of them finishing just inside its
own limit, is a perfectly healthy-looking investigation that took twenty minutes. The budget
is what makes "this is taking too long" a decision the system makes rather than an operator.

A timeout is a *result*, not only an error. :func:`collect_with_timeout` returns what the
operation produced or a description of why it produced nothing, so a caller can record the
absence as evidence rather than having to catch and interpret an exception at every call site.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final, Generic, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: One tool query. Reading a Parquet file or filtering alarms is fast; anything slower than
#: this is a stuck provider rather than a busy one.
TOOL_TIMEOUT: Final = 20.0

#: One model call. Generous, because adaptive thinking on a hard investigation genuinely
#: takes time, and the provider adapter already applies its own transport timeout under this.
LLM_TIMEOUT: Final = 120.0

#: One complete agent step: its tool queries, its model call, and its patch. Larger than the
#: model timeout because a step contains one of those plus the collection around it.
AGENT_STEP_TIMEOUT: Final = 180.0

#: The whole investigation, including every round and every retry.
INVESTIGATION_TIMEOUT: Final = 900.0


class InvestigationTimeoutError(TimeoutError):
    """Raised when an investigation exhausts its wall-clock budget."""

    def __init__(self, investigation_id: str, elapsed: float, budget: float) -> None:
        super().__init__(
            f"investigation {investigation_id} exceeded its {budget:.0f}s budget "
            f"after {elapsed:.1f}s"
        )
        self.investigation_id = investigation_id
        self.elapsed = elapsed
        self.budget = budget


@dataclass(frozen=True, slots=True)
class Timeouts:
    """The timeout budget for one investigation."""

    tool: float = TOOL_TIMEOUT
    llm: float = LLM_TIMEOUT
    agent_step: float = AGENT_STEP_TIMEOUT
    investigation: float = INVESTIGATION_TIMEOUT


@dataclass(slots=True)
class WallClock:
    """Tracks how much of an investigation's budget is left.

    Checked between steps rather than enforced by a single outer timeout. Cancelling an
    investigation mid-patch would leave the transaction to roll back and tell an operator
    nothing about where the time went; stopping cleanly between steps leaves the context at a
    coherent version with every completed step recorded.
    """

    investigation_id: str
    budget_seconds: float = INVESTIGATION_TIMEOUT
    started_at: float = 0.0

    def __post_init__(self) -> None:
        if not self.started_at:
            self.started_at = time.monotonic()

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started_at

    @property
    def remaining(self) -> float:
        return max(0.0, self.budget_seconds - self.elapsed)

    @property
    def is_exhausted(self) -> bool:
        return self.remaining <= 0.0

    def check(self) -> None:
        """Raise if the budget is spent.

        Raises:
            InvestigationTimeoutError: When nothing is left.
        """
        if self.is_exhausted:
            raise InvestigationTimeoutError(
                self.investigation_id, self.elapsed, self.budget_seconds
            )

    def bounded(self, requested: float) -> float:
        """Shrink *requested* to fit what remains.

        A step given 180 seconds when 20 remain would overrun the investigation budget by
        160. Handing it the smaller figure means the step fails inside its own limit, which
        is a clean recorded timeout rather than an abrupt cancellation from outside.
        """
        return max(0.1, min(requested, self.remaining))


@dataclass(frozen=True, slots=True)
class Attempted(Generic[T]):
    """The outcome of an operation that was allowed to fail.

    Carries either a value or a reason, so a caller can record missing evidence instead of
    treating every slow source as fatal.
    """

    value: T | None
    #: ``None`` when the operation succeeded.
    failure: str | None = None
    duration_seconds: float = 0.0
    timed_out: bool = False

    @property
    def succeeded(self) -> bool:
        return self.failure is None


async def collect_with_timeout(
    operation: Callable[[], Awaitable[T]],
    *,
    timeout_seconds: float,
    description: str,
) -> Attempted[T]:
    """Run *operation* under a timeout, returning its outcome rather than raising.

    Used where a failure is survivable: a tool that cannot answer leaves a gap the
    investigation records and reports, which is strictly better than an investigation that
    dies because one source was slow.

    ``asyncio.CancelledError`` is deliberately not caught. Cancellation means the whole
    investigation is being torn down - by a lost lease or a shutdown - and swallowing it here
    would keep work running that the runtime has already decided to stop.
    """
    started = time.perf_counter()
    try:
        async with asyncio.timeout(timeout_seconds):
            value = await operation()
        return Attempted(value=value, duration_seconds=time.perf_counter() - started)
    except TimeoutError:
        elapsed = time.perf_counter() - started
        logger.warning("%s timed out after %.1fs", description, elapsed)
        return Attempted(
            value=None,
            failure=f"{description} timed out after {timeout_seconds:.0f}s",
            duration_seconds=elapsed,
            timed_out=True,
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001 - reported to the caller as a failed attempt
        elapsed = time.perf_counter() - started
        logger.warning("%s failed after %.1fs: %s", description, elapsed, error)
        return Attempted(
            value=None,
            failure=f"{description} failed: {error.__class__.__name__}: {error}",
            duration_seconds=elapsed,
        )
