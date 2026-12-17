"""Normalize log records into evidence."""

from __future__ import annotations

from collections.abc import Iterable

from nettrace.context.normalizers.common import (
    canonical_entity,
    ensure_utc,
    log_confidence,
    truncate,
)
from nettrace.context.schemas import Evidence, EvidenceSource, evidence_id
from nettrace.simulator.records import LogLevel, LogRecord

PAYLOAD_FILE = "logs.jsonl"


def normalize_log(log: LogRecord, *, produced_by: str) -> Evidence:
    """Convert one log record into evidence."""
    entity = canonical_entity(log.entity)
    timestamp = ensure_utc(log.timestamp)

    detail = ""
    if log.attributes:
        rendered = ", ".join(f"{key}={value}" for key, value in sorted(log.attributes.items()))
        detail = f" [{rendered}]"
    summary = truncate(f"{log.component} {log.level.value}: {log.message}{detail}")

    return Evidence(
        id=evidence_id(EvidenceSource.LOG, log.id, timestamp),
        source=EvidenceSource.LOG,
        entity=entity,
        observed_at=timestamp,
        summary=summary,
        payload_ref=f"{PAYLOAD_FILE}#{log.id}",
        confidence=log_confidence(log.level),
        produced_by=produced_by,
    )


def normalize_logs(
    logs: Iterable[LogRecord],
    *,
    produced_by: str,
    min_level: LogLevel | None = None,
) -> list[Evidence]:
    """Convert many log records, in time order.

    Args:
        min_level: When given, informational chatter below this level is skipped. Most log
            lines in a healthy network say nothing about the incident, and normalizing all
            of them would spend the context budget on noise - which is precisely what the
            context-precision metric in the evaluation harness measures.
    """
    ranking = {LogLevel.ERROR: 3, LogLevel.WARN: 2, LogLevel.INFO: 1}
    threshold = ranking[min_level] if min_level is not None else 0

    normalized = [
        normalize_log(log, produced_by=produced_by)
        for log in logs
        if ranking[log.level] >= threshold
    ]
    return sorted(normalized, key=lambda item: (item.observed_at, item.id))
