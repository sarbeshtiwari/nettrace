"""Concurrency limits, with a bounded wait to acquire them.

Four analysts run at once, each querying tools and calling a model. Without limits that is
four concurrent Parquet decodes and four concurrent provider calls per investigation, times
however many investigations the worker pool is running - enough to exhaust a connection pool
or a rate limit on a quiet afternoon.

**Acquiring has a deadline.** A plain ``async with semaphore`` waits forever, which converts
a capacity problem into a hang: the investigation does not fail, it simply never finishes, and
its wall-clock budget is spent queueing rather than working. Failing fast turns that into a
recorded gap with a reason attached - which an operator can act on and a report can admit to.

Limits are per *tool kind* rather than global, because the resources differ. KPI queries
decode Parquet and are CPU-bound; alarm and log queries read small JSON files. One shared
limit would either throttle the cheap sources to protect the expensive one, or set the bound
so high that it protects nothing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Final

logger = logging.getLogger(__name__)

#: Concurrent KPI queries. The lowest limit: each one decodes Parquet and holds the result
#: in memory.
KPI_CONCURRENCY: Final = 2

#: Concurrent queries against the small JSON sources.
RECORD_CONCURRENCY: Final = 6

#: Concurrent topology reads. Cheap and cached after the first.
TOPOLOGY_CONCURRENCY: Final = 8

#: Concurrent model calls across the whole process. The binding constraint in practice, since
#: this is what a provider rate limit actually counts.
LLM_CONCURRENCY: Final = 4

#: How long to wait for a slot before giving up.
DEFAULT_ACQUIRE_TIMEOUT: Final = 15.0


class CapacityError(RuntimeError):
    """Raised when a concurrency slot could not be acquired in time.

    Names the resource and the limit, because "the system is busy" is not actionable and
    "the kpi limiter is saturated at 2" is.
    """

    def __init__(self, resource: str, limit: int, waited: float) -> None:
        super().__init__(
            f"could not acquire a {resource} slot within {waited:.0f}s "
            f"(limit {limit}); the system is at capacity"
        )
        self.resource = resource
        self.limit = limit
        self.waited = waited


@dataclass(slots=True)
class Limiter:
    """One bounded resource."""

    name: str
    limit: int
    acquire_timeout: float = DEFAULT_ACQUIRE_TIMEOUT
    _semaphore: asyncio.Semaphore | None = field(default=None, repr=False)

    #: Times a caller failed to get a slot. Exported as a metric: a rising count means the
    #: limit is now the bottleneck rather than a safety net.
    rejections: int = 0
    #: High-water mark of concurrent holders, for sizing the limit from evidence.
    peak_in_flight: int = 0
    _in_flight: int = field(default=0, repr=False)

    def _get(self) -> asyncio.Semaphore:
        # Created lazily: a semaphore binds to the running event loop, and building it at
        # import time would tie it to whichever loop happened to exist then - which in tests
        # is a loop that no longer exists.
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.limit)
        return self._semaphore

    @property
    def available(self) -> int:
        """Slots not currently held."""
        return max(0, self.limit - self._in_flight)

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        """Hold a slot for the duration of the block.

        Raises:
            CapacityError: If no slot became free within the acquire timeout.
        """
        semaphore = self._get()
        try:
            async with asyncio.timeout(self.acquire_timeout):
                await semaphore.acquire()
        except TimeoutError as exc:
            self.rejections += 1
            logger.warning(
                "%s limiter saturated: %s slots, %s waiting callers rejected so far",
                self.name,
                self.limit,
                self.rejections,
            )
            raise CapacityError(self.name, self.limit, self.acquire_timeout) from exc

        self._in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self._in_flight)
        try:
            yield
        finally:
            self._in_flight -= 1
            semaphore.release()


@dataclass(slots=True)
class ConcurrencyLimits:
    """The limiters one process shares.

    Held on the orchestrator's dependencies rather than as module globals, so a test can
    construct tight limits and observe the rejection rather than inheriting whatever the
    last test left behind.
    """

    kpi: Limiter = field(default_factory=lambda: Limiter("kpi", KPI_CONCURRENCY))
    records: Limiter = field(default_factory=lambda: Limiter("records", RECORD_CONCURRENCY))
    topology: Limiter = field(default_factory=lambda: Limiter("topology", TOPOLOGY_CONCURRENCY))
    llm: Limiter = field(default_factory=lambda: Limiter("llm", LLM_CONCURRENCY))

    def all_limiters(self) -> tuple[Limiter, ...]:
        return (self.kpi, self.records, self.topology, self.llm)

    def for_resource(self, resource: str) -> Limiter:
        """The limiter for a named resource.

        A lookup rather than ``getattr``, so a typo in a caller is a ``KeyError`` naming the
        resource rather than an ``AttributeError`` naming the dataclass - and so the set of
        valid names is readable in one place.
        """
        return {
            "kpi": self.kpi,
            "records": self.records,
            "topology": self.topology,
            "llm": self.llm,
        }[resource]

    def total_rejections(self) -> int:
        """Rejections across every limiter, for a single health signal."""
        return sum(limiter.rejections for limiter in self.all_limiters())
