"""Noise injected into every generated incident.

A clean incident is not a useful test. Real investigations arrive with unrelated alarms
firing elsewhere, a plausible but innocent configuration change competing for attention,
missing data where a collector hiccuped, and KPI wobble that means nothing. An investigator
that scores well only on clean data has not been tested.

The hard constraint is that **noise must never change the ground truth**. Two design
choices enforce it rather than merely intending it:

* Noise draws from its own RNG stream, seeded separately from the scenario's. Adding or
  removing noise therefore cannot shift a single scenario value.
* Noise only ever touches entities outside the fault's blast radius, which the scenario
  declares in ``GroundTruth.relevant_entities``.

``tests/unit/test_noise.py`` asserts the resulting property directly: generating with and
without noise yields identical ``truth.json``.
"""

from __future__ import annotations

import random
from datetime import timedelta
from typing import Final

from nettrace.simulator.ids import EntityKind
from nettrace.simulator.kpi_baseline import baseline_value
from nettrace.simulator.records import (
    Alarm,
    ConfigChange,
    LogLevel,
    LogRecord,
    Metric,
    Severity,
)
from nettrace.simulator.scenarios.base import DataGap, ScenarioContext, ScenarioResult
from nettrace.simulator.topology import ancestors_of, nodes_of_kind

#: Unrelated alarms per incident.
UNRELATED_ALARM_COUNT: Final = 5

#: Unrelated log lines per incident.
UNRELATED_LOG_COUNT: Final = 12

#: Cells whose KPIs wobble harmlessly.
FLUCTUATING_CELL_COUNT: Final = 6

#: Benign alarms that routinely fire in a live network and explain nothing on their own.
_BENIGN_ALARMS: Final = (
    ("temperature_high", Severity.WARNING, "Cabinet temperature above advisory threshold"),
    ("license_expiry_warning", Severity.MINOR, "Feature license expires in 30 days"),
    ("clock_drift_detected", Severity.MINOR, "NTP offset exceeded 50ms"),
    ("fan_speed_degraded", Severity.WARNING, "Cooling fan running below nominal speed"),
    ("backhaul_jitter_notice", Severity.MINOR, "Jitter briefly exceeded advisory level"),
    ("software_patch_available", Severity.WARNING, "Recommended patch not yet applied"),
)

_BENIGN_LOGS: Final = (
    ("ran.cell_manager", LogLevel.INFO, "Periodic configuration audit completed"),
    ("ran.scheduler", LogLevel.INFO, "Scheduler statistics flushed"),
    ("transport.bfd", LogLevel.INFO, "BFD session keepalive exchanged"),
    ("om.collector", LogLevel.WARN, "Performance counter batch retried once"),
    ("ran.handover", LogLevel.INFO, "Handover success ratio within target"),
    ("om.inventory", LogLevel.INFO, "Inventory synchronisation finished"),
)

#: Innocent configuration changes. Exactly one is injected per incident as a red herring:
#: it lands near the incident start on an unrelated entity, so temporal proximity alone is
#: not enough to convict it.
_RED_HERRING_CHANGES: Final = (
    ("logging_profile", "log_level", "info", "debug", "Increase logging verbosity"),
    ("neighbour_relations", "max_neighbours", "16", "24", "Expand neighbour list"),
    ("scheduler_policy", "scheduling_weight", "0.5", "0.6", "Tune scheduler weighting"),
    ("handover_policy", "a3_offset_db", "3", "2", "Adjust handover offset"),
)


def inject_noise(
    result: ScenarioResult,
    context: ScenarioContext,
    rng: random.Random,
) -> None:
    """Add noise to *result* in place.

    Args:
        result: The scenario's output, mutated.
        context: Topology and window for the incident.
        rng: Noise-only random generator, seeded independently of the scenario's.
    """
    protected = _protected_entities(result, context)
    unrelated_cells = [
        cell for cell in nodes_of_kind(context.graph, EntityKind.CELL) if cell not in protected
    ]
    unrelated_sites = [
        site for site in nodes_of_kind(context.graph, EntityKind.SITE) if site not in protected
    ]

    _add_unrelated_alarms(result, context, rng, unrelated_cells + unrelated_sites)
    _add_unrelated_logs(result, context, rng, unrelated_cells)
    _add_red_herring_change(result, context, rng, unrelated_sites)
    _add_kpi_fluctuations(result, context, rng, unrelated_cells)
    _add_data_gap(result, context, rng, unrelated_cells)


def _protected_entities(result: ScenarioResult, context: ScenarioContext) -> set[str]:
    """Entities noise must leave alone.

    This is the scenario's declared blast radius plus every entity upstream of it. Upstream
    entities matter because an investigator reasons along the dependency chain: a stray
    alarm on the parent link of a failed site would be a genuine, not incidental,
    distractor — it would point at a different root cause.
    """
    protected = set(result.truth.relevant_entities)
    for entity in tuple(protected):
        if entity in context.graph:
            protected.update(ancestors_of(context.graph, entity))
    if result.truth.root_entity is not None:
        protected.add(result.truth.root_entity)
    return protected


def _jittered(context: ScenarioContext, rng: random.Random) -> timedelta:
    """A whole-second offset somewhere in the window.

    Resolution is deliberately whole seconds, matching what scenarios emit. An earlier
    version drew fractional minutes, which gave noise records microsecond precision while
    scenario records had none - an agent could then separate signal from noise by looking
    at timestamp precision rather than at the evidence.
    """
    span_seconds = int((context.window.end - context.window.start).total_seconds())
    return timedelta(seconds=rng.randrange(span_seconds))


