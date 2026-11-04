"""The shared investigation context and the things it holds.

One investigation has exactly one context. Agents never construct or replace it; they
submit patches against the version they read, and the context service folds those into new
versions. That is what makes a multi-agent investigation auditable: every value in the head
context can be traced to the patch that introduced it and the agent that authored it.

Every model here is frozen. Applying a patch returns a *new* context rather than mutating
one in place, which is what makes replay trivially correct - folding the same patches over
the same genesis cannot diverge from the stored head, because nothing can have been
mutated along the way.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator


class EvidenceSource(StrEnum):
    """Where a piece of evidence came from.

    Mirrors the raw record sources plus ``derived``, which covers evidence produced by
    compaction or by an agent reasoning over other evidence rather than over a raw record.
    """

    ALARM = "alarm"
    LOG = "log"
    KPI = "kpi"
    CONFIG_CHANGE = "config_change"
    TOPOLOGY = "topology"
    DERIVED = "derived"


class InvestigationStatus(StrEnum):
    """Lifecycle of an investigation, as the context sees it."""

    TRIAGING = "triaging"
    INVESTIGATING = "investigating"
    RANKING = "ranking"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    CANCELLED = "cancelled"


Confidence = Annotated[float, Field(ge=0.0, le=1.0)]


class _Frozen(BaseModel):
    """Immutable model with UTC-Zulu timestamp rendering."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    @field_serializer("*", when_used="json")
    def _serialize_datetimes(self, value: object) -> Any:
        if isinstance(value, datetime):
            return value.isoformat().replace("+00:00", "Z")
        return value


def evidence_id(
    source: EvidenceSource | str,
    key: str,
    window_start: datetime,
    window_end: datetime | None = None,
) -> str:
    """Build the stable identifier for a piece of evidence.

    Derived from source, key and time window so that the *same observation* normalized
    twice produces the same identifier. Two agents both reading alarm ``alm-abc`` must
    produce one piece of evidence, not two, or every downstream count - supporting evidence,
    evidence recall, context precision - is inflated by duplicates.

    Args:
        source: Which data source the observation came from.
        key: Identifies the observation within its source. A record identifier for
            point-in-time sources; ``entity:metric`` for a KPI series.
        window_start: Start of the observed period.
        window_end: End of the observed period. Defaults to *window_start* for
            point-in-time observations such as an alarm.

    Returns:
        A short, stable identifier.
    """
    end = window_end if window_end is not None else window_start
    material = "|".join(
        (
            str(source),
            key,
            window_start.isoformat(),
            end.isoformat(),
        )
    )
    digest = hashlib.sha1(material.encode("utf-8")).hexdigest()
    return f"ev-{digest[:12]}"


class Evidence(_Frozen):
    """One observation that bears on the investigation.

    Holds a *reference* to its raw record rather than a copy. Copying raw payloads into the
    context would make every handoff carry kilobytes of JSON an agent did not ask for, and
    would make the context the second copy of data that is already durable on disk.
    """

    id: str
    source: EvidenceSource
    entity: str
    observed_at: datetime
    summary: str = Field(min_length=1, max_length=400)
    #: Points at the raw record, e.g. ``alarms.jsonl#alm-820b12557cbb``.
    payload_ref: str
    confidence: Confidence
    produced_by: str

    #: End of the observed period for evidence covering a span, such as a KPI trend.
    observed_until: datetime | None = None

    #: Identifiers of the evidence this record replaced during compaction. Empty for
    #: ordinary evidence. Compaction must stay traceable, so a summary always names what it
    #: summarised.
    compacted_from: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _check_window(self) -> Self:
        if self.observed_until is not None and self.observed_until < self.observed_at:
            raise ValueError("observed_until must not precede observed_at")
        return self

    @property
    def is_summary(self) -> bool:
        """Whether this record summarises other evidence."""
        return bool(self.compacted_from)


