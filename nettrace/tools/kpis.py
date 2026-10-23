"""KPI retrieval and deterministic analysis.

Everything here is arithmetic: means, deltas, threshold comparisons, gap detection. None of
it is handed to a language model. Asking a model to average forty numbers is slower, more
expensive and less reliable than asking pandas, and a confident wrong average would
propagate into a root-cause conclusion with no way to audit it.

What a model is for is deciding *which* comparison matters and what it means. The outputs
here are the inputs to that judgement.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise

import pandas as pd

from nettrace.simulator.records import Metric
from nettrace.simulator.window import SAMPLE_INTERVAL_MINUTES
from nettrace.tools.source import IncidentSource


@dataclass(frozen=True, slots=True)
class MetricSummary:
    """Descriptive statistics for one entity-metric series."""

    entity: str
    metric: str
    samples: int
    minimum: float
    maximum: float
    mean: float
    last: float


@dataclass(frozen=True, slots=True)
class BeforeAfter:
    """One metric compared either side of a moment in time."""

    entity: str
    metric: str
    before_mean: float
    after_mean: float
    before_samples: int
    after_samples: int

    @property
    def absolute_change(self) -> float:
        """After minus before."""
        return round(self.after_mean - self.before_mean, 3)

    @property
    def percent_change(self) -> float | None:
        """Change as a percentage of the before value.

        ``None`` when the baseline is zero: a percentage change from nothing is undefined,
        and returning a large number instead would invent a signal.
        """
        if self.before_mean == 0:
            return None
        return round((self.after_mean - self.before_mean) / self.before_mean * 100, 2)


@dataclass(frozen=True, slots=True)
class SampleGap:
    """A stretch of time where an entity reported no samples for a metric."""

    entity: str
    metric: str
    start: datetime
    end: datetime
    missing_samples: int


async def get_kpis(
    source: IncidentSource,
    *,
    entities: Collection[str] | None = None,
    metrics: Collection[Metric | str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> pd.DataFrame:
    """KPI samples in long format, filtered."""
    metric_names = [str(metric) for metric in metrics] if metrics is not None else None
    return await source.fetch_kpis(
        entities=entities,
        metrics=metric_names,
        since=since,
        until=until,
    )


async def get_series(
    source: IncidentSource,
    entity: str,
    metric: Metric | str,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
) -> pd.Series[float]:
    """One entity-metric series indexed by timestamp, ascending."""
    frame = await get_kpis(source, entities=(entity,), metrics=(metric,), since=since, until=until)
    return frame.sort_values("timestamp").set_index("timestamp")["value"]


async def summarize(
    source: IncidentSource,
    *,
    entities: Collection[str] | None = None,
    metrics: Collection[Metric | str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[MetricSummary]:
    """Descriptive statistics per entity-metric series, sorted."""
    frame = await get_kpis(source, entities=entities, metrics=metrics, since=since, until=until)
    if frame.empty:
        return []

    summaries = []
    for (entity, metric), group in frame.groupby(["entity", "metric"], sort=True):
        ordered = group.sort_values("timestamp")["value"]
        summaries.append(
            MetricSummary(
                entity=str(entity),
                metric=str(metric),
                samples=int(ordered.size),
                minimum=round(float(ordered.min()), 3),
                maximum=round(float(ordered.max()), 3),
                mean=round(float(ordered.mean()), 3),
                last=round(float(ordered.iloc[-1]), 3),
            )
        )
    return summaries


async def compare_before_after(
    source: IncidentSource,
    boundary: datetime,
    *,
    entities: Collection[str] | None = None,
    metrics: Collection[Metric | str] | None = None,
) -> list[BeforeAfter]:
    """Compare every selected series either side of *boundary*.

    This is the workhorse of KPI analysis: "what changed when the incident started" asked
    of many series at once. Series with no samples on one side are omitted rather than
    reported as a change from zero.
    """
    frame = await get_kpis(source, entities=entities, metrics=metrics)
    if frame.empty:
        return []

    comparisons = []
    for (entity, metric), group in frame.groupby(["entity", "metric"], sort=True):
        before = group[group["timestamp"] < boundary]["value"]
        after = group[group["timestamp"] >= boundary]["value"]
        if before.empty or after.empty:
            continue
        comparisons.append(
            BeforeAfter(
                entity=str(entity),
                metric=str(metric),
                before_mean=round(float(before.mean()), 3),
                after_mean=round(float(after.mean()), 3),
                before_samples=int(before.size),
                after_samples=int(after.size),
            )
        )
    return comparisons


async def find_threshold_breaches(
    source: IncidentSource,
    metric: Metric | str,
    threshold: float,
    *,
    above: bool = True,
    entities: Collection[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> dict[str, int]:
    """Count samples breaching *threshold*, per entity.

    Args:
        above: Breach means strictly above *threshold* when true, strictly below when
            false. Availability breaches downwards; utilisation breaches upwards.

    Returns:
        Entities with at least one breach, mapped to their breach count.
    """
    frame = await get_kpis(source, entities=entities, metrics=(metric,), since=since, until=until)
    if frame.empty:
        return {}

    breaching = frame[frame["value"] > threshold] if above else frame[frame["value"] < threshold]
    counts = breaching.groupby("entity", sort=True).size()
    return {str(entity): int(count) for entity, count in counts.items()}


async def find_sample_gaps(
    source: IncidentSource,
    *,
    entities: Collection[str] | None = None,
    metrics: Collection[Metric | str] | None = None,
    interval: timedelta = timedelta(minutes=SAMPLE_INTERVAL_MINUTES),
) -> list[SampleGap]:
    """Find stretches where expected samples are absent.

    Missing data is evidence in its own right. An investigation that reports high
    confidence while a third of the relevant KPI history was never collected is
    overconfident, so gaps have to be discoverable rather than invisible.

    A gap is any interval between consecutive samples longer than *interval*, which assumes
    a regular sampling period - true for performance-management counters.
    """
    frame = await get_kpis(source, entities=entities, metrics=metrics)
    if frame.empty:
        return []

    gaps = []
    for (entity, metric), group in frame.groupby(["entity", "metric"], sort=True):
        # Converted to stdlib datetimes before the comparison so the arithmetic below is
        # plain timedelta work rather than pandas-typed indirection.
        timestamps = [stamp.to_pydatetime() for stamp in group["timestamp"].sort_values()]
        for previous, current in pairwise(timestamps):
            elapsed = current - previous
            if elapsed <= interval:
                continue
            gaps.append(
                SampleGap(
                    entity=str(entity),
                    metric=str(metric),
                    start=previous,
                    end=current,
                    missing_samples=int(elapsed / interval) - 1,
                )
            )
    return gaps
