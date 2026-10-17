"""Shared test fixtures.

Generating an incident writes roughly 17,000 KPI samples through Parquet, which is fast
enough to do often but not fast enough to do once per assertion. Read-only tests share
cached incidents through :func:`incident_factory`; tests that genuinely need two separate
generation runs (determinism, stale-file cleanup) create their own with ``tmp_path``.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from nettrace.simulator.generator import IncidentSummary, generate_incident

#: Seed used wherever a test needs "some incident" rather than a specific one.
DEFAULT_TEST_SEED = 6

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
