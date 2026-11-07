"""Normalize KPI findings into evidence.

A KPI sample is not evidence. One measurement of one metric at one instant says almost
nothing, and an incident ships roughly seventeen thousand of them - normalizing each would
bury the context under data no agent asked for.

What *is* evidence is a finding about a series: that availability collapsed when the fault
started, that utilisation breached its threshold for six consecutive samples, that a third
of the history is missing. Each of these covers a time window, which is why window bounds
are part of the evidence identifier here and not for point-in-time sources.

The arithmetic behind these findings is done in :mod:`nettrace.tools.kpis`. This module
only turns the results into evidence, so the numbers in a summary are measured rather than
described.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from nettrace.context.normalizers.common import (
    SOURCE_RELIABILITY,
    canonical_entity,
    ensure_utc,
    truncate,
)
from nettrace.context.schemas import Evidence, EvidenceSource, evidence_id
from nettrace.tools.kpis import BeforeAfter, SampleGap

PAYLOAD_FILE = "kpis.parquet"

#: A gap is an observation about *absent* data, so it is held to a lower confidence than a
#: measurement. The gap itself is certain; what it implies about the network is not.
GAP_CONFIDENCE = 0.80


def _series_ref(entity: str, metric: str, start: datetime, end: datetime) -> str:
    """Reference identifying the exact slice of the Parquet file a finding came from."""
    return f"{PAYLOAD_FILE}#{entity}/{metric}@{start.isoformat()}..{end.isoformat()}"


def normalize_before_after(
    comparison: BeforeAfter,
    *,
    window_start: datetime,
    window_end: datetime,
    boundary: datetime,
    produced_by: str,
) -> Evidence:
    """Convert a before-and-after KPI comparison into evidence.

    Args:
        comparison: The measured comparison, from :func:`nettrace.tools.kpis.compare_before_after`.
        window_start: Start of the analysed period.
        window_end: End of the analysed period.
        boundary: The moment the comparison was split on, normally the incident start.
        produced_by: Agent that produced the finding.
    """
    entity = canonical_entity(comparison.entity)
    start = ensure_utc(window_start)
    end = ensure_utc(window_end)

    change = comparison.percent_change
    movement = "no change" if change is None else f"{change:+.1f}%"
    if change is None and comparison.before_mean == 0:
        # A percentage of zero is undefined, so the absolute move is what carries meaning.
        movement = f"{comparison.absolute_change:+.3f} absolute (from a zero baseline)"

    summary = truncate(
        f"{comparison.metric} mean {comparison.before_mean} -> {comparison.after_mean} "
        f"({movement}) across {ensure_utc(boundary).isoformat()}, "
        f"{comparison.before_samples} samples before and {comparison.after_samples} after"
    )

    return Evidence(
        id=evidence_id(
            EvidenceSource.KPI,
            f"{entity}:{comparison.metric}:before_after",
            start,
            end,
        ),
        source=EvidenceSource.KPI,
        entity=entity,
        observed_at=start,
        observed_until=end,
        summary=summary,
        payload_ref=_series_ref(entity, comparison.metric, start, end),
        confidence=SOURCE_RELIABILITY["kpi"],
        produced_by=produced_by,
    )


def normalize_threshold_breach(
    *,
    entity: str,
    metric: str,
    threshold: float,
    breaching_samples: int,
    total_samples: int,
    above: bool,
    window_start: datetime,
    window_end: datetime,
    produced_by: str,
) -> Evidence:
    """Convert a threshold breach into evidence.

    Confidence scales with how much of the window breached. One sample over a threshold is
    frequently noise; twenty consecutive samples is a condition. Encoding that as
    confidence rather than discarding short breaches keeps the weak signal available to a
    ranker that may find it corroborated elsewhere.

    Raises:
        ValueError: If *breaching_samples* exceeds *total_samples*, which would mean the
            caller measured two different windows.
    """
    if total_samples <= 0:
        raise ValueError("total_samples must be positive")
    if breaching_samples > total_samples:
        raise ValueError(
            f"breaching_samples ({breaching_samples}) exceeds total_samples ({total_samples})"
        )

    resolved = canonical_entity(entity)
    start = ensure_utc(window_start)
    end = ensure_utc(window_end)
    share = breaching_samples / total_samples
    direction = "above" if above else "below"

    summary = truncate(
        f"{metric} {direction} {threshold} in {breaching_samples} of {total_samples} samples "
        f"({share:.0%} of the window)"
    )

    return Evidence(
        id=evidence_id(
            EvidenceSource.KPI,
            f"{resolved}:{metric}:threshold:{direction}:{threshold}",
            start,
            end,
        ),
        source=EvidenceSource.KPI,
        entity=resolved,
        observed_at=start,
        observed_until=end,
        summary=summary,
        payload_ref=_series_ref(resolved, metric, start, end),
        confidence=round(SOURCE_RELIABILITY["kpi"] * (0.55 + 0.45 * share), 3),
        produced_by=produced_by,
    )


def normalize_gap(gap: SampleGap, *, produced_by: str) -> Evidence:
    """Convert a missing-data gap into evidence.

    Absent data is evidence in its own right. An investigation that assigns high confidence
    while a stretch of the relevant history was never collected is overconfident, and the
    only way a ranker can discount for that is if the gap is in the context to be seen.
    """
    entity = canonical_entity(gap.entity)
    start = ensure_utc(gap.start)
    end = ensure_utc(gap.end)

    summary = truncate(
        f"{gap.metric} reported no samples between {start.isoformat()} and {end.isoformat()}; "
        f"{gap.missing_samples} expected sample(s) missing"
    )

    return Evidence(
        id=evidence_id(EvidenceSource.KPI, f"{entity}:{gap.metric}:gap", start, end),
        source=EvidenceSource.KPI,
        entity=entity,
        observed_at=start,
        observed_until=end,
        summary=summary,
        payload_ref=_series_ref(entity, gap.metric, start, end),
        confidence=GAP_CONFIDENCE,
        produced_by=produced_by,
    )


def normalize_gaps(gaps: Iterable[SampleGap], *, produced_by: str) -> list[Evidence]:
    """Convert many gaps, in time order."""
    normalized = [normalize_gap(gap, produced_by=produced_by) for gap in gaps]
    return sorted(normalized, key=lambda item: (item.observed_at, item.id))
