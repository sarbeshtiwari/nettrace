"""Retries, timeouts and concurrency limits.

These are the tests that have to assert on *behaviour under failure*, which is awkward
because the failures have to be manufactured. Where a real failure would take thirty seconds
to provoke, the test provokes it with a tiny timeout or a fake that fails on demand - but it
always provokes the real code path rather than asserting that a mock was called.

One deliberate exception: backoff is asserted statistically rather than exactly. Full jitter
means the delay is random by design, and a test asserting an exact delay would be asserting
the absence of the property the code exists to provide.
"""

from __future__ import annotations

import asyncio

import pytest

from nettrace.llm.base import LLMError, LLMErrorKind
from nettrace.runtime.retries import (
    MAX_HONOURED_RETRY_AFTER,
    RetriesExhaustedError,
    RetryPolicy,
    RetryRecord,
    is_retryable,
    with_retries,
)
from nettrace.runtime.semaphores import CapacityError, ConcurrencyLimits, Limiter
from nettrace.runtime.timeouts import (
    InvestigationTimeoutError,
    Timeouts,
    WallClock,
    collect_with_timeout,
)

#: A policy with no real waiting, so a test that exercises three attempts runs in
#: milliseconds rather than seconds. The delay arithmetic is tested separately.
FAST = RetryPolicy(max_attempts=3, base_delay=0.001, max_delay=0.002)


def _overloaded() -> LLMError:
    return LLMError("service overloaded", kind=LLMErrorKind.OVERLOADED, status_code=503)


def _invalid_request() -> LLMError:
    return LLMError("bad schema", kind=LLMErrorKind.INVALID_REQUEST, status_code=400)


# --- backoff -----------------------------------------------------------------------------


def test_backoff_is_jittered_rather_than_a_fixed_schedule() -> None:
    """The whole point: simultaneous callers must not retry simultaneously."""
    policy = RetryPolicy(base_delay=1.0, max_delay=8.0)
    delays = {policy.backoff(2) for _ in range(50)}

    # Fifty identical values would mean the jitter is not there. Each is still inside the
    # computed ceiling, so the schedule is bounded as well as spread.
    assert len(delays) > 40
    assert all(0.0 <= delay <= 2.0 for delay in delays)


def test_backoff_grows_with_the_attempt_number() -> None:
    """Averaged over many draws, because any single pair can invert under full jitter."""
    policy = RetryPolicy(base_delay=1.0, max_delay=64.0)
    early = sum(policy.backoff(1) for _ in range(200)) / 200
    late = sum(policy.backoff(4) for _ in range(200)) / 200
    assert late > early * 2


def test_backoff_never_exceeds_the_ceiling() -> None:
    policy = RetryPolicy(base_delay=1.0, max_delay=4.0)
    assert all(policy.backoff(10) <= 4.0 for _ in range(50))


def test_a_providers_retry_after_is_honoured_over_the_schedule() -> None:
    """The server knows what it needs; a client-invented schedule does not."""
    policy = RetryPolicy(base_delay=0.5, max_delay=8.0)
    delays = [policy.backoff(1, retry_after=6.0) for _ in range(50)]

    # Without the hint the first backoff would be capped at 0.5s, so anything above it can
    # only have come from honouring the hint.
    assert max(delays) > 1.0
    assert all(delay <= 6.0 for delay in delays)


def test_an_unreasonable_retry_after_is_capped() -> None:
    """A server asking for five minutes is saying "not now", not "wait five minutes"."""
    policy = RetryPolicy()
    assert all(policy.backoff(1, retry_after=300.0) <= MAX_HONOURED_RETRY_AFTER for _ in range(50))


# --- classification ----------------------------------------------------------------------


def test_transport_failures_are_retryable_and_bad_requests_are_not() -> None:
    assert is_retryable(_overloaded())
    assert is_retryable(TimeoutError())
    assert is_retryable(ConnectionError())
    assert not is_retryable(_invalid_request())
    assert not is_retryable(ValueError("not a transport problem"))


# --- with_retries ------------------------------------------------------------------------


async def test_a_retryable_failure_is_retried_and_can_succeed() -> None:
    attempts = 0

    async def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise _overloaded()
        return "recovered"

    record = RetryRecord()
    assert await with_retries(flaky, policy=FAST, record=record) == "recovered"
    assert attempts == 3
    assert record.retries == 2
    assert record.failures == ["LLMError", "LLMError"]


async def test_a_terminal_failure_is_raised_unwrapped_on_the_first_attempt() -> None:
    """A 400 retried is the same 400, three times, for three times the cost."""
    attempts = 0

    async def rejected() -> str:
        nonlocal attempts
        attempts += 1
        raise _invalid_request()

    # Unwrapped, so a caller handling LLMError does not have to unwrap a retry error first.
    with pytest.raises(LLMError):
        await with_retries(rejected, policy=FAST)
    assert attempts == 1


async def test_exhausting_every_attempt_reports_how_hard_it_tried() -> None:
    async def always_overloaded() -> str:
        raise _overloaded()

    with pytest.raises(RetriesExhaustedError) as caught:
        await with_retries(always_overloaded, policy=FAST, description="provider call")

    assert caught.value.attempts == 3
    assert isinstance(caught.value.last_error, LLMError)
    assert "provider call" in str(caught.value)


