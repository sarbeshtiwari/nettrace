"""Configuration-change retrieval tools."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from nettrace.simulator.records import ConfigChange
from nettrace.tools.source import IncidentSource


async def get_config_changes(
    source: IncidentSource,
    *,
    entities: Collection[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    change_types: Collection[str] | None = None,
) -> list[ConfigChange]:
    """Configuration changes matching the given filters, ordered by time applied."""
    changes = await source.fetch_config_changes(entities=entities, since=since, until=until)
    if change_types is not None:
        wanted = set(change_types)
        changes = [change for change in changes if change.change_type in wanted]
    return changes


async def get_changes_near(
    source: IncidentSource,
    moment: datetime,
    *,
    window: timedelta = timedelta(minutes=30),
    entities: Collection[str] | None = None,
) -> list[ConfigChange]:
    """Changes applied within *window* either side of *moment*.

    Proximity in time is a reason to look at a change, never a reason to blame it. Every
    generated incident contains an innocent change close to the fault precisely so that
    temporal correlation alone cannot carry a conclusion.
    """
    return await source.fetch_config_changes(
        entities=entities,
        since=moment - window,
        until=moment + window,
    )


async def diff_parameter(
    source: IncidentSource,
    entity: str,
    parameter: str,
) -> list[tuple[datetime, str, str]]:
    """The history of one parameter on one entity as ``(applied_at, before, after)``.

    Comparing configuration values is deterministic work, so it is done here in Python
    rather than handed to a model along with a pile of raw records.
    """
    changes = await source.fetch_config_changes(entities=(entity,))
    return [
        (change.applied_at, change.value_before, change.value_after)
        for change in changes
        if change.parameter == parameter
    ]
