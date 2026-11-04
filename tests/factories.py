"""Builders for context objects used across the context-fabric tests.

Defaults are deliberately boring and explicit. A test that cares about confidence sets
confidence; everything else it does not mention should be stable and uninteresting, so a
failure points at the thing under test rather than at fixture noise.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from nettrace.context.patches import ContextPatch
from nettrace.context.schemas import (
    Evidence,
    EvidenceSource,
    Hypothesis,
    InvestigationContext,
    InvestigationStatus,
    Question,
    evidence_id,
)

#: Reference moment all generated evidence hangs off.
BASE_TIME = datetime(2026, 12, 1, 4, 54, tzinfo=UTC)

DEFAULT_INVESTIGATION = "inv-0001"


def make_evidence(
    *,
    key: str = "alm-0001",
    source: EvidenceSource = EvidenceSource.ALARM,
    entity: str = "cell:BLR-0142",
    minutes: float = 0.0,
    span_minutes: float | None = None,
    summary: str = "cell availability dropped below threshold",
    confidence: float = 0.9,
    produced_by: str = "alarm_analyst",
    compacted_from: tuple[str, ...] = (),
) -> Evidence:
    """Build one piece of evidence.

    The identifier is derived exactly as production code derives it, so dedup behaviour in
    tests matches dedup behaviour in the real pipeline.
    """
    observed_at = BASE_TIME + timedelta(minutes=minutes)
    observed_until = (
        observed_at + timedelta(minutes=span_minutes) if span_minutes is not None else None
    )
    return Evidence(
        id=evidence_id(source, key, observed_at, observed_until),
        source=source,
        entity=entity,
        observed_at=observed_at,
        observed_until=observed_until,
        summary=summary,
        payload_ref=f"{source.value}s.jsonl#{key}",
        confidence=confidence,
        produced_by=produced_by,
        compacted_from=compacted_from,
    )


def make_evidence_batch(
    count: int,
    *,
    entity: str = "cell:BLR-0142",
    source: EvidenceSource = EvidenceSource.LOG,
    start_minutes: float = 0.0,
    confidence: float = 0.7,
) -> list[Evidence]:
    """Build *count* distinct pieces of evidence one minute apart."""
    return [
        make_evidence(
            key=f"{source.value}-{entity}-{index:04d}",
            source=source,
            entity=entity,
            minutes=start_minutes + index,
            summary=f"observation {index} on {entity}",
            confidence=confidence,
        )
        for index in range(count)
    ]


def make_hypothesis(
    *,
    hypothesis_id: str = "hyp-0001",
    statement: str = "a configuration change locked the carrier",
    supporting: tuple[str, ...] = (),
    contradicting: tuple[str, ...] = (),
    score: float = 0.0,
    proposed_by: str = "config_analyst",
    root_cause_type: str | None = "bad_config_push",
    root_entity: str | None = "site:BLR-014",
) -> Hypothesis:
    """Build one hypothesis."""
    return Hypothesis(
        id=hypothesis_id,
        statement=statement,
        supporting_evidence=supporting,
        contradicting_evidence=contradicting,
        score=score,
        proposed_by=proposed_by,
        root_cause_type=root_cause_type,
        root_entity=root_entity,
    )


def make_question(
    *,
    question_id: str = "q-0001",
    text: str = "was the carrier lock intentional?",
    asked_by: str = "triage",
    entities: tuple[str, ...] = ("site:BLR-014",),
) -> Question:
    """Build one open question."""
    return Question(id=question_id, text=text, asked_by=asked_by, entities=entities)


def make_context(
    *,
    investigation_id: str = DEFAULT_INVESTIGATION,
    version: int = 0,
    trigger_alarm_id: str = "alm-820b12557cbb",
    scope_entities: tuple[str, ...] = ("site:BLR-014", "cell:BLR-0142"),
    evidence: list[Evidence] | None = None,
    hypotheses: list[Hypothesis] | None = None,
    open_questions: list[Question] | None = None,
    token_budget: int = 50_000,
    status: InvestigationStatus = InvestigationStatus.TRIAGING,
) -> InvestigationContext:
    """Build a context, optionally pre-populated."""
    return InvestigationContext(
        investigation_id=investigation_id,
        version=version,
        trigger_alarm_id=trigger_alarm_id,
        scope_entities=scope_entities,
        evidence={item.id: item for item in (evidence or [])},
        hypotheses={item.id: item for item in (hypotheses or [])},
        open_questions={item.id: item for item in (open_questions or [])},
        remaining_token_budget=token_budget,
        status=status,
    )


def make_patch(
    *,
    investigation_id: str = DEFAULT_INVESTIGATION,
    parent_version: int = 0,
    author: str = "alarm_analyst",
    **changes: object,
) -> ContextPatch:
    """Build a patch. Extra keyword arguments are passed through to the model."""
    return ContextPatch(
        investigation_id=investigation_id,
        parent_version=parent_version,
        author=author,
        **changes,  # type: ignore[arg-type]
    )