async def test_a_successful_first_attempt_sleeps_not_at_all() -> None:
    record = RetryRecord()

    async def fine() -> int:
        return 7

    assert await with_retries(fine, policy=FAST, record=record) == 7
    assert record.retries == 0
    assert record.total_delay_seconds == 0.0


# --- timeouts ----------------------------------------------------------------------------


async def test_a_slow_operation_returns_a_failure_rather_than_raising() -> None:
    """A timeout is a result. The caller records the gap and carries on."""

    async def slow() -> str:
        await asyncio.sleep(5)
        return "too late"

    attempt = await collect_with_timeout(slow, timeout_seconds=0.05, description="alarm query")

    assert not attempt.succeeded
    assert attempt.timed_out
    assert attempt.value is None
    assert "alarm query" in (attempt.failure or "")


async def test_an_operation_that_raises_is_reported_rather_than_propagated() -> None:
    async def broken() -> str:
        raise RuntimeError("parquet is corrupt")

    attempt = await collect_with_timeout(broken, timeout_seconds=1.0, description="kpi query")

    assert not attempt.succeeded
    assert not attempt.timed_out
    assert "RuntimeError" in (attempt.failure or "")


async def test_cancellation_is_not_swallowed() -> None:
    """Cancellation means the investigation is being torn down.

    Catching it here would keep work running that the runtime has already decided to stop -
    which is how a worker that lost its lease keeps writing patches.
    """

    async def cancelled() -> str:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await collect_with_timeout(cancelled, timeout_seconds=1.0, description="anything")


async def test_a_fast_operation_succeeds_and_reports_its_duration() -> None:
    async def quick() -> list[int]:
        return [1, 2, 3]

    attempt = await collect_with_timeout(quick, timeout_seconds=1.0, description="fast")

    assert attempt.succeeded
    assert attempt.value == [1, 2, 3]
    assert attempt.duration_seconds >= 0.0


# --- the wall clock ----------------------------------------------------------------------


def test_a_spent_budget_stops_the_investigation() -> None:
    clock = WallClock("inv-1", budget_seconds=0.0)
    assert clock.is_exhausted
    with pytest.raises(InvestigationTimeoutError) as caught:
        clock.check()
    assert caught.value.investigation_id == "inv-1"


def test_a_fresh_budget_permits_the_full_step_timeout() -> None:
    clock = WallClock("inv-2", budget_seconds=900.0)
    clock.check()
    assert clock.bounded(180.0) == pytest.approx(180.0, abs=1.0)


def test_a_nearly_spent_budget_shrinks_the_step_timeout() -> None:
    """A step given 180s when 20 remain would overrun the investigation budget by 160."""
    clock = WallClock("inv-3", budget_seconds=900.0)
    clock.started_at -= 890.0
    assert 0.1 < clock.bounded(180.0) <= 10.0


def test_a_bounded_timeout_is_never_zero() -> None:
    """Zero would make the operation fail before it was attempted, which reports nothing."""
    clock = WallClock("inv-4", budget_seconds=1.0)
    clock.started_at -= 100.0
    assert clock.bounded(180.0) > 0.0


def test_the_default_timeouts_nest_correctly() -> None:
    """Each layer must be larger than what it contains, or the inner one never fires."""
    timeouts = Timeouts()
    assert timeouts.tool < timeouts.llm < timeouts.agent_step < timeouts.investigation


# --- concurrency limits --------------------------------------------------------------------


async def test_a_limiter_admits_up_to_its_limit_concurrently() -> None:
    limiter = Limiter("test", limit=2)
    observed: list[int] = []

    async def hold() -> None:
        async with limiter.hold():
            observed.append(limiter.limit - limiter.available)
            await asyncio.sleep(0.02)

    await asyncio.gather(*(hold() for _ in range(6)))

    assert limiter.peak_in_flight == 2
    assert max(observed) == 2


async def test_a_saturated_limiter_rejects_rather_than_hangs() -> None:
    """A plain `async with semaphore` turns a capacity problem into a hang.

    The investigation does not fail, it simply never finishes - and its wall-clock budget is
    spent queueing rather than working.
    """
    limiter = Limiter("tight", limit=1, acquire_timeout=0.05)

    async def occupy() -> None:
        async with limiter.hold():
            await asyncio.sleep(0.5)

    holder = asyncio.create_task(occupy())
    await asyncio.sleep(0.05)

    with pytest.raises(CapacityError) as caught:
        async with limiter.hold():
            pass  # pragma: no cover - the acquire above must fail

    assert caught.value.resource == "tight"
    assert limiter.rejections == 1

    holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await holder


async def test_a_slot_is_released_when_the_body_raises() -> None:
    """A leaked slot is a limiter that silently shrinks until nothing can run."""
    limiter = Limiter("leaky", limit=1, acquire_timeout=0.05)

    with pytest.raises(ValueError, match="boom"):
        async with limiter.hold():
            raise ValueError("boom")

    async with limiter.hold():
        assert limiter.available == 0


def test_the_resource_lookup_covers_every_limiter() -> None:
    limits = ConcurrencyLimits()
    for name in ("kpi", "records", "topology", "llm"):
        assert limits.for_resource(name) in limits.all_limiters()
    with pytest.raises(KeyError):
        limits.for_resource("nonexistent")


def test_kpi_queries_are_limited_more_tightly_than_cheap_ones() -> None:
    """The limits encode the cost difference; equal limits would mean they do not."""
    limits = ConcurrencyLimits()
    assert limits.kpi.limit < limits.records.limit < limits.topology.limit
