"""Scenario 6: nothing is actually wrong.

An alarm fires, some unrelated changes were made, KPIs wobble within normal bounds, and
there is no root cause to find. The correct answer is ``no_actionable_root_cause``.

This is the hardest scenario for a language model to get right, because a model asked "what
is the root cause?" will tend to produce one. It is included deliberately: an investigator
that scores well on the five fault scenarios but invents a cause here is not trustworthy,
since in production most alarms are not incidents.

The scenario emits genuinely ambiguous material - a transient alarm that clears on its own,
an unremarkable configuration change, a routine maintenance note - and leaves every KPI at
its healthy baseline. ``GroundTruth.relevant_entities`` is empty, which also means the
noise layer protects nothing: in this scenario everything *is* noise.
"""

from __future__ import annotations

from datetime import timedelta

from nettrace.simulator.ids import EntityKind
from nettrace.simulator.records import (
    Alarm,
    ConfigChange,
    LogLevel,
    LogRecord,
    Severity,
)
from nettrace.simulator.scenarios.base import (
    GroundTruth,
    Scenario,
    ScenarioContext,
    ScenarioResult,
)
from nettrace.simulator.topology import nodes_of_kind

NAME = "noise_only"
DESCRIPTION = "Unrelated alarms and normal variation with no underlying fault"

#: The answer a correct investigation must reach.
NO_ROOT_CAUSE = "no_actionable_root_cause"


def generate(context: ScenarioContext) -> ScenarioResult:
    """Build an incident with no root cause."""
    graph = context.graph
    window = context.window
    rng = context.rng

    cells = nodes_of_kind(graph, EntityKind.CELL)
    sites = nodes_of_kind(graph, EntityKind.SITE)

    t0 = window.incident_start
    subject = rng.choice(cells)

    # The triggering alarm is real but self-resolving: a transient radio glitch that
    # recovers within three minutes and leaves no trace in the KPIs.
    trigger = Alarm.create(
        entity=subject,
        alarm_type="rf_interference_transient",
        severity=Severity.MAJOR,
        raised_at=t0 + timedelta(seconds=21),
        text="Transient uplink interference detected",
        cleared_at=t0 + timedelta(minutes=2, seconds=54),
    )
    alarms = [
        trigger,
        Alarm.create(
            entity=rng.choice(cells),
            alarm_type="handover_success_rate_dip",
            severity=Severity.MINOR,
            raised_at=t0 - timedelta(minutes=37, seconds=12),
            text="Handover success rate briefly below target",
            cleared_at=t0 - timedelta(minutes=31, seconds=5),
        ),
        Alarm.create(
            entity=rng.choice(sites),
            alarm_type="scheduled_maintenance_window",
            severity=Severity.WARNING,
            raised_at=t0 - timedelta(hours=1, minutes=12),
            text="Site is within a planned maintenance window",
        ),
    ]

    # Routine, well-formed changes. Each is plausible and none of them broke anything.
    config_changes = [
        ConfigChange.create(
            entity=rng.choice(sites),
            applied_at=t0 - timedelta(minutes=rng.randrange(40, 120)),
            change_type="software_upgrade",
            parameter="package_version",
            value_before="22.4.1",
            value_after="22.4.2",
            author="release.automation",
            change_ticket=f"CHG-{rng.randint(10000, 99999)}",
        ),
        ConfigChange.create(
            entity=rng.choice(sites),
            applied_at=t0 + timedelta(minutes=rng.randrange(20, 70)),
            change_type="monitoring_profile",
            parameter="counter_granularity_minutes",
            value_before="15",
            value_after="5",
            author=rng.choice(("r.menon", "a.khan")),
            change_ticket=f"CHG-{rng.randint(10000, 99999)}",
        ),
    ]

    logs = [
        LogRecord.create(
            entity=subject,
            timestamp=t0 + timedelta(seconds=14),
            level=LogLevel.WARN,
            component="ran.radio",
            message="Uplink interference above advisory level",
            attributes={"noise_rise_db": "4.1"},
        ),
        LogRecord.create(
            entity=subject,
            timestamp=t0 + timedelta(minutes=3, seconds=2),
            level=LogLevel.INFO,
            component="ran.radio",
            message="Uplink interference returned to normal",
        ),
        LogRecord.create(
            entity=subject,
            timestamp=t0 + timedelta(minutes=5, seconds=40),
            level=LogLevel.INFO,
            component="ran.cell_manager",
            message="Cell health check passed",
            attributes={"hardware_status": "ok"},
        ),
    ]

    truth = GroundTruth(
        root_cause_type=NO_ROOT_CAUSE,
        root_entity=None,
        incident_start=t0,
        # Nothing is genuinely involved, so nothing is protected from the noise layer.
        relevant_entities=(),
        trigger_alarm_id=trigger.id,
    )
    # No KPI overrides at all: every series stays at its healthy baseline.
    return ScenarioResult(truth=truth, alarms=alarms, logs=logs, config_changes=config_changes)


SCENARIO = Scenario(name=NAME, description=DESCRIPTION, generate=generate)