class Hypothesis(_Frozen):
    """A candidate explanation for the incident."""

    id: str
    statement: str = Field(min_length=1, max_length=600)
    supporting_evidence: tuple[str, ...] = ()
    contradicting_evidence: tuple[str, ...] = ()
    score: Confidence = 0.0
    proposed_by: str = "unknown"

    #: Named root-cause type, so the evaluation harness can compare against ground truth
    #: without parsing prose.
    root_cause_type: str | None = None
    root_entity: str | None = None

    #: Why the score is what it is, factor by factor. Kept on the hypothesis so a ranking
    #: can be audited rather than taken on trust.
    score_factors: dict[str, float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_disjoint(self) -> Self:
        overlap = set(self.supporting_evidence) & set(self.contradicting_evidence)
        if overlap:
            raise ValueError(
                f"evidence cannot both support and contradict a hypothesis: {sorted(overlap)}"
            )
        return self


class Question(_Frozen):
    """Something the investigation needs to know and does not.

    Open questions are how an investigation reports its own incompleteness. An
    investigation that answers confidently while questions remain open is overconfident,
    and milestone 3's ranker uses them to decide whether another round is warranted.
    """

    id: str
    text: str = Field(min_length=1, max_length=400)
    asked_by: str
    #: Entities the question concerns, used to route it to the right analyst.
    entities: tuple[str, ...] = ()
    answered_by: str | None = None
    answer: str | None = None

    @property
    def is_answered(self) -> bool:
        return self.answer is not None


class InvestigationContext(_Frozen):
    """The whole shared state of one investigation at one version."""

    investigation_id: str
    version: int = Field(ge=0)

    #: The alarm the investigation started from.
    trigger_alarm_id: str
    #: Entities in scope. Triage sets this; analysts may widen it.
    scope_entities: tuple[str, ...] = ()

    #: Evidence indexed by identifier. A mapping rather than a list so that a patch adding
    #: an already-known observation merges instead of duplicating.
    evidence: dict[str, Evidence] = Field(default_factory=dict)

    #: Evidence moved aside by compaction. Still fully present and still traceable, but no
    #: longer ranked into handoff views - which is the only resource compaction is trying to
    #: reclaim. Nothing is ever deleted, so "compaction must not silently remove important
    #: evidence" holds by construction rather than by careful policy.
    archived_evidence: dict[str, Evidence] = Field(default_factory=dict)

    hypotheses: dict[str, Hypothesis] = Field(default_factory=dict)
    open_questions: dict[str, Question] = Field(default_factory=dict)
    closed_questions: dict[str, Question] = Field(default_factory=dict)

    remaining_token_budget: int = Field(default=0, ge=0)
    status: InvestigationStatus = InvestigationStatus.TRIAGING

    #: How many investigation rounds have run. Milestone 3 caps this at three.
    round_number: int = Field(default=0, ge=0)

    def evidence_for(self, entities: frozenset[str] | set[str]) -> list[Evidence]:
        """Evidence concerning any of *entities*, newest first."""
        selected = [item for item in self.evidence.values() if item.entity in entities]
        return sorted(selected, key=lambda item: (item.observed_at, item.id), reverse=True)

    def find_evidence(self, evidence_id: str) -> Evidence | None:
        """Look up evidence by identifier, searching the archive too.

        The final report and the evaluation harness trace conclusions back through this, so
        a citation of compacted evidence resolves exactly as it did before compaction.
        """
        found = self.evidence.get(evidence_id)
        if found is not None:
            return found
        return self.archived_evidence.get(evidence_id)

    def all_evidence(self) -> dict[str, Evidence]:
        """Active and archived evidence together."""
        return {**self.archived_evidence, **self.evidence}

    def evidence_by_source(self, source: EvidenceSource) -> list[Evidence]:
        """Evidence from one source, oldest first."""
        selected = [item for item in self.evidence.values() if item.source is source]
        return sorted(selected, key=lambda item: (item.observed_at, item.id))

    def ranked_hypotheses(self) -> list[Hypothesis]:
        """Hypotheses from strongest to weakest.

        Ties break on identifier so the ordering is stable across runs: an unstable
        ranking would make top-1 accuracy depend on dictionary iteration order.
        """
        return sorted(self.hypotheses.values(), key=lambda h: (-h.score, h.id))

    def referenced_evidence_ids(self) -> frozenset[str]:
        """Every evidence identifier cited by a hypothesis.

        Compaction consults this: evidence that is carrying a conclusion must never be
        summarised away.
        """
        cited: set[str] = set()
        for hypothesis in self.hypotheses.values():
            cited.update(hypothesis.supporting_evidence)
            cited.update(hypothesis.contradicting_evidence)
        return frozenset(cited)

    def dangling_evidence_references(self) -> frozenset[str]:
        """Evidence cited by a hypothesis but absent from the context.

        Should always be empty. A non-empty result means a hypothesis is resting on
        evidence that no longer exists, which the patch validator exists to prevent.

        The archive counts as present: compaction moves evidence out of the active set
        without breaking the citations that point at it.
        """
        return self.referenced_evidence_ids() - frozenset(self.all_evidence())
