"""Scenario 3: a site loses mains power and has no working battery backup.

This is the loudest scenario: everything at the site stops at once. Its difficulty is not
detection but *attribution*. Three cells go dark simultaneously, and the neighbouring sites
pick up their traffic and start to congest. An investigator that reads congestion as a
second fault, or that blames the parent transport link because every cell behind it failed
together, gets the wrong root cause.

The site is chosen from those without battery backup, an attribute the investigator can
read from the topology.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from nettrace.simulator.ids import EntityKind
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
from nettrace.simulator.topology import cells_of_site, neighbors_of_site, nodes_of_kind

NAME = "site_power_failure"
DESCRIPTION = "A site loses power, taking all its cells down and congesting its neighbours"

#: Utilisation ceiling for neighbours absorbing traffic. Below the 90% overload threshold,
#: so congestion reads as a consequence rather than as a capacity fault in its own right.
_NEIGHBOUR_UTILISATION_CEILING = 88.0


def generate(context: ScenarioContext) -> ScenarioResult:
    """Build the site-power-failure incident."""
    graph = context.graph
    window = context.window

    unbacked_sites = [
        site
        for site in nodes_of_kind(graph, EntityKind.SITE)
        if not graph.nodes[site]["power_backup"]
    ]
    site = context.rng.choice(unbacked_sites)
    site_cells = cells_of_site(graph, site)
    neighbours = neighbors_of_site(graph, site)
    neighbour_cells = [cell for n in neighbours for cell in cells_of_site(graph, n)]

    t0 = window.incident_start
    outage = window.after_incident()

    trigger = Alarm.create(
        entity=site,
        alarm_type="mains_power_failure",
        severity=Severity.CRITICAL,
        raised_at=t0 + timedelta(seconds=14),
        text="Mains supply lost; site running on no backup",
    )
    alarms = [
        trigger,
        Alarm.create(
            entity=site,
            alarm_type="battery_backup_unavailable",
            severity=Severity.CRITICAL,
            raised_at=t0 + timedelta(seconds=26),
            text="Battery backup not available at this site",
        ),
        Alarm.create(
            entity=site,
            alarm_type="site_unavailable",
            severity=Severity.CRITICAL,
            raised_at=t0 + timedelta(minutes=1, seconds=48),
            text="Site unreachable from management plane",
        ),
    ]
    alarms.extend(
        Alarm.create(
            entity=cell,
            alarm_type="cell_out_of_service",
            severity=Severity.CRITICAL,
            raised_at=t0 + timedelta(minutes=1, seconds=2 + index * 3),
            text="Cell stopped responding",
        )
        for index, cell in enumerate(site_cells)
    )
    alarms.extend(
        Alarm.create(
            entity=neighbour,
            alarm_type="high_load_warning",
            severity=Severity.MINOR,
            raised_at=t0 + timedelta(minutes=12, seconds=30 + index * 7),
            text="Sustained high load following neighbour outage",
        )
        for index, neighbour in enumerate(neighbours)
    )

    logs = [
        LogRecord.create(
            entity=site,
            timestamp=t0 + timedelta(seconds=3),
            level=LogLevel.ERROR,
            component="site.power",
            message="Rectifier input voltage out of range",
            attributes={"input_voltage": "0"},
        ),
        LogRecord.create(
            entity=site,
            timestamp=t0 + timedelta(seconds=11),
            level=LogLevel.ERROR,
            component="site.power",
            message="Switchover to battery failed: no healthy battery string",
        ),
        LogRecord.create(
            entity=site,
            timestamp=t0 + timedelta(seconds=38),
            level=LogLevel.ERROR,
            component="om.agent",
            message="Management agent shutting down on power loss",
        ),
    ]

    overrides: dict[SampleKey, float] = {}
    _blackout_site(overrides, site, site_cells, outage)
    for cell in neighbour_cells:
        _absorb_neighbour_traffic(context, overrides, cell, outage)
    for neighbour in neighbours:
        _raise_neighbour_throughput(context, overrides, neighbour, outage)

    truth = GroundTruth(
        root_cause_type=NAME,
        root_entity=site,
        incident_start=t0,
        relevant_entities=(site, *site_cells, *neighbours, *neighbour_cells),
        trigger_alarm_id=trigger.id,
    )
    return ScenarioResult(truth=truth, alarms=alarms, logs=logs, kpi_overrides=overrides)


def _blackout_site(
    overrides: dict[SampleKey, float],
    site: str,
    cells: list[str],
    timestamps: list[datetime],
) -> None:
    """A site with no power reports nothing but zeros."""
    for metric in (Metric.AVAILABILITY_PCT, Metric.THROUGHPUT_MBPS):
        override_series(overrides, site, metric, timestamps, lambda _index, _timestamp: 0.0)
    for cell in cells:
        for metric in (
            Metric.AVAILABILITY_PCT,
            Metric.PRB_UTILIZATION_PCT,
            Metric.THROUGHPUT_MBPS,
            Metric.ACTIVE_USERS,
            Metric.LATENCY_MS,
        ):
            override_series(overrides, cell, metric, timestamps, lambda _index, _timestamp: 0.0)


def _absorb_neighbour_traffic(
    context: ScenarioContext,
    overrides: dict[SampleKey, float],
    cell: str,
    timestamps: list[datetime],
) -> None:
    """A neighbouring cell takes on displaced users, pushing load and latency up."""
    override_series(
        overrides,
        cell,
        Metric.PRB_UTILIZATION_PCT,
        timestamps,
        # Load ramps over roughly half an hour as devices reselect, rather than jumping
        # instantly - the ramp is what identifies this as displaced traffic.
        lambda index, timestamp: min(
            baseline_value(context.graph, cell, Metric.PRB_UTILIZATION_PCT, timestamp)
            * (1 + 0.45 * min(index / 6, 1.0)),
            _NEIGHBOUR_UTILISATION_CEILING,
        ),
    )
    override_series(
        overrides,
        cell,
        Metric.ACTIVE_USERS,
        timestamps,
        lambda index, timestamp: baseline_value(context.graph, cell, Metric.ACTIVE_USERS, timestamp)
        * (1 + 0.5 * min(index / 6, 1.0)),
    )
    override_series(
        overrides,
        cell,
        Metric.LATENCY_MS,
        timestamps,
        lambda index, timestamp: baseline_value(context.graph, cell, Metric.LATENCY_MS, timestamp)
        * (1 + 0.35 * min(index / 6, 1.0)),
    )


def _raise_neighbour_throughput(
    context: ScenarioContext,
    overrides: dict[SampleKey, float],
    site: str,
    timestamps: list[datetime],
) -> None:
    """Neighbouring sites carry more traffic in aggregate."""
    override_series(
        overrides,
        site,
        Metric.THROUGHPUT_MBPS,
        timestamps,
        lambda index, timestamp: baseline_value(
            context.graph, site, Metric.THROUGHPUT_MBPS, timestamp
        )
        * (1 + 0.4 * min(index / 6, 1.0)),
    )


SCENARIO = Scenario(name=NAME, description=DESCRIPTION, generate=generate)
