"""Record schemas emitted by the incident simulator.

These are the *raw* shapes an operator's systems would hand over: fault-management alarms,
application logs, KPI samples and configuration-change audit entries. They are deliberately
not the investigation's ``Evidence`` model — that normalization happens in milestone 2, and
keeping the two apart is what lets a real data provider replace the simulator later.

Every record carries a deterministic identifier derived from its own content, so
regenerating an incident with the same seed produces the same identifiers, and a record
observed twice is recognisably the same record.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer


class Severity(StrEnum):
    """Alarm severity, ordered from most to least urgent."""

    CRITICAL = "critical"
    MAJOR = "major"
    MINOR = "minor"
    WARNING = "warning"


class LogLevel(StrEnum):
    """Log severity."""

    ERROR = "error"
    WARN = "warn"
    INFO = "info"


class Metric(StrEnum):
    """KPI metrics the simulated network reports.

    Which metrics an entity reports depends on its kind: cells report radio KPIs, links
    report transport KPIs, sites report aggregates.
    """

    AVAILABILITY_PCT = "availability_pct"
    PRB_UTILIZATION_PCT = "prb_utilization_pct"
    THROUGHPUT_MBPS = "throughput_mbps"
    ACTIVE_USERS = "active_users"
    LATENCY_MS = "latency_ms"
    PACKET_LOSS_PCT = "packet_loss_pct"
    TLS_HANDSHAKE_FAILURES = "tls_handshake_failures"


def _record_id(prefix: str, *parts: object) -> str:
    """Build a short, stable identifier from *parts*.

    A content hash rather than a counter: counters depend on emission order, which would
    make a record's identity change when a scenario emits one extra alarm before it.
    """
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()
    return f"{prefix}-{digest[:12]}"


class _Record(BaseModel):
    """Shared configuration and timestamp rendering for every raw record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    @field_serializer("*", when_used="json")
    def _serialize_datetimes(self, value: object) -> Any:
        """Render timestamps as ``...Z`` rather than ``...+00:00``.

        Operator systems emit Zulu notation and the project's example payloads use it, so
        normalizers in milestone 2 are written against that spelling.
        """
        if isinstance(value, datetime):
            return value.isoformat().replace("+00:00", "Z")
        return value


class Alarm(_Record):
    """A fault-management alarm."""

    id: str
    source: Literal["alarm"] = "alarm"
    entity: str
    alarm_type: str
    severity: Severity
    raised_at: datetime
    cleared_at: datetime | None = None
    text: str
    source_system: str = "fault_management"

    @staticmethod
    def create(
        *,
        entity: str,
        alarm_type: str,
        severity: Severity,
        raised_at: datetime,
        text: str,
        cleared_at: datetime | None = None,
    ) -> Alarm:
        """Create an alarm with a content-derived identifier."""
        return Alarm(
            id=_record_id("alm", entity, alarm_type, raised_at.isoformat()),
            entity=entity,
            alarm_type=alarm_type,
            severity=severity,
            raised_at=raised_at,
            cleared_at=cleared_at,
            text=text,
        )


class LogRecord(_Record):
    """An application or network-function log line."""

    id: str
    source: Literal["log"] = "log"
    entity: str
    timestamp: datetime
    level: LogLevel
    component: str
    message: str
    attributes: dict[str, str] = Field(default_factory=dict)

    @staticmethod
    def create(
        *,
        entity: str,
        timestamp: datetime,
        level: LogLevel,
        component: str,
        message: str,
        attributes: dict[str, str] | None = None,
    ) -> LogRecord:
        """Create a log record with a content-derived identifier."""
        return LogRecord(
            id=_record_id("log", entity, component, timestamp.isoformat(), message),
            entity=entity,
            timestamp=timestamp,
            level=level,
            component=component,
            message=message,
            attributes=dict(sorted((attributes or {}).items())),
        )


class ConfigChange(_Record):
    """One entry from the configuration-change audit trail."""

    id: str
    source: Literal["config_change"] = "config_change"
    entity: str
    applied_at: datetime
    change_type: str
    parameter: str
    value_before: str
    value_after: str
    author: str
    change_ticket: str
    status: Literal["applied", "rolled_back", "failed"] = "applied"

    @staticmethod
    def create(
        *,
        entity: str,
        applied_at: datetime,
        change_type: str,
        parameter: str,
        value_before: str,
        value_after: str,
        author: str,
        change_ticket: str,
        status: Literal["applied", "rolled_back", "failed"] = "applied",
    ) -> ConfigChange:
        """Create a configuration-change record with a content-derived identifier."""
        return ConfigChange(
            id=_record_id("cfg", entity, parameter, applied_at.isoformat()),
            entity=entity,
            applied_at=applied_at,
            change_type=change_type,
            parameter=parameter,
            value_before=value_before,
            value_after=value_after,
            author=author,
            change_ticket=change_ticket,
            status=status,
        )


class KpiSample(_Record):
    """One KPI measurement.

    KPI samples are written to Parquet in long format rather than JSONL: there are tens of
    thousands of them per incident, and cells, sites and links report different metric sets,
    which a wide layout would represent as mostly-empty columns.
    """

    entity: str
    timestamp: datetime
    metric: Metric
    value: Annotated[float, Field(allow_inf_nan=False)]


#: Metrics reported by each entity kind. The baseline generator and the KPI tool both read
#: this, so a scenario cannot accidentally emit a metric an entity would never report.
METRICS_BY_KIND: dict[str, tuple[Metric, ...]] = {
    "cell": (
        Metric.AVAILABILITY_PCT,
        Metric.PRB_UTILIZATION_PCT,
        Metric.THROUGHPUT_MBPS,
        Metric.ACTIVE_USERS,
        Metric.LATENCY_MS,
    ),
    "site": (Metric.AVAILABILITY_PCT, Metric.THROUGHPUT_MBPS),
    "link": (Metric.LATENCY_MS, Metric.PACKET_LOSS_PCT),
    "core": (Metric.TLS_HANDSHAKE_FAILURES,),
}
