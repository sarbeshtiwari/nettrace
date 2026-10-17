"""Registry of the fault scenarios the simulator can generate.

Scenarios are registered explicitly rather than discovered by scanning the package. An
explicit list means a typo in a module name fails at import time, the available scenarios
are readable in one place, and nothing is imported that the registry does not name.
"""

from __future__ import annotations

from nettrace.simulator.scenarios import (
    bad_config_push,
    capacity_overload,
    expired_certificate,
    link_flapping,
    noise_only,
    site_power_failure,
)
from nettrace.simulator.scenarios.base import Scenario

_REGISTERED: tuple[Scenario, ...] = (
    bad_config_push.SCENARIO,
    link_flapping.SCENARIO,
    site_power_failure.SCENARIO,
    capacity_overload.SCENARIO,
    expired_certificate.SCENARIO,
    noise_only.SCENARIO,
)

SCENARIOS: dict[str, Scenario] = {scenario.name: scenario for scenario in _REGISTERED}


class UnknownScenarioError(KeyError):
    """Raised when a scenario name is not registered."""


def get_scenario(name: str) -> Scenario:
    """Look up a scenario by name.

    Raises:
        UnknownScenarioError: If *name* is not registered, listing what is available.
    """
    try:
        return SCENARIOS[name]
    except KeyError as exc:
        available = ", ".join(sorted(SCENARIOS))
        raise UnknownScenarioError(f"unknown scenario {name!r}; available: {available}") from exc


def scenario_names() -> list[str]:
    """Registered scenario names, sorted."""
    return sorted(SCENARIOS)
