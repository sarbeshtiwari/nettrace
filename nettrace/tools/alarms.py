"""Alarm retrieval tools.

Filtering only. Correlation and sequence reasoning belong to the alarm analyst agent in
milestone 3; putting them here would make the data layer hold investigation logic.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from nettrace.simulator.records import Alarm, Severity
from nettrace.tools.source import IncidentSource


async def get_alarms(
    source: IncidentSource,
    *,
    entities: Collection[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    severities: Collection[Severity] | None = None,
    alarm_types: Collection[str] | None = None,
) -> list[Alarm]:
    """Alarms matching the given filters, ordered by time raised."""
    alarms = await source.fetch_alarms(entities=entities, since=since, until=until)
    if severities is not None:
        wanted = set(severities)
        alarms = [alarm for alarm in alarms if alarm.severity in wanted]
    if alarm_types is not None:
        types = set(alarm_types)
        alarms = [alarm for alarm in alarms if alarm.alarm_type in types]
    return alarms


async def get_alarm(source: IncidentSource, alarm_id: str) -> Alarm | None:
    """One alarm by id, or ``None`` if it is not present."""
    for alarm in await source.fetch_alarms():
        if alarm.id == alarm_id:
            return alarm
    return None


async def get_alarms_around(
    source: IncidentSource,
    moment: datetime,
    *,
    before: timedelta = timedelta(minutes=30),
    after: timedelta = timedelta(minutes=30),
    entities: Collection[str] | None = None,
) -> list[Alarm]:
    """Alarms raised in a window either side of *moment*."""
    return await source.fetch_alarms(
        entities=entities,
        since=moment - before,
        until=moment + after,
    )


async def get_active_alarms(
    source: IncidentSource,
    moment: datetime,
    *,
    entities: Collection[str] | None = None,
) -> list[Alarm]:
    """Alarms raised at or before *moment* and not yet cleared.

    An alarm with no ``cleared_at`` is still standing. A flapping link produces several
    alarms that each cleared, so "was it active at this instant" and "did it ever fire" are
    genuinely different questions - and only the second one reveals the flapping.
    """
    alarms = await source.fetch_alarms(entities=entities, until=moment + timedelta(microseconds=1))
    return [
        alarm
        for alarm in alarms
        if alarm.raised_at <= moment and (alarm.cleared_at is None or alarm.cleared_at > moment)
    ]
