"""Determinism and output-shape guarantees of the incident generator."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from nettrace.simulator.generator import generate_incident, incident_directory
from nettrace.simulator.scenarios import UnknownScenarioError, scenario_names
from nettrace.simulator.writers import read_jsonl, read_kpis
from tests.conftest import IncidentFactory

#: JSONL and JSON outputs are byte-comparable. Parquet is not: pyarrow writes library
#: metadata into the footer, so it is compared by logical content instead.
BYTE_STABLE_FILES = (
    "alarms.jsonl",
    "logs.jsonl",
    "config_changes.jsonl",
    "topology.json",
    "truth.json",
)


@pytest.mark.parametrize("scenario", scenario_names())
def test_every_scenario_generates_all_six_files(
    scenario: str, incident_factory: IncidentFactory
) -> None:
    summary = incident_factory(scenario)
    for path in summary.paths.all_files():
        assert path.is_file(), f"{path.name} missing"
        assert path.stat().st_size > 0, f"{path.name} is empty"


@pytest.mark.parametrize("scenario", scenario_names())
def test_same_seed_reproduces_identical_output(scenario: str, tmp_path: Path) -> None:
    """The core guarantee: (scenario, seed) fully determines the incident."""
    first = generate_incident(scenario, seed=3, root=tmp_path / "a")
    second = generate_incident(scenario, seed=3, root=tmp_path / "b")

    for name in BYTE_STABLE_FILES:
        left = (first.paths.directory / name).read_bytes()
        right = (second.paths.directory / name).read_bytes()
        assert left == right, f"{name} differs between runs with the same seed"

    pd.testing.assert_frame_equal(read_kpis(first.paths.kpis), read_kpis(second.paths.kpis))


@pytest.mark.parametrize("scenario", scenario_names())
def test_different_seeds_produce_different_incidents(scenario: str, tmp_path: Path) -> None:
    """Seeds must actually vary the incident, or a golden dataset is 60 copies of one case."""
    first = generate_incident(scenario, seed=1, root=tmp_path / "a")
    second = generate_incident(scenario, seed=2, root=tmp_path / "b")

    first_truth = json.loads(first.paths.truth.read_text(encoding="utf-8"))
    second_truth = json.loads(second.paths.truth.read_text(encoding="utf-8"))
    assert first_truth["incident_start"] != second_truth["incident_start"]
    assert first.paths.alarms.read_bytes() != second.paths.alarms.read_bytes()


def test_topology_is_identical_across_scenarios_and_seeds(tmp_path: Path) -> None:
    """The network does not change between incidents, so neither should topology.json."""
    reference = generate_incident("bad_config_push", seed=1, root=tmp_path / "a")
    other_seed = generate_incident("bad_config_push", seed=99, root=tmp_path / "b")
    other_scenario = generate_incident("noise_only", seed=5, root=tmp_path / "c")

    expected = reference.paths.topology.read_bytes()
    assert other_seed.paths.topology.read_bytes() == expected
    assert other_scenario.paths.topology.read_bytes() == expected


def test_regeneration_removes_stale_files(tmp_path: Path) -> None:
    """A leftover file from a previous run must not survive into a fresh incident."""
    summary = generate_incident("bad_config_push", seed=4, root=tmp_path)
    stale = summary.paths.directory / "stale.txt"
    stale.write_text("left over", encoding="utf-8")

    generate_incident("bad_config_push", seed=4, root=tmp_path)
    assert not stale.exists()


def test_unknown_scenario_is_rejected_with_the_available_names(tmp_path: Path) -> None:
    with pytest.raises(UnknownScenarioError, match="available: bad_config_push"):
        generate_incident("does_not_exist", seed=1, root=tmp_path)


def test_incident_directory_is_named_from_scenario_and_seed() -> None:
    assert incident_directory("noise_only", 42, Path("out")) == Path("out/noise_only-42")


@pytest.mark.parametrize("scenario", scenario_names())
def test_truth_records_the_required_fields(
    scenario: str, incident_factory: IncidentFactory
) -> None:
    summary = incident_factory(scenario)
    truth = json.loads(summary.paths.truth.read_text(encoding="utf-8"))

    assert truth["root_cause_type"] == summary.root_cause_type
    assert truth["root_entity"] == summary.root_entity
    assert truth["incident_start"].endswith("Z")
    assert truth["trigger_alarm_id"] == summary.trigger_alarm_id


@pytest.mark.parametrize("scenario", scenario_names())
def test_the_trigger_alarm_exists_in_the_shipped_alarms(
    scenario: str, incident_factory: IncidentFactory
) -> None:
    """The investigation starts from this alarm, so it must be present in the data.

    A gap or an ordering change that dropped the trigger would make the incident
    unopenable while every other check still passed.
    """
    summary = incident_factory(scenario)
    alarm_ids = {record["id"] for record in read_jsonl(summary.paths.alarms)}
    assert summary.trigger_alarm_id in alarm_ids


@pytest.mark.parametrize("scenario", scenario_names())
def test_all_timestamps_are_utc_with_uniform_precision(
    scenario: str, incident_factory: IncidentFactory
) -> None:
    """Noise and scenario records must be indistinguishable by timestamp formatting.

    An earlier version drew noise offsets as fractional minutes, giving noise records
    microsecond precision that scenario records lacked - a signal an agent could exploit to
    separate noise from evidence without reasoning about either.
    """
    summary = incident_factory(scenario)
    fields = (
        (summary.paths.alarms, "raised_at"),
        (summary.paths.logs, "timestamp"),
        (summary.paths.config_changes, "applied_at"),
    )

    for path, field in fields:
        for record in read_jsonl(path):
            value = record[field]
            assert value.endswith("Z"), f"{path.name}:{field} is not UTC Zulu: {value}"
            assert "." not in value, f"{path.name}:{field} has sub-second precision: {value}"


@pytest.mark.parametrize("scenario", scenario_names())
def test_kpi_file_has_the_documented_schema(
    scenario: str, incident_factory: IncidentFactory
) -> None:
    summary = incident_factory(scenario)
    frame = read_kpis(summary.paths.kpis)

    assert list(frame.columns) == ["timestamp", "entity", "metric", "value"]
    assert len(frame) == summary.kpi_sample_count
    assert frame["value"].notna().all()
    assert str(frame["timestamp"].dtype) == "datetime64[ns, UTC]"


@pytest.mark.parametrize("scenario", scenario_names())
def test_every_record_names_a_known_entity(
    scenario: str, incident_factory: IncidentFactory
) -> None:
    """Records must only reference entities that exist in the shipped topology."""
    summary = incident_factory(scenario)
    topology = json.loads(summary.paths.topology.read_text(encoding="utf-8"))
    known = {node["id"] for node in topology["nodes"]}

    for path in (summary.paths.alarms, summary.paths.logs, summary.paths.config_changes):
        for record in read_jsonl(path):
            assert record["entity"] in known, f"{path.name} references unknown {record['entity']}"

    frame = read_kpis(summary.paths.kpis)
    assert set(frame["entity"].unique()) <= known
