"""Scenario 2: a transport link flaps intermittently.

Unlike a clean outage, a flapping link is *intermittently* healthy. Alarms raise and clear
repeatedly, KPIs oscillate rather than flatline, and any single five-minute sample may look
fine. The investigator has to recognise a pattern across time instead of a threshold breach
at one instant.

A microwave link is chosen on purpose: the medium is in the topology attributes, so the
investigator can corroborate "this link is flap-prone" from the network model rather than
from the alarm text alone.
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
from nettrace.simulator.topology import cells_of_site, nodes_of_kind, sites_of_link

NAME = "link_flapping"
DESCRIPTION = (
    "A transport link loses and regains connectivity repeatedly, degrading sites behind it"
)

#: Number of down/up cycles after the incident starts.
_FLAP_CYCLES = 5

#: Minutes a single outage lasts. Shorter than the KPI sampling period, which is what makes
#: the fault hard to see in any one sample.
_FLAP_DOWN_MINUTES = 3

#: Minutes between the start of one outage and the next.
_FLAP_PERIOD_MINUTES = 15


def generate(context: ScenarioContext) -> ScenarioResult:
    """Build the link-flapping incident."""
    graph = context.graph
    window = context.window

    microwave_links = [
        link
        for link in nodes_of_kind(graph, EntityKind.LINK)
        if graph.nodes[link]["medium"] == "microwave"
    ]
    link = context.rng.choice(microwave_links)
    affected_sites = sites_of_link(graph, link)
    affected_cells = [cell for site in affected_sites for cell in cells_of_site(graph, site)]

    t0 = window.incident_start
    flap_starts = [
        t0 + timedelta(minutes=_FLAP_PERIOD_MINUTES * cycle) for cycle in range(_FLAP_CYCLES)
    ]

    alarms: list[Alarm] = []
    logs: list[LogRecord] = []

    trigger = Alarm.create(
        entity=link,
        alarm_type="link_down",
        severity=Severity.MAJOR,
        raised_at=flap_starts[0] + timedelta(seconds=9),
        text="Transport link lost signal",
        cleared_at=flap_starts[0] + timedelta(minutes=_FLAP_DOWN_MINUTES, seconds=21),
    )
    alarms.append(trigger)

    for cycle, flap_start in enumerate(flap_starts[1:], start=1):
        alarms.append(
            Alarm.create(
                entity=link,
                alarm_type="link_down",
                severity=Severity.MAJOR,
                raised_at=flap_start + timedelta(seconds=7 + cycle),
                text="Transport link lost signal",
                cleared_at=flap_start + timedelta(minutes=_FLAP_DOWN_MINUTES, seconds=14 + cycle),
            )
        )

    # A dedicated instability alarm raised once the element manager has counted enough
    # transitions. This is the signal that distinguishes flapping from a single outage.
    alarms.append(
        Alarm.create(
            entity=link,
            alarm_type="link_instability",
            severity=Severity.CRITICAL,
            raised_at=flap_starts[2] + timedelta(minutes=1, seconds=30),
            text=f"Link state changed {_FLAP_CYCLES * 2} times within the monitoring window",
        )
    )
    for site in affected_sites:
        alarms.append(
            Alarm.create(
                entity=site,
                alarm_type="site_backhaul_degraded",
                severity=Severity.MAJOR,
                raised_at=flap_starts[1] + timedelta(minutes=2, seconds=11),
                text="Site backhaul connectivity intermittent",
            )
        )

    for cycle, flap_start in enumerate(flap_starts):
        logs.append(
            LogRecord.create(
                entity=link,
                timestamp=flap_start + timedelta(seconds=4),
                level=LogLevel.ERROR,
                component="transport.bfd",
                message="BFD session went down",
                attributes={"session_state": "down", "cycle": str(cycle + 1)},
            )
        )
        logs.append(
            LogRecord.create(
                entity=link,
                timestamp=flap_start + timedelta(minutes=_FLAP_DOWN_MINUTES, seconds=18),
                level=LogLevel.WARN,
                component="transport.bfd",
                message="BFD session re-established",
                attributes={"session_state": "up", "cycle": str(cycle + 1)},
            )
        )

    overrides: dict[SampleKey, float] = {}
    _degrade_link(context, overrides, link, flap_starts)
    for site in affected_sites:
        _degrade_site(context, overrides, site, flap_starts)
    for cell in affected_cells:
        _degrade_cell(context, overrides, cell, flap_starts)

    truth = GroundTruth(
        root_cause_type=NAME,
        root_entity=link,
        incident_start=t0,
        relevant_entities=(link, *affected_sites, *affected_cells),
        trigger_alarm_id=trigger.id,
    )
    return ScenarioResult(truth=truth, alarms=alarms, logs=logs, kpi_overrides=overrides)


def _flap_intensity(timestamp: datetime, flap_starts: list[datetime]) -> float:
    """How badly this sample is affected, in ``[0, 1]``.

    A sample taken during an outage is fully affected; one taken shortly after a recovery
    is partially affected, because the five-minute aggregate still contains the bad period.
    Everything else is clean - which is exactly why no single sample proves the fault.
    """
    for flap_start in flap_starts:
        elapsed = (timestamp - flap_start).total_seconds() / 60
        if 0 <= elapsed < _FLAP_DOWN_MINUTES:
            return 1.0
        if _FLAP_DOWN_MINUTES <= elapsed < _FLAP_DOWN_MINUTES + 5:
            return 0.45
    return 0.0


def _degrade_link(
    context: ScenarioContext,
    overrides: dict[SampleKey, float],
    link: str,
    flap_starts: list[datetime],
) -> None:
    """Latency climbs and packet loss spikes while the link is down."""
    timestamps = context.window.after_incident()
    override_series(
        overrides,
        link,
        Metric.LATENCY_MS,
        timestamps,
        lambda _index, timestamp: baseline_value(context.graph, link, Metric.LATENCY_MS, timestamp)
        * (1 + 4.5 * _flap_intensity(timestamp, flap_starts)),
    )
    override_series(
        overrides,
        link,
        Metric.PACKET_LOSS_PCT,
        timestamps,
        lambda _index, timestamp: baseline_value(
            context.graph, link, Metric.PACKET_LOSS_PCT, timestamp
        )
        + 18.0 * _flap_intensity(timestamp, flap_starts),
    )


def _degrade_site(
    context: ScenarioContext,
    overrides: dict[SampleKey, float],
    site: str,
    flap_starts: list[datetime],
) -> None:
    """Site availability and throughput dip in step with the link."""
    timestamps = context.window.after_incident()
    override_series(
        overrides,
        site,
        Metric.AVAILABILITY_PCT,
        timestamps,
        lambda _index, timestamp: baseline_value(
            context.graph, site, Metric.AVAILABILITY_PCT, timestamp
        )
        - 55.0 * _flap_intensity(timestamp, flap_starts),
    )
    override_series(
        overrides,
        site,
        Metric.THROUGHPUT_MBPS,
        timestamps,
        lambda _index, timestamp: baseline_value(
            context.graph, site, Metric.THROUGHPUT_MBPS, timestamp
        )
        * (1 - 0.8 * _flap_intensity(timestamp, flap_starts)),
    )


def _degrade_cell(
    context: ScenarioContext,
    overrides: dict[SampleKey, float],
    cell: str,
    flap_starts: list[datetime],
) -> None:
    """Cells behind the link lose throughput and see latency climb.

    Radio-side utilisation is left alone: the radio is healthy and the bottleneck is
    behind it. That asymmetry - traffic collapsing while PRB utilisation holds - is the
    evidence that separates a transport fault from a radio fault.
    """
    timestamps = context.window.after_incident()
    override_series(
        overrides,
        cell,
        Metric.THROUGHPUT_MBPS,
        timestamps,
        lambda _index, timestamp: baseline_value(
            context.graph, cell, Metric.THROUGHPUT_MBPS, timestamp
        )
        * (1 - 0.85 * _flap_intensity(timestamp, flap_starts)),
    )
    override_series(
        overrides,
        cell,
        Metric.LATENCY_MS,
        timestamps,
        lambda _index, timestamp: baseline_value(context.graph, cell, Metric.LATENCY_MS, timestamp)
        * (1 + 3.0 * _flap_intensity(timestamp, flap_starts)),
    )
    override_series(
        overrides,
        cell,
        Metric.AVAILABILITY_PCT,
        timestamps,
        lambda _index, timestamp: baseline_value(
            context.graph, cell, Metric.AVAILABILITY_PCT, timestamp
        )
        - 48.0 * _flap_intensity(timestamp, flap_starts),
    )


SCENARIO = Scenario(name=NAME, description=DESCRIPTION, generate=generate)
