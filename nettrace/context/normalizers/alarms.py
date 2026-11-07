"""Normalize fault-management alarms into evidence."""

from __future__ import annotations

from collections.abc import Iterable

from nettrace.context.normalizers.common import (
    alarm_confidence,
    canonical_entity,
    ensure_utc,
    truncate,
)
from nettrace.context.schemas import Evidence, EvidenceSource, evidence_id
from nettrace.simulator.records import Alarm

#: Source file an alarm's ``payload_ref`` points into.
PAYLOAD_FILE = "alarms.jsonl"


def normalize_alarm(alarm: Alarm, *, produced_by: str) -> Evidence:
    """Convert one alarm into evidence.

    The identifier is derived from the alarm's own identifier and the time it was *raised*,
    deliberately excluding ``cleared_at``. A flapping link's alarm is normalized while
    standing and again after it clears; if the clear time were part of the identity, the
    same alarm would appear as two pieces of evidence and inflate every count that rests on
    them. Excluding it means the second reading merges onto the first and simply carries the
    clear time.
    """
    entity = canonical_entity(alarm.entity)
    raised_at = ensure_utc(alarm.raised_at)
    cleared_at = ensure_utc(alarm.cleared_at) if alarm.cleared_at is not None else None

    state = "cleared" if cleared_at is not None else "standing"
    summary = truncate(f"{alarm.severity.value} alarm {alarm.alarm_type} ({state}): {alarm.text}")

    return Evidence(
        id=evidence_id(EvidenceSource.ALARM, alarm.id, raised_at),
        source=EvidenceSource.ALARM,
        entity=entity,
        observed_at=raised_at,
        observed_until=cleared_at,
        summary=summary,
        payload_ref=f"{PAYLOAD_FILE}#{alarm.id}",
        confidence=alarm_confidence(alarm.severity),
        produced_by=produced_by,
    )


def normalize_alarms(alarms: Iterable[Alarm], *, produced_by: str) -> list[Evidence]:
    """Convert many alarms, in time order.

    Duplicates are not removed here: the context's merge-by-identifier does that, and doing
    it twice would hide a normalizer bug that produced colliding identifiers for genuinely
    different alarms.
    """
    normalized = [normalize_alarm(alarm, produced_by=produced_by) for alarm in alarms]
    return sorted(normalized, key=lambda item: (item.observed_at, item.id))
