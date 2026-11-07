"""Normalize configuration-change records into evidence."""

from __future__ import annotations

from collections.abc import Iterable

from nettrace.context.normalizers.common import (
    SOURCE_RELIABILITY,
    canonical_entity,
    ensure_utc,
    truncate,
)
from nettrace.context.schemas import Evidence, EvidenceSource, evidence_id
from nettrace.simulator.records import ConfigChange

PAYLOAD_FILE = "config_changes.jsonl"


def normalize_config_change(change: ConfigChange, *, produced_by: str) -> Evidence:
    """Convert one configuration change into evidence.

    Confidence reflects only the reliability of the audit trail - that this change was
    really applied at this time. It says nothing about whether the change caused the
    incident. That judgement belongs to hypothesis scoring, where it can weigh temporal
    correlation and topology against the change; folding it into the evidence confidence
    here would bury it where nothing can audit it.
    """
    entity = canonical_entity(change.entity)
    applied_at = ensure_utc(change.applied_at)

    summary = truncate(
        f"{change.change_type} change: {change.parameter} "
        f"{change.value_before!r} -> {change.value_after!r} "
        f"by {change.author} ({change.change_ticket}, {change.status})"
    )

    return Evidence(
        id=evidence_id(EvidenceSource.CONFIG_CHANGE, change.id, applied_at),
        source=EvidenceSource.CONFIG_CHANGE,
        entity=entity,
        observed_at=applied_at,
        summary=summary,
        payload_ref=f"{PAYLOAD_FILE}#{change.id}",
        confidence=SOURCE_RELIABILITY["config_change"],
        produced_by=produced_by,
    )


def normalize_config_changes(
    changes: Iterable[ConfigChange],
    *,
    produced_by: str,
) -> list[Evidence]:
    """Convert many configuration changes, in time order."""
    normalized = [normalize_config_change(change, produced_by=produced_by) for change in changes]
    return sorted(normalized, key=lambda item: (item.observed_at, item.id))
