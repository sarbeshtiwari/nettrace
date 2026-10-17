"""Noise must be present, realistic, and incapable of changing the ground truth."""

from __future__ import annotations

import random
from pathlib import Path

import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from nettrace.simulator.generator import generate_incident
from nettrace.simulator.noise import UNRELATED_ALARM_COUNT, inject_noise
from nettrace.simulator.scenarios import get_scenario, scenario_names
from nettrace.simulator.topology import ancestors_of, build_topology
from nettrace.simulator.window import build_window
from nettrace.simulator.writers import read_jsonl, read_kpis, read_truth
from tests.conftest import IncidentFactory

FAULT_SCENARIOS = [name for name in scenario_names() if name != "noise_only"]


@pytest.mark.parametrize("scenario", scenario_names())
def test_noise_does_not_change_the_ground_truth(scenario: str, tmp_path: Path) -> None:
    """The project's central noise guarantee, asserted directly.

    Generating with and without noise must yield byte-identical ``truth.json``. If this
    fails, every evaluation number in milestone 5 is measuring a moving target.
    """
    noisy = generate_incident(scenario, seed=21, root=tmp_path / "noisy", with_noise=True)
    clean = generate_incident(scenario, seed=21, root=tmp_path / "clean", with_noise=False)
    assert noisy.paths.truth.read_bytes() == clean.paths.truth.read_bytes()


@pytest.mark.parametrize("scenario", FAULT_SCENARIOS)
def test_noise_leaves_scenario_kpi_values_untouched(scenario: str, tmp_path: Path) -> None:
    """Every KPI sample inside the blast radius must be identical with and without noise.

    This is stronger than the ground-truth check: it proves the *evidence* an investigator
    reasons from is unperturbed, not merely the answer key.
    """
    noisy = generate_incident(scenario, seed=21, root=tmp_path / "noisy", with_noise=True)
    clean = generate_incident(scenario, seed=21, root=tmp_path / "clean", with_noise=False)

    relevant = set(read_truth(clean.paths.truth)["relevant_entities"])
    assert relevant

    def relevant_samples(path: Path) -> pd.DataFrame:
        frame = read_kpis(path)
        return (
            frame[frame.entity.isin(relevant)]
            .sort_values(["entity", "metric", "timestamp"])
            .reset_index(drop=True)
        )

    pd.testing.assert_frame_equal(
        relevant_samples(noisy.paths.kpis),
        relevant_samples(clean.paths.kpis),
    )


@pytest.mark.parametrize("scenario", scenario_names())
def test_noise_adds_records_on_top_of_the_scenario(scenario: str, tmp_path: Path) -> None:
    """Noise must actually be injected, not silently skipped."""
    noisy = generate_incident(scenario, seed=21, root=tmp_path / "noisy", with_noise=True)
    clean = generate_incident(scenario, seed=21, root=tmp_path / "clean", with_noise=False)

    assert noisy.alarm_count >= clean.alarm_count + UNRELATED_ALARM_COUNT
    assert noisy.log_count > clean.log_count
    assert noisy.config_change_count == clean.config_change_count + 1, "exactly one red herring"


@pytest.mark.parametrize("scenario", FAULT_SCENARIOS)
def test_the_red_herring_sits_outside_the_blast_radius(
    scenario: str, incident_factory: IncidentFactory
) -> None:
    """A change on a related entity would be real evidence, not a distractor."""
    summary = incident_factory(scenario)
    truth = read_truth(summary.paths.truth)
    graph = build_topology()

    protected = set(truth["relevant_entities"])
    for entity in tuple(protected):
        protected.update(ancestors_of(graph, entity))

    changes = read_jsonl(summary.paths.config_changes)
    outsiders = [c for c in changes if c["entity"] not in protected]
    assert len(outsiders) == 1, "there should be exactly one unrelated configuration change"


@pytest.mark.parametrize("scenario", FAULT_SCENARIOS)
def test_unrelated_alarms_avoid_the_blast_radius_and_its_ancestors(
    scenario: str, incident_factory: IncidentFactory
) -> None:
    """Noise alarms must not land upstream of the fault.

    An alarm on the parent link of a failed site is not incidental - it would point at a
    different root cause and make the labelled answer wrong.
    """
    summary = incident_factory(scenario)
    truth = read_truth(summary.paths.truth)
    graph = build_topology()

    protected = set(truth["relevant_entities"])
    for entity in tuple(protected):
        protected.update(ancestors_of(graph, entity))

    benign_types = {
        "temperature_high",
        "license_expiry_warning",
        "clock_drift_detected",
        "fan_speed_degraded",
        "backhaul_jitter_notice",
        "software_patch_available",
    }
    for alarm in read_jsonl(summary.paths.alarms):
        if alarm["alarm_type"] in benign_types:
            assert alarm["entity"] not in protected


@pytest.mark.parametrize("scenario", scenario_names())
def test_a_data_gap_is_present_in_at_least_one_source(scenario: str, tmp_path: Path) -> None:
    """Every incident ships with KPI samples missing, as a real pipeline would.

    Asserted on the KPI source specifically because it is the one guaranteed to be gapped;
    log gaps are probabilistic and too sparse to assert per seed.
    """
    noisy = generate_incident(scenario, seed=21, root=tmp_path / "noisy", with_noise=True)
    clean = generate_incident(scenario, seed=21, root=tmp_path / "clean", with_noise=False)

    assert noisy.kpi_sample_count < clean.kpi_sample_count, "no KPI samples were suppressed"


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(seed=st.integers(min_value=0, max_value=10_000))
def test_noise_never_touches_protected_entities_for_any_seed(seed: int) -> None:
    """Property: across seeds, noise KPI overrides and the scenario's never collide.

    Checked against the in-memory result rather than the written files so that many seeds
    can be examined without the cost of Parquet round-trips.
    """
    from nettrace.simulator.scenarios.base import ScenarioContext

    graph = build_topology()
    window = build_window(seed)
    scenario = get_scenario("site_power_failure")

    context = ScenarioContext(graph=graph, window=window, rng=random.Random(seed), seed=seed)
    result = scenario.generate(context)
    scenario_keys = set(result.kpi_overrides)

    inject_noise(result, context, rng=random.Random(seed ^ 0x9E3779B9))
    noise_keys = set(result.kpi_overrides) - scenario_keys

    protected = set(result.truth.relevant_entities)
    for entity in tuple(protected):
        protected.update(ancestors_of(graph, entity))

    touched_by_noise = {entity for entity, _metric, _timestamp in noise_keys}
    assert not touched_by_noise & protected
