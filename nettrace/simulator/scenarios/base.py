"""The contract every fault scenario implements.

A scenario never writes files and never touches the healthy baseline directly. It returns
records to add and KPI samples to *override*, and the generator merges those over the
baseline. Keeping scenarios to a pure "describe the fault" role is what makes the noise
layer provably harmless: noise is applied the same way, through a separate set of overrides
on entities the scenario did not name.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

import networkx as nx

from nettrace.simulator.records import Alarm, ConfigChange, KpiSample, LogRecord, Metric
from nettrace.simulator.window import IncidentWindow

#: Identifies a single KPI measurement. Overrides are keyed by this so the generator can
#: merge scenario and noise deltas onto the baseline without ambiguity.
SampleKey = tuple[str, Metric, datetime]


@dataclass(frozen=True, slots=True)
class GroundTruth:
    """What actually happened, withheld from the agents.

    Written to ``truth.json`` and read only by the evaluation harness, which a test
    enforces: ``tests/unit/test_ground_truth_isolation.py`` fails if ground truth appears
    in any module an agent can reach.
    """

    root_cause_type: str
    root_entity: str | None
    incident_start: datetime
    #: Entities genuinely involved in the fault. The harness measures what share of these
    #: have evidence in the final context, split by whether each one could have been the
    #: cause or was only affected by it.
    relevant_entities: tuple[str, ...]
    #: The alarm that triggers the investigation. This is harness input, not a hint: a real
    #: operator's investigation also begins from a specific alarm.
    trigger_alarm_id: str


@dataclass(frozen=True, slots=True)
class DataGap:
    """A window during which one data source reported nothing for an entity.

    Real collection pipelines lose data: a log shipper restarts, a performance-management
    poller misses a cycle. Gaps are produced by the noise layer and applied by the
    generator, which drops the matching records on the way out.

    A gap is always scoped to entities outside the fault's blast radius. Erasing the
    decisive evidence would make the ground truth underivable, which would be a broken
    incident rather than a hard one.
    """

    source: str
    entities: frozenset[str]
    start: datetime
    end: datetime
    reason: str

    def covers(self, source: str, entity: str, timestamp: datetime) -> bool:
        """Whether this gap suppresses a record."""
        return (
            source == self.source and entity in self.entities and self.start <= timestamp < self.end
        )


@dataclass(slots=True)
class ScenarioResult:
    """Everything one scenario contributes to an incident."""

    truth: GroundTruth
    alarms: list[Alarm] = field(default_factory=list)
    logs: list[LogRecord] = field(default_factory=list)
    config_changes: list[ConfigChange] = field(default_factory=list)
    kpi_overrides: dict[SampleKey, float] = field(default_factory=dict)
    #: Populated by the noise layer, never by a scenario.
    data_gaps: list[DataGap] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ScenarioContext:
    """Inputs available to a scenario.

    The RNG is scenario-private. Noise injection receives a separately seeded generator so
    that adding or removing noise cannot change any scenario value.
    """

    graph: nx.DiGraph
    window: IncidentWindow
    rng: random.Random
    seed: int


@dataclass(frozen=True, slots=True)
class Scenario:
    """A registered fault scenario.

    A plain record holding a callable rather than a class hierarchy: scenarios have no
    state and no shared behaviour to inherit, so a subclass per scenario would add
    indirection without removing any duplication.
    """

    name: str
    description: str
    generate: Callable[[ScenarioContext], ScenarioResult]


def override_series(
    overrides: dict[SampleKey, float],
    entity: str,
    metric: Metric,
    timestamps: Iterable[datetime],
    value_at: Callable[[int, datetime], float],
) -> None:
    """Write *value_at* across *timestamps* into *overrides*, in place.

    Args:
        overrides: Target mapping, mutated.
        entity: Entity whose metric is being overridden.
        metric: Metric to override.
        timestamps: Sampling timestamps to cover.
        value_at: Receives the zero-based index within *timestamps* and the timestamp, and
            returns the replacement value. The index lets a scenario model ramps and
            recoveries without recomputing elapsed time.
    """
    for index, timestamp in enumerate(timestamps):
        overrides[(entity, metric, timestamp)] = round(value_at(index, timestamp), 3)


def apply_overrides(
    samples: Sequence[KpiSample],
    overrides: dict[SampleKey, float],
) -> list[KpiSample]:
    """Return *samples* with any overridden values replaced.

    Raises:
        KeyError: If an override names a sample that does not exist in *samples*. A
            scenario that degrades a metric an entity never reports, or a timestamp outside
            the window, is a bug worth failing loudly on rather than silently ignoring.
    """
    known = {(sample.entity, sample.metric, sample.timestamp) for sample in samples}
    unknown = set(overrides) - known
    if unknown:
        example = sorted(
            f"{entity}/{metric.value}@{ts.isoformat()}" for entity, metric, ts in unknown
        )
        raise KeyError(f"{len(unknown)} override(s) target non-existent samples: {example[:3]}")

    return [
        sample.model_copy(update={"value": overrides[key]})
        if (key := (sample.entity, sample.metric, sample.timestamp)) in overrides
        else sample
        for sample in samples
    ]