def _add_unrelated_alarms(
    result: ScenarioResult,
    context: ScenarioContext,
    rng: random.Random,
    candidates: list[str],
) -> None:
    for entity in rng.sample(candidates, k=min(UNRELATED_ALARM_COUNT, len(candidates))):
        alarm_type, severity, text = rng.choice(_BENIGN_ALARMS)
        result.alarms.append(
            Alarm.create(
                entity=entity,
                alarm_type=alarm_type,
                severity=severity,
                raised_at=context.window.start + _jittered(context, rng),
                text=text,
            )
        )


def _add_unrelated_logs(
    result: ScenarioResult,
    context: ScenarioContext,
    rng: random.Random,
    candidates: list[str],
) -> None:
    for _ in range(UNRELATED_LOG_COUNT):
        entity = rng.choice(candidates)
        component, level, message = rng.choice(_BENIGN_LOGS)
        result.logs.append(
            LogRecord.create(
                entity=entity,
                timestamp=context.window.start + _jittered(context, rng),
                level=level,
                component=component,
                message=message,
            )
        )


def _add_red_herring_change(
    result: ScenarioResult,
    context: ScenarioContext,
    rng: random.Random,
    candidates: list[str],
) -> None:
    """Add exactly one innocent configuration change close to the incident start."""
    entity = rng.choice(candidates)
    change_type, parameter, before, after, summary = rng.choice(_RED_HERRING_CHANGES)
    # Within ten minutes either side of the fault: close enough to look suspicious to a
    # correlation-by-timestamp heuristic, on an entity with no dependency on the fault.
    applied_at = context.window.incident_start + timedelta(seconds=rng.randrange(-600, 601))
    result.config_changes.append(
        ConfigChange.create(
            entity=entity,
            applied_at=applied_at,
            change_type=change_type,
            parameter=parameter,
            value_before=before,
            value_after=after,
            author=rng.choice(("r.menon", "a.khan", "s.gupta")),
            change_ticket=f"CHG-{rng.randint(10000, 99999)}",
        )
    )
    result.logs.append(
        LogRecord.create(
            entity=entity,
            timestamp=applied_at + timedelta(seconds=rng.randint(5, 90)),
            level=LogLevel.INFO,
            component="om.provisioning",
            message=f"{summary} applied successfully",
            attributes={"parameter": parameter, "value": after},
        )
    )


def _add_kpi_fluctuations(
    result: ScenarioResult,
    context: ScenarioContext,
    rng: random.Random,
    candidates: list[str],
) -> None:
    """Perturb unrelated cells within healthy bounds.

    The perturbation is bounded well below the thresholds a KPI analyst looks for, so these
    cells remain genuinely healthy — they are a precision test, not a second fault.
    """
    for cell in rng.sample(candidates, k=min(FLUCTUATING_CELL_COUNT, len(candidates))):
        metric = rng.choice((Metric.PRB_UTILIZATION_PCT, Metric.THROUGHPUT_MBPS))
        start_index = rng.randrange(0, max(1, len(context.window.samples()) - 6))
        affected = context.window.samples()[start_index : start_index + rng.randint(2, 6)]
        scale = rng.uniform(1.08, 1.25) if rng.random() < 0.5 else rng.uniform(0.78, 0.92)
        for timestamp in affected:
            key = (cell, metric, timestamp)
            if key in result.kpi_overrides:
                # Never overwrite a scenario value. Entities are already disjoint, so this
                # is a guard against a future scenario widening its blast radius without
                # updating relevant_entities.
                continue
            healthy = baseline_value(context.graph, cell, metric, timestamp)
            bounded = (
                min(healthy * scale, 82.0)
                if metric is Metric.PRB_UTILIZATION_PCT
                else healthy * scale
            )
            result.kpi_overrides[key] = round(bounded, 3)


def _add_data_gap(
    result: ScenarioResult,
    context: ScenarioContext,
    rng: random.Random,
    candidates: list[str],
) -> None:
    """Suppress data for a handful of unrelated entities.

    A KPI gap is always injected and a log gap sometimes. The asymmetry is deliberate:
    KPI samples are dense, so a gap in them is reliably observable, whereas logs are sparse
    enough that a half-hour window on four cells frequently covers no records at all. An
    earlier version picked one source at random and, for some seeds, produced an incident
    with no missing data despite claiming otherwise.

    Gaps are scoped away from the fault on purpose: a gap over the decisive evidence would
    make the incident unsolvable rather than merely hard, and the ground truth would no
    longer be derivable from the data shipped.
    """
    kpi_entities = frozenset(rng.sample(candidates, k=min(4, len(candidates))))
    kpi_start = context.window.start + timedelta(minutes=rng.randrange(0, 180, 5))
    result.data_gaps.append(
        DataGap(
            source="kpi",
            entities=kpi_entities,
            start=kpi_start,
            end=kpi_start + timedelta(minutes=rng.choice((20, 25, 30, 45))),
            reason="performance management collector restart",
        )
    )

    if rng.random() < 0.5:
        log_start = context.window.start + timedelta(minutes=rng.randrange(0, 180, 5))
        result.data_gaps.append(
            DataGap(
                source="log",
                entities=frozenset(rng.sample(candidates, k=min(6, len(candidates)))),
                start=log_start,
                end=log_start + timedelta(minutes=rng.choice((30, 45, 60))),
                reason="log shipper outage",
            )
        )
