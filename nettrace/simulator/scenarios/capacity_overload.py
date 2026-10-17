"""Scenario 4: a cell runs out of capacity. Nothing is broken.

This scenario exists to test a specific failure mode of incident investigators: reaching
for a *fault* when the data shows a *limit*. There is no configuration change, no hardware
alarm, no power event and no transport problem anywhere near the affected cell. Demand
simply exceeded what the cell can serve.

The evidence signature is distinctive if read carefully. Utilisation sits above 90%,
latency climbs, active users keep rising - and throughput *flattens* instead of rising with
them. A saturated cell serving its maximum is the opposite of a failing cell serving
nothing, and availability stays high throughout.

The fault is seeded during the busy hour so the overload is a plausible consequence of
demand rather than an arbitrary jump.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from nettrace.simulator.ids import EntityKind, site_of_cell
from nettrace.simulator.kpi_baseline import baseline_value
from nettrace.simulator.records import (
    Alarm,
    LogLevel,
    LogRecord,
    Metric,
    Severity,
)
from nettrace.simulator.scenarios.base import (
    GroundTruth,
    SampleKey,
    Scenario,
    ScenarioContext,
    ScenarioResult,
    override_series,
)
from nettrace.simulator.topology import nodes_of_kind

NAME = "capacity_overload"
DESCRIPTION = "Demand exceeds a cell's capacity: utilisation passes 90% with no underlying fault"

#: Utilisation the cell saturates at. Above the 90% threshold a KPI analyst watches for.
_SATURATION_PCT = 96.5

#: Throughput ceiling as a fraction of the cell's clean busy-hour baseline. The cell is
#: serving everything it can; extra demand turns into latency, not bits.
_THROUGHPUT_CEILING_FACTOR = 1.12


def generate(context: ScenarioContext) -> ScenarioResult:
    """Build the capacity-overload incident."""
    graph = context.graph
    window = context.window

    # The widest-bandwidth band carries the most traffic, so saturating an n78 cell is the
    # most plausible target.
    candidates = [
        cell for cell in nodes_of_kind(graph, EntityKind.CELL) if graph.nodes[cell]["band"] == "n78"
    ]
    cell = context.rng.choice(candidates)
    site = site_of_cell(cell)

    t0 = window.incident_start
    overload = window.after_incident()

    trigger = Alarm.create(
        entity=cell,
        alarm_type="prb_utilization_high",
        severity=Severity.MAJOR,
        raised_at=t0 + timedelta(minutes=6, seconds=22),
        text="PRB utilisation sustained above 90%",
    )
    alarms = [
        trigger,
        Alarm.create(
            entity=cell,
            alarm_type="user_plane_congestion",
            severity=Severity.MINOR,
            raised_at=t0 + timedelta(minutes=11, seconds=5),
            text="User plane latency degraded under sustained load",
        ),
        Alarm.create(
            entity=cell,
            alarm_type="admission_control_rejections",
            severity=Severity.MINOR,
            raised_at=t0 + timedelta(minutes=18, seconds=47),
            text="Bearer admission requests rejected due to insufficient resources",
        ),
    ]

    logs = [
        LogRecord.create(
            entity=cell,
            timestamp=t0 + timedelta(minutes=4, seconds=51),
            level=LogLevel.WARN,
            component="ran.scheduler",
            message="Resource block allocation saturated",
            attributes={"allocated_prb_ratio": "0.96"},
        ),
        LogRecord.create(
            entity=cell,
            timestamp=t0 + timedelta(minutes=9, seconds=33),
            level=LogLevel.WARN,
            component="ran.admission",
            message="Admission control rejecting new bearers",
            attributes={"reason": "insufficient_prb"},
        ),
        LogRecord.create(
            entity=cell,
            timestamp=t0 + timedelta(minutes=16, seconds=12),
            level=LogLevel.INFO,
            component="ran.cell_manager",
            message="Radio unit health check passed",
            attributes={"hardware_status": "ok"},
        ),
    ]

    overrides: dict[SampleKey, float] = {}
    _saturate(context, overrides, cell, overload)

    truth = GroundTruth(
        root_cause_type=NAME,
        root_entity=cell,
        incident_start=t0,
        relevant_entities=(cell, site),
        trigger_alarm_id=trigger.id,
    )
    return ScenarioResult(truth=truth, alarms=alarms, logs=logs, kpi_overrides=overrides)


def _saturate(
    context: ScenarioContext,
    overrides: dict[SampleKey, float],
    cell: str,
    timestamps: list[datetime],
) -> None:
    """Drive the cell into saturation while leaving availability healthy."""
    ramp = 4  # samples over which demand builds, roughly twenty minutes

    override_series(
        overrides,
        cell,
        Metric.PRB_UTILIZATION_PCT,
        timestamps,
        lambda index, timestamp: _ramp_to(
            baseline_value(context.graph, cell, Metric.PRB_UTILIZATION_PCT, timestamp),
            _SATURATION_PCT,
            index,
            ramp,
        ),
    )
    override_series(
        overrides,
        cell,
        Metric.ACTIVE_USERS,
        timestamps,
        # Demand keeps climbing past the point the cell can serve it. This is the signal
        # that separates overload from failure: users are present, not absent.
        lambda index, timestamp: baseline_value(context.graph, cell, Metric.ACTIVE_USERS, timestamp)
        * (1 + 1.4 * min(index / ramp, 1.0)),
    )
    override_series(
        overrides,
        cell,
        Metric.THROUGHPUT_MBPS,
        timestamps,
        # Throughput flattens at the cell's ceiling instead of following demand upwards.
        lambda index, timestamp: baseline_value(
            context.graph, cell, Metric.THROUGHPUT_MBPS, timestamp
        )
        * min(1 + 0.4 * min(index / ramp, 1.0), _THROUGHPUT_CEILING_FACTOR),
    )
    override_series(
        overrides,
        cell,
        Metric.LATENCY_MS,
        timestamps,
        lambda index, timestamp: baseline_value(context.graph, cell, Metric.LATENCY_MS, timestamp)
        * (1 + 1.8 * min(index / ramp, 1.0)),
    )
    # Availability is deliberately untouched. The cell is up and serving; it is simply full.


def _ramp_to(start: float, target: float, index: int, ramp: int) -> float:
    """Linearly interpolate from *start* to *target* over *ramp* samples, then hold."""
    progress = min(index / ramp, 1.0)
    return start + (target - start) * progress


SCENARIO = Scenario(name=NAME, description=DESCRIPTION, generate=generate)
