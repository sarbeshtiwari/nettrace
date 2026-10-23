"""Log retrieval tools."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime

from nettrace.simulator.records import LogLevel, LogRecord
from nettrace.tools.source import IncidentSource


async def get_logs(
    source: IncidentSource,
    *,
    entities: Collection[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    levels: Collection[LogLevel] | None = None,
    components: Collection[str] | None = None,
    contains: str | None = None,
) -> list[LogRecord]:
    """Log records matching the given filters, ordered by time.

    Args:
        contains: Case-insensitive substring match against the message.
    """
    logs = await source.fetch_logs(entities=entities, since=since, until=until)
    if levels is not None:
        wanted = set(levels)
        logs = [log for log in logs if log.level in wanted]
    if components is not None:
        names = set(components)
        logs = [log for log in logs if log.component in names]
    if contains is not None:
        needle = contains.casefold()
        logs = [log for log in logs if needle in log.message.casefold()]
    return logs


async def get_error_logs(
    source: IncidentSource,
    *,
    entities: Collection[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[LogRecord]:
    """Only error-level records. The usual first query when investigating a failure."""
    return await get_logs(
        source,
        entities=entities,
        since=since,
        until=until,
        levels=(LogLevel.ERROR,),
    )


async def get_log_components(
    source: IncidentSource,
    *,
    entities: Collection[str] | None = None,
) -> dict[str, int]:
    """Count of records per component, for spotting which subsystem is complaining."""
    counts: dict[str, int] = {}
    for log in await source.fetch_logs(entities=entities):
        counts[log.component] = counts.get(log.component, 0) + 1
    return dict(sorted(counts.items()))
