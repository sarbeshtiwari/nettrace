"""Shared test fixtures.

Generating an incident writes roughly 17,000 KPI samples through Parquet, which is fast
enough to do often but not fast enough to do once per assertion. Read-only tests share
cached incidents through :func:`incident_factory`; tests that genuinely need two separate
generation runs (determinism, stale-file cleanup) create their own with ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable

import pytest

from nettrace.simulator.generator import IncidentSummary, generate_incident

#: Seed used wherever a test needs "some incident" rather than a specific one.
DEFAULT_TEST_SEED = 6


@pytest.fixture(scope="session")
def event_loop_policy() -> asyncio.AbstractEventLoopPolicy:
    """Run async tests on a loop psycopg can use.

    LangGraph's PostgreSQL checkpointer goes through psycopg's async driver, which refuses
    Windows' default ProactorEventLoop. Without this the worker-recovery tests fail on a
    Windows host with an error about event loops rather than about anything under test -
    while passing in CI, which runs Linux.
    """
    if sys.platform == "win32":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


IncidentFactory = Callable[..., IncidentSummary]


@pytest.fixture(scope="session")
def incident_factory(tmp_path_factory: pytest.TempPathFactory) -> IncidentFactory:
    """Return a cached incident generator.

    Incidents are keyed by scenario, seed and noise setting, so repeated requests for the
    same incident reuse one generation run.
    """
    root = tmp_path_factory.mktemp("incidents")
    cache: dict[tuple[str, int, bool], IncidentSummary] = {}

    def make(
        scenario: str,
        seed: int = DEFAULT_TEST_SEED,
        *,
        with_noise: bool = True,
    ) -> IncidentSummary:
        key = (scenario, seed, with_noise)
        if key not in cache:
            subdirectory = root / ("noisy" if with_noise else "clean")
            cache[key] = generate_incident(scenario, seed, root=subdirectory, with_noise=with_noise)
        return cache[key]

    return make
