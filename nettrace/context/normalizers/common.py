"""Shared normalization helpers.

Normalization is deterministic Python, never model work. Coercing a timestamp to UTC,
resolving an entity name to its canonical identifier and assigning a source-reliability
confidence are all rule-following tasks with exactly one right answer, and a model would be
slower, costlier and occasionally wrong at them.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Final

from nettrace.simulator.ids import (
    EntityKind,
    InvalidEntityIdError,
    is_entity_id,
    parse_entity_id,
)
from nettrace.simulator.records import LogLevel, Severity

#: Patterns that identify a bare entity code's kind. Real feeds frequently omit the kind
#: prefix - a fault-management system reports "BLR-0142", not "cell:BLR-0142" - so the
#: normalizer infers it rather than rejecting the record.
_BARE_PATTERNS: Final[tuple[tuple[re.Pattern[str], EntityKind], ...]] = (
    (re.compile(r"^CORE-\d{2}$"), EntityKind.CORE),
    (re.compile(r"^LINK-\d{3}$"), EntityKind.LINK),
    (re.compile(r"^[A-Z]{3}-\d{3}$"), EntityKind.SITE),
    (re.compile(r"^[A-Z]{3}-\d{4}$"), EntityKind.CELL),
)

#: How much a source is trusted, before per-record adjustment.
#:
#: The configuration audit trail and the inventory are authoritative records of what was
#: done and what exists. Alarms are thresholded interpretations of measurements. KPIs are
#: measurements, but aggregated over a sampling period. Logs are the noisiest: most lines
#: are informational and say nothing about the incident.
SOURCE_RELIABILITY: Final[dict[str, float]] = {
    "topology": 0.99,
    "config_change": 0.95,
    "alarm": 0.90,
    "kpi": 0.85,
    "log": 0.75,
    "derived": 0.70,
}

#: Severity scales an alarm's confidence. A critical alarm is a stronger statement about
#: the network than a warning, which is frequently advisory.
_SEVERITY_WEIGHT: Final[dict[Severity, float]] = {
    Severity.CRITICAL: 1.00,
    Severity.MAJOR: 0.93,
    Severity.MINOR: 0.80,
    Severity.WARNING: 0.70,
}

_LEVEL_WEIGHT: Final[dict[LogLevel, float]] = {
    LogLevel.ERROR: 1.00,
    LogLevel.WARN: 0.85,
    LogLevel.INFO: 0.65,
}


class NormalizationError(ValueError):
    """Raised when a raw record cannot be normalized."""


def ensure_utc(moment: datetime) -> datetime:
    """Return *moment* as an aware UTC datetime.

    A naive timestamp is treated as UTC rather than rejected. Operator feeds do emit naive
    timestamps, and the alternative - dropping the record - loses evidence over a
    formatting detail. The assumption is recorded here rather than left implicit.
    """
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def canonical_entity(value: str) -> str:
    """Resolve *value* to a canonical ``kind:local`` entity identifier.

    Accepts an already-canonical identifier unchanged, and infers the kind of a bare code
    from its shape.

    Raises:
        NormalizationError: If the value is neither canonical nor a recognisable bare code.
            Guessing would attach evidence to the wrong entity, which is worse than
            refusing the record.
    """
    candidate = value.strip()
    if not candidate:
        raise NormalizationError("entity identifier is empty")

    if ":" in candidate:
        try:
            parsed = parse_entity_id(candidate)
        except InvalidEntityIdError as exc:
            raise NormalizationError(str(exc)) from exc
        return str(parsed)

    upper = candidate.upper()
    for pattern, kind in _BARE_PATTERNS:
        if pattern.match(upper):
            resolved = f"{kind.value}:{upper}"
            if not is_entity_id(resolved):
                raise NormalizationError(f"{value!r} resolved to invalid identifier {resolved!r}")
            return resolved

    raise NormalizationError(f"cannot resolve {value!r} to a canonical entity identifier")


def alarm_confidence(severity: Severity) -> float:
    """Confidence for an alarm of *severity*."""
    return round(SOURCE_RELIABILITY["alarm"] * _SEVERITY_WEIGHT[severity], 3)


def log_confidence(level: LogLevel) -> float:
    """Confidence for a log record at *level*."""
    return round(SOURCE_RELIABILITY["log"] * _LEVEL_WEIGHT[level], 3)


def truncate(text: str, limit: int = 400) -> str:
    """Shorten *text* to *limit* characters, marking that it was cut.

    Evidence summaries are one-liners by contract. Truncating visibly is better than
    raising, since the full record is always reachable through ``payload_ref``.
    """
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"
