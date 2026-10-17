"""Incident generation: baseline, then scenario, then noise, then files.

The generator owns the only mutable ordering decisions in the simulator, so determinism is
enforced here rather than trusted to each scenario:

* the healthy baseline is a pure function of the network and the window;
* scenario deltas are applied by sample key, never by position;
* noise draws from its own RNG stream so it cannot shift a scenario value;
* records are sorted before writing.

Together those give the guarantee the project rests on: the same ``(scenario, seed)``
produces the same incident, and noise never changes the ground truth.
"""

from __future__ import annotations

import random
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

from nettrace.simulator.kpi_baseline import baseline_samples
from nettrace.simulator.noise import inject_noise
from nettrace.simulator.scenarios import get_scenario
from nettrace.simulator.scenarios.base import DataGap, ScenarioContext, apply_overrides
from nettrace.simulator.topology import build_topology, write_topology
from nettrace.simulator.window import build_window
from nettrace.simulator.writers import write_jsonl, write_kpis, write_truth

#: Default location for generated incidents, relative to the repository root.
DEFAULT_DATA_ROOT: Final = Path("nettrace/simulator/data/incidents")

#: Mixed into the seed to derive the noise RNG. Any constant works; what matters is that
#: the noise stream is distinct from the scenario stream and still derived from the seed.
_NOISE_SEED_SALT: Final = 0x9E3779B9


@dataclass(frozen=True, slots=True)
class IncidentPaths:
    """Where a generated incident's files live."""

    directory: Path

    @property
    def alarms(self) -> Path:
        return self.directory / "alarms.jsonl"

    @property
    def logs(self) -> Path:
        return self.directory / "logs.jsonl"

    @property
    def kpis(self) -> Path:
        return self.directory / "kpis.parquet"

    @property
    def config_changes(self) -> Path:
        return self.directory / "config_changes.jsonl"

    @property
    def topology(self) -> Path:
        return self.directory / "topology.json"

    @property
    def truth(self) -> Path:
        return self.directory / "truth.json"

    def all_files(self) -> tuple[Path, ...]:
        return (
            self.alarms,
            self.logs,
            self.kpis,
            self.config_changes,
            self.topology,
            self.truth,
        )


@dataclass(frozen=True, slots=True)
class IncidentSummary:
    """What a generation run produced, for CLI output and tests."""

    scenario: str
    seed: int
    paths: IncidentPaths
    alarm_count: int
    log_count: int
    config_change_count: int
    kpi_sample_count: int
    root_cause_type: str
    root_entity: str | None
    trigger_alarm_id: str


def incident_directory(scenario: str, seed: int, root: Path = DEFAULT_DATA_ROOT) -> Path:
    """Directory an incident for *scenario* and *seed* is written to."""
    return root / f"{scenario}-{seed}"


def _suppressed(gaps: Sequence[DataGap], source: str, entity: str, timestamp: datetime) -> bool:
    """Whether any gap removes this record from the shipped data."""
    return any(gap.covers(source, entity, timestamp) for gap in gaps)


def generate_incident(
    scenario_name: str,
    seed: int,
    *,
    root: Path = DEFAULT_DATA_ROOT,
    with_noise: bool = True,
) -> IncidentSummary:
    """Generate one incident and write it to disk.

    Args:
        scenario_name: A registered scenario name.
        seed: Determines the incident timing, the fault target and the noise.
        root: Directory incidents are written beneath.
        with_noise: Disabled only by tests that assert noise does not affect ground truth.

    Returns:
        A summary of what was written.

    Raises:
        UnknownScenarioError: If *scenario_name* is not registered.
    """
    scenario = get_scenario(scenario_name)
    graph = build_topology()
    window = build_window(seed)

    context = ScenarioContext(
        graph=graph,
        window=window,
        rng=random.Random(seed),
        seed=seed,
    )
    result = scenario.generate(context)

    if with_noise:
        inject_noise(result, context, rng=random.Random(seed ^ _NOISE_SEED_SALT))

    samples = apply_overrides(baseline_samples(graph, window), result.kpi_overrides)

    # Stable record ordering. Sorting by timestamp matches how an operator would receive
    # these feeds; the identifier tiebreak keeps records with identical timestamps in a
    # fixed order rather than whichever the scenario happened to emit first.
    alarms = sorted(result.alarms, key=lambda alarm: (alarm.raised_at, alarm.id))
    logs = sorted(result.logs, key=lambda log: (log.timestamp, log.id))
    config_changes = sorted(
        result.config_changes, key=lambda change: (change.applied_at, change.id)
    )

    if result.data_gaps:
        logs = [
            log
            for log in logs
            if not _suppressed(result.data_gaps, "log", log.entity, log.timestamp)
        ]
        samples = [
            sample
            for sample in samples
            if not _suppressed(result.data_gaps, "kpi", sample.entity, sample.timestamp)
        ]

    directory = incident_directory(scenario_name, seed, root)
    if directory.exists():
        # Regenerating must not leave stale files from a previous run behind.
        shutil.rmtree(directory)
    directory.mkdir(parents=True)

    paths = IncidentPaths(directory)
    write_jsonl(paths.alarms, alarms)
    write_jsonl(paths.logs, logs)
    write_jsonl(paths.config_changes, config_changes)
    write_kpis(paths.kpis, samples)
    write_topology(graph, paths.topology)
    write_truth(paths.truth, result.truth)

    return IncidentSummary(
        scenario=scenario_name,
        seed=seed,
        paths=paths,
        alarm_count=len(alarms),
        log_count=len(logs),
        config_change_count=len(config_changes),
        kpi_sample_count=len(samples),
        root_cause_type=result.truth.root_cause_type,
        root_entity=result.truth.root_entity,
        trigger_alarm_id=result.truth.trigger_alarm_id,
    )
