"""Scenario 1: a configuration deployment disables a carrier on one site.

The decisive signal is temporal: a carrier-state change is applied, and minutes later the
cell carrying that carrier stops serving traffic. The investigator has to connect a
configuration record to a cell-level KPI collapse while an innocent change sits nearby in
time on an unrelated entity.

What makes this scenario non-trivial is that the *site* is the root entity while the
loudest alarms are on the *cell*. An investigator that stops at the noisiest entity gets
the blast radius right and the root cause wrong.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from nettrace.simulator.ids import EntityKind, cell_id
from nettrace.simulator.kpi_baseline import baseline_value
from nettrace.simulator.records import (
    Alarm,
    ConfigChange,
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
from nettrace.simulator.topology import cells_of_site, nodes_of_kind

NAME = "bad_config_push"
DESCRIPTION = "A carrier is disabled by a configuration deployment, taking one cell out of service"

#: Which carrier the bad change disables. Cell 2 of each site carries ``carrier-2``.
_DISABLED_CARRIER_INDEX = 2

#: Utilisation ceiling for cells absorbing redistributed traffic. Kept below the 90%
#: overload threshold so this reads as redistribution rather than a second fault.
_SIBLING_UTILISATION_CEILING = 84.0


def generate(context: ScenarioContext) -> ScenarioResult:
    """Build the bad-configuration-push incident."""
    graph = context.graph
    window = context.window

    site = context.rng.choice(nodes_of_kind(graph, EntityKind.SITE))
    affected_cell = cell_id(site, _DISABLED_CARRIER_INDEX)
    siblings = [cell for cell in cells_of_site(graph, site) if cell != affected_cell]

    applied_at = window.incident_start
    outage_from = window.after_incident()
    engineer = context.rng.choice(("d.rao", "p.shah", "m.iyer"))
    ticket = f"CHG-{context.rng.randint(10000, 99999)}"

    config_changes = [
        ConfigChange.create(
            entity=site,
            applied_at=applied_at,
            change_type="carrier_config",
            parameter=f"carrier_{_DISABLED_CARRIER_INDEX}_admin_state",
            value_before="unlocked",
            value_after="locked",
            author=engineer,
            change_ticket=ticket,
        )
    ]

    trigger = Alarm.create(
        entity=affected_cell,
        alarm_type="cell_out_of_service",
        severity=Severity.CRITICAL,
        raised_at=applied_at + timedelta(minutes=3, seconds=12),
        text="Cell is administratively locked and not serving traffic",
    )
    alarms = [
        trigger,
        Alarm.create(
            entity=affected_cell,
            alarm_type="cell_availability_degraded",
            severity=Severity.MAJOR,
            raised_at=applied_at + timedelta(minutes=5, seconds=41),
            text="Cell availability dropped below threshold",
        ),
        Alarm.create(
            entity=site,
            alarm_type="site_capacity_reduced",
            severity=Severity.MINOR,
            raised_at=applied_at + timedelta(minutes=8, seconds=7),
            text="Site serving capacity reduced following carrier lock",
        ),
    ]

    logs = [
        LogRecord.create(
            entity=site,
            timestamp=applied_at + timedelta(seconds=18),
            level=LogLevel.INFO,
            component="om.provisioning",
            message="Configuration transaction committed",
            attributes={"ticket": ticket, "author": engineer},
        ),
        LogRecord.create(
            entity=affected_cell,
            timestamp=applied_at + timedelta(minutes=1, seconds=4),
            level=LogLevel.WARN,
            component="ran.cell_manager",
            message="Administrative state transition unlocked -> locked",
            attributes={"carrier": f"carrier-{_DISABLED_CARRIER_INDEX}"},
        ),
        LogRecord.create(
            entity=affected_cell,
            timestamp=applied_at + timedelta(minutes=2, seconds=33),
            level=LogLevel.ERROR,
            component="ran.cell_manager",
            message="Cell stopped broadcasting; all bearers released",
        ),
        LogRecord.create(
            entity=affected_cell,
            timestamp=applied_at + timedelta(minutes=2, seconds=51),
            level=LogLevel.ERROR,
            component="ran.scheduler",
            message="Scheduler disabled for locked cell",
        ),
    ]

    overrides: dict[SampleKey, float] = {}
    _lock_cell(overrides, affected_cell, outage_from)
    _reduce_site_aggregates(context, overrides, site, outage_from)
    _shift_traffic_to_siblings(context, overrides, siblings, outage_from)

    truth = GroundTruth(
        root_cause_type=NAME,
        root_entity=site,
        incident_start=applied_at,
        relevant_entities=(site, affected_cell, *siblings),
        trigger_alarm_id=trigger.id,
    )
    return ScenarioResult(
        truth=truth,
        alarms=alarms,
        logs=logs,
        config_changes=config_changes,
        kpi_overrides=overrides,
    )


def _lock_cell(overrides: dict[SampleKey, float], cell: str, timestamps: list[datetime]) -> None:
    """A locked cell serves nothing: no availability, no traffic, no users."""
    for metric in (
        Metric.AVAILABILITY_PCT,
        Metric.PRB_UTILIZATION_PCT,
        Metric.THROUGHPUT_MBPS,
        Metric.ACTIVE_USERS,
    ):
        override_series(overrides, cell, metric, timestamps, lambda _index, _timestamp: 0.0)


def _reduce_site_aggregates(
    context: ScenarioContext,
    overrides: dict[SampleKey, float],
    site: str,
    timestamps: list[datetime],
) -> None:
    """One of three cells is down, so the site reports roughly two thirds availability."""
    override_series(
        overrides,
        site,
        Metric.AVAILABILITY_PCT,
        timestamps,
        lambda _index, _timestamp: 66.7,
    )
    override_series(
        overrides,
        site,
        Metric.THROUGHPUT_MBPS,
        timestamps,
        # An immediate drop of a third, then partial recovery as devices reattach to the
        # remaining carriers. It never returns to baseline: the capacity is simply gone.
        lambda index, timestamp: baseline_value(
            context.graph, site, Metric.THROUGHPUT_MBPS, timestamp
        )
        * min(0.67 + 0.02 * index, 0.82),
    )


def _shift_traffic_to_siblings(
    context: ScenarioContext,
    overrides: dict[SampleKey, float],
    siblings: list[str],
    timestamps: list[datetime],
) -> None:
    """Traffic from the locked carrier reattaches to the site's remaining cells."""
    for sibling in siblings:
        _absorb_redistributed_traffic(context, overrides, sibling, timestamps)


def _absorb_redistributed_traffic(
    context: ScenarioContext,
    overrides: dict[SampleKey, float],
    cell: str,
    timestamps: list[datetime],
) -> None:
    """Raise one cell's load to account for users moving off the locked carrier.

    Split out of the loop so the value callbacks take ``cell`` as a parameter instead of
    closing over a loop variable - the eager-evaluation argument for why a closure would
    also be correct here is exactly the kind of reasoning a future edit breaks silently.
    """
    override_series(
        overrides,
        cell,
        Metric.PRB_UTILIZATION_PCT,
        timestamps,
        lambda _index, timestamp: min(
            baseline_value(context.graph, cell, Metric.PRB_UTILIZATION_PCT, timestamp) * 1.22,
            _SIBLING_UTILISATION_CEILING,
        ),
    )
    override_series(
        overrides,
        cell,
        Metric.THROUGHPUT_MBPS,
        timestamps,
        lambda _index, timestamp: baseline_value(
            context.graph, cell, Metric.THROUGHPUT_MBPS, timestamp
        )
        * 1.18,
    )


SCENARIO = Scenario(name=NAME, description=DESCRIPTION, generate=generate)
