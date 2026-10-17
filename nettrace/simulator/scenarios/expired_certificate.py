"""Scenario 5: a TLS certificate expires on a core network function.

The interesting property of this scenario is the distance between cause and symptom. The
cause is a certificate on a core node; the symptoms appear as subscriber attach failures at
sites two layers below it. Nothing is wrong with the radio or the transport.

The expiry timestamp is the decisive evidence and it is *not* an alarm - it is a
configuration-audit record showing the certificate's validity period, plus logs naming the
expired certificate. An investigator working from alarms alone will see widespread attach
failures and no cause.

Because the certificate governs authentication for everything behind that core, the blast
radius is wide but the root entity is singular. Correctly collapsing many site-level
symptoms into one core-level cause is the reasoning this scenario tests.
"""

from __future__ import annotations

from datetime import datetime, timedelta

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
from nettrace.simulator.scenarios.base import (
    GroundTruth,
    SampleKey,
    Scenario,
    ScenarioContext,
    ScenarioResult,
    override_series,
)
from nettrace.simulator.topology import cells_of_site, links_of_core, nodes_of_kind, sites_of_link

NAME = "expired_certificate"
DESCRIPTION = "A core TLS certificate expires, causing authentication failures across its sites"

#: Handshake failures per sampling period once the certificate is rejected.
_FAILURE_RATE = 420.0

#: Availability floor at affected sites. Attach failures degrade service noticeably without
#: taking cells off the air - the radio is working, authentication is not.
_DEGRADED_AVAILABILITY_PCT = 91.0


def generate(context: ScenarioContext) -> ScenarioResult:
    """Build the expired-certificate incident."""
    graph = context.graph
    window = context.window

    core = context.rng.choice(nodes_of_kind(graph, EntityKind.CORE))
    links = links_of_core(graph, core)
    affected_sites = [site for link in links for site in sites_of_link(graph, link)]
    affected_cells = [cell for site in affected_sites for cell in cells_of_site(graph, site)]

    t0 = window.incident_start
    degraded = window.after_incident()
    serial = f"{context.rng.randrange(16**12):012x}"
    expiry = t0.isoformat().replace("+00:00", "Z")

    # The audit trail records the certificate's validity period. This is the evidence that
    # explains everything else, and it is not an alarm.
    config_changes = [
        ConfigChange.create(
            entity=core,
            applied_at=t0 - timedelta(days=365),
            change_type="tls_certificate",
            parameter="service_certificate_not_after",
            value_before="",
            value_after=expiry,
            author="pki.automation",
            change_ticket=f"PKI-{context.rng.randint(1000, 9999)}",
        )
    ]

    trigger = Alarm.create(
        entity=core,
        alarm_type="tls_handshake_failure_rate_high",
        severity=Severity.CRITICAL,
        raised_at=t0 + timedelta(minutes=2, seconds=8),
        text="TLS handshake failure rate exceeded threshold",
    )
    alarms = [
        trigger,
        Alarm.create(
            entity=core,
            alarm_type="certificate_expired",
            severity=Severity.CRITICAL,
            raised_at=t0 + timedelta(minutes=4, seconds=36),
            text=f"Service certificate {serial} has expired",
        ),
    ]
    alarms.extend(
        Alarm.create(
            entity=site,
            alarm_type="subscriber_attach_failures",
            severity=Severity.MAJOR,
            raised_at=t0 + timedelta(minutes=5, seconds=10 + index * 4),
            text="Elevated subscriber authentication failures",
        )
        for index, site in enumerate(affected_sites)
    )

    logs = [
        LogRecord.create(
            entity=core,
            timestamp=t0 + timedelta(seconds=12),
            level=LogLevel.ERROR,
            component="core.tls",
            message="Certificate verification failed: certificate has expired",
            attributes={"serial": serial, "not_after": expiry},
        ),
        LogRecord.create(
            entity=core,
            timestamp=t0 + timedelta(seconds=44),
            level=LogLevel.ERROR,
            component="core.tls",
            message="Peer rejected handshake: expired certificate presented",
            attributes={"serial": serial},
        ),
        LogRecord.create(
            entity=core,
            timestamp=t0 + timedelta(minutes=3, seconds=27),
            level=LogLevel.ERROR,
            component="core.auth",
            message="Authentication requests failing upstream",
            attributes={"failure_code": "TLS_EXPIRED_CERT"},
        ),
    ]
    logs.extend(
        LogRecord.create(
            entity=site,
            timestamp=t0 + timedelta(minutes=2, seconds=30 + index * 11),
            level=LogLevel.ERROR,
            component="ran.attach",
            message="Subscriber attach rejected by core",
            attributes={"cause": "authentication_failure"},
        )
        for index, site in enumerate(affected_sites)
    )

    overrides: dict[SampleKey, float] = {}
    override_series(
        overrides,
        core,
        Metric.TLS_HANDSHAKE_FAILURES,
        degraded,
        lambda index, _timestamp: _FAILURE_RATE * min(0.3 + 0.7 * index / 3, 1.0),
    )
    for site in affected_sites:
        _degrade_site(context, overrides, site, degraded)
    for cell in affected_cells:
        _degrade_cell(context, overrides, cell, degraded)

    truth = GroundTruth(
        root_cause_type=NAME,
        root_entity=core,
        incident_start=t0,
        relevant_entities=(core, *links, *affected_sites, *affected_cells),
        trigger_alarm_id=trigger.id,
    )
    return ScenarioResult(
        truth=truth,
        alarms=alarms,
        logs=logs,
        config_changes=config_changes,
        kpi_overrides=overrides,
    )


def _degrade_site(
    context: ScenarioContext,
    overrides: dict[SampleKey, float],
    site: str,
    timestamps: list[datetime],
) -> None:
    """Sites behind the core lose a share of their traffic to failed attaches."""
    override_series(
        overrides,
        site,
        Metric.AVAILABILITY_PCT,
        timestamps,
        lambda _index, _timestamp: _DEGRADED_AVAILABILITY_PCT,
    )
    override_series(
        overrides,
        site,
        Metric.THROUGHPUT_MBPS,
        timestamps,
        lambda _index, timestamp: baseline_value(
            context.graph, site, Metric.THROUGHPUT_MBPS, timestamp
        )
        * 0.72,
    )


def _degrade_cell(
    context: ScenarioContext,
    overrides: dict[SampleKey, float],
    cell: str,
    timestamps: list[datetime],
) -> None:
    """Fewer subscribers successfully attach, so served users and traffic fall.

    Utilisation falls with them. A cell with spare capacity and no users is the inverse of
    the capacity-overload signature, which is what keeps the two scenarios distinguishable.
    """
    override_series(
        overrides,
        cell,
        Metric.ACTIVE_USERS,
        timestamps,
        lambda _index, timestamp: baseline_value(
            context.graph, cell, Metric.ACTIVE_USERS, timestamp
        )
        * 0.55,
    )
    override_series(
        overrides,
        cell,
        Metric.THROUGHPUT_MBPS,
        timestamps,
        lambda _index, timestamp: baseline_value(
            context.graph, cell, Metric.THROUGHPUT_MBPS, timestamp
        )
        * 0.6,
    )
    override_series(
        overrides,
        cell,
        Metric.PRB_UTILIZATION_PCT,
        timestamps,
        lambda _index, timestamp: baseline_value(
            context.graph, cell, Metric.PRB_UTILIZATION_PCT, timestamp
        )
        * 0.62,
    )


SCENARIO = Scenario(name=NAME, description=DESCRIPTION, generate=generate)
