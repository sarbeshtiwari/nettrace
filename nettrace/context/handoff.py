"""Handoff views: the slice of context one agent actually receives.

An agent must not be handed the whole investigation. By the time four analysts have run,
the context holds more evidence than fits in a sensible prompt, and most of it is irrelevant
to any one task. Sending all of it costs tokens, dilutes attention and - measurably, in
milestone 5's context-precision metric - makes the investigation worse.

So each task gets a view: evidence ranked for *this* task, trimmed to *this* agent's budget.

The part that matters for trust is that a view says what it left out. An agent reasoning
over a filtered context while believing it has everything will state conclusions more
confidently than the evidence warrants. :meth:`HandoffView.exclusion_note` is meant to go
into the prompt, so the agent knows its view is partial and can open a question instead of
guessing.

Ranking is deterministic Python with published weights. A model deciding what a model gets
to see would be unauditable, and an evaluation of handoff loss would have nothing stable to
measure against.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from nettrace.context.schemas import (
    Evidence,
    EvidenceSource,
    Hypothesis,
    InvestigationContext,
    Question,
)

#: Relative weights of the four ranking factors. Published rather than tuned in secret, so
#: that a surprising ranking can be explained from the factors recorded on each item.
#:
#: Entity relevance dominates because the commonest failure of a handoff is handing an
#: analyst evidence about entities it was not asked to examine. Confidence comes next:
#: between two equally relevant observations, the better-supported one is worth more prompt
#: space. Recency and source preference are tiebreakers.
WEIGHT_ENTITY: Final = 0.45
WEIGHT_CONFIDENCE: Final = 0.30
WEIGHT_RECENCY: Final = 0.15
WEIGHT_SOURCE: Final = 0.10

#: Entity-relevance scores by relationship to the task.
_RELEVANCE_FOCUS: Final = 1.00
_RELEVANCE_RELATED: Final = 0.60
_RELEVANCE_SCOPE: Final = 0.30
_RELEVANCE_NONE: Final = 0.05

#: Rough characters per token. Real tokenization is provider-specific and, for Anthropic,
#: requires an API round trip, which is not something a handoff can afford per evidence
#: item. Four characters per token is the usual English approximation; the budget check
#: applies a safety margin on top so an underestimate does not overflow a real prompt.
CHARS_PER_TOKEN: Final = 4

#: Fraction of the budget held back to absorb estimation error.
BUDGET_SAFETY_MARGIN: Final = 0.10


class HandoffBudgetError(ValueError):
    """Raised when a budget cannot fit even the view's fixed frame.

    Surfaced rather than silently truncated: a budget too small to carry the trigger alarm
    and the open questions is a misconfiguration, and an agent handed an empty view would
    fail in a far more confusing way.
    """


def estimate_tokens(text: str) -> int:
    """Approximate the token cost of *text*."""
    return max(1, len(text) // CHARS_PER_TOKEN)


def _evidence_tokens(evidence: Evidence) -> int:
    """Approximate the token cost of rendering one piece of evidence.

    Counts the fields a prompt actually carries - identifier, entity, timestamp, summary,
    reference - rather than the whole model, since the payload itself is never inlined.
    """
    rendered = (
        f"{evidence.id} {evidence.source.value} {evidence.entity} "
        f"{evidence.observed_at.isoformat()} {evidence.summary} {evidence.payload_ref} "
        f"confidence={evidence.confidence}"
    )
    return estimate_tokens(rendered)


@dataclass(frozen=True, slots=True)
class HandoffRequest:
    """What an agent is being asked to do, and what it is allowed to spend.

    ``related_entities`` is supplied by the caller rather than derived here, because that
    derivation needs the topology and this module stays free of data-source dependencies.
    Milestone 3's runtime fills it from
    :func:`nettrace.tools.topology.get_dependency_chain` and friends.
    """

    agent: str
    task: str
    focus_entities: frozenset[str] = frozenset()
    related_entities: frozenset[str] = frozenset()
    preferred_sources: frozenset[EvidenceSource] = frozenset()
    token_budget: int = 4000
    #: Cap on evidence items regardless of budget, so a view stays readable.
    max_evidence: int = 40


@dataclass(frozen=True, slots=True)
class RankedEvidence:
    """One piece of evidence with the score that earned it a place."""

    evidence: Evidence
    score: float
    factors: dict[str, float] = field(default_factory=dict)
    tokens: int = 0


@dataclass(frozen=True, slots=True)
class ExcludedEvidence:
    """One piece of evidence that did not make the view, and why."""

    evidence_id: str
    entity: str
    source: EvidenceSource
    score: float
    reason: str


@dataclass(frozen=True, slots=True)
class HandoffView:
    """The context slice handed to one agent for one task."""

    investigation_id: str
    context_version: int
    agent: str
    task: str
    trigger_alarm_id: str
    scope_entities: tuple[str, ...]

    evidence: tuple[RankedEvidence, ...]
    hypotheses: tuple[Hypothesis, ...]
    open_questions: tuple[Question, ...]

    excluded: tuple[ExcludedEvidence, ...]
    estimated_tokens: int
    token_budget: int

    @property
    def evidence_ids(self) -> frozenset[str]:
        """Identifiers of the evidence this view carries."""
        return frozenset(item.evidence.id for item in self.evidence)

    @property
    def is_complete(self) -> bool:
        """Whether the view carries every piece of evidence in the context."""
        return not self.excluded

    def exclusion_note(self) -> str:
        """A short, promptable statement of what was left out and why.

        Intended to be included verbatim in the agent's prompt. An agent that knows its view
        is partial can open a question; one that does not will answer as though the context
        were complete.
        """
        if not self.excluded:
            return "This view contains all evidence currently in the investigation context."

        by_reason: dict[str, int] = {}
        for item in self.excluded:
            by_reason[item.reason] = by_reason.get(item.reason, 0) + 1
        breakdown = "; ".join(f"{count} {reason}" for reason, count in sorted(by_reason.items()))
        entities = sorted({item.entity for item in self.excluded})
        shown = ", ".join(entities[:5]) + (" and others" if len(entities) > 5 else "")
        return (
            f"This view is partial: {len(self.excluded)} of "
            f"{len(self.evidence) + len(self.excluded)} evidence items were omitted "
            f"({breakdown}). Omitted evidence concerns: {shown}. "
            "If a conclusion depends on evidence you cannot see, open a question instead of "
            "assuming it is absent."
        )


def _recency_scores(context: InvestigationContext) -> dict[str, float]:
    """Score every piece of evidence from 0 (oldest) to 1 (newest).

    Normalized across the context's own span rather than against wall-clock age: an
    incident's evidence covers a four-hour window, and what matters is where an observation
    sits within that window, not how long ago the window was.
    """
    if not context.evidence:
        return {}
    moments = [item.observed_at for item in context.evidence.values()]
    oldest, newest = min(moments), max(moments)
    span = (newest - oldest).total_seconds()
    if span <= 0:
        # Every observation shares one timestamp, so recency cannot discriminate.
        return {item_id: 1.0 for item_id in context.evidence}
    return {
        item_id: (item.observed_at - oldest).total_seconds() / span
        for item_id, item in context.evidence.items()
    }


def _entity_relevance(entity: str, request: HandoffRequest, scope: frozenset[str]) -> float:
    if entity in request.focus_entities:
        return _RELEVANCE_FOCUS
    if entity in request.related_entities:
        return _RELEVANCE_RELATED
    if entity in scope:
        return _RELEVANCE_SCOPE
    return _RELEVANCE_NONE


def rank_evidence(
    context: InvestigationContext,
    request: HandoffRequest,
) -> list[RankedEvidence]:
    """Score and order every piece of evidence for *request*, best first.

    Ties break on evidence identifier so the ordering is stable: an unstable ranking would
    make handoff-loss measurements in milestone 5 irreproducible.
    """
    scope = frozenset(context.scope_entities)
    recency = _recency_scores(context)
    preferred = request.preferred_sources

    ranked: list[RankedEvidence] = []
    for item in context.evidence.values():
        entity_score = _entity_relevance(item.entity, request, scope)
        source_score = 1.0 if not preferred or item.source in preferred else 0.5
        recency_score = recency.get(item.id, 0.0)

        factors = {
            "entity_relevance": round(entity_score, 4),
            "confidence": round(item.confidence, 4),
            "recency": round(recency_score, 4),
            "source_relevance": round(source_score, 4),
        }
        score = (
            WEIGHT_ENTITY * entity_score
            + WEIGHT_CONFIDENCE * item.confidence
            + WEIGHT_RECENCY * recency_score
            + WEIGHT_SOURCE * source_score
        )
        ranked.append(
            RankedEvidence(
                evidence=item,
                score=round(score, 4),
                factors=factors,
                tokens=_evidence_tokens(item),
            )
        )

    ranked.sort(key=lambda entry: (-entry.score, entry.evidence.id))
    return ranked


def build_handoff(context: InvestigationContext, request: HandoffRequest) -> HandoffView:
    """Build the view *request* should receive from *context*.

    Evidence is filled greedily in score order. An item that does not fit is recorded as
    excluded and the fill *continues* rather than stopping, so a single large item cannot
    block several smaller, still-useful ones. The consequence - that a lower-scored item can
    appear while a higher-scored one is omitted - is intentional and visible in the
    exclusion list.

    Raises:
        HandoffBudgetError: If the budget cannot fit the view's fixed frame.
    """
    frame = (
        f"investigation={context.investigation_id} version={context.version} "
        f"task={request.task} trigger={context.trigger_alarm_id} "
        f"scope={','.join(context.scope_entities)}"
    )
    hypotheses = tuple(context.ranked_hypotheses())
    questions = tuple(sorted(context.open_questions.values(), key=lambda question: question.id))

    frame_tokens = estimate_tokens(frame)
    for hypothesis in hypotheses:
        frame_tokens += estimate_tokens(
            f"{hypothesis.id} {hypothesis.statement} {hypothesis.score}"
        )
    for question in questions:
        frame_tokens += estimate_tokens(f"{question.id} {question.text}")

    usable = int(request.token_budget * (1 - BUDGET_SAFETY_MARGIN))
    if frame_tokens > usable:
        raise HandoffBudgetError(
            f"token budget {request.token_budget} cannot fit the view frame "
            f"({frame_tokens} tokens of hypotheses, questions and headers); raise the budget"
        )

    remaining = usable - frame_tokens
    included: list[RankedEvidence] = []
    excluded: list[ExcludedEvidence] = []

    for entry in rank_evidence(context, request):
        if len(included) >= request.max_evidence:
            excluded.append(
                ExcludedEvidence(
                    evidence_id=entry.evidence.id,
                    entity=entry.evidence.entity,
                    source=entry.evidence.source,
                    score=entry.score,
                    reason="over the evidence-count limit",
                )
            )
            continue
        if entry.tokens > remaining:
            excluded.append(
                ExcludedEvidence(
                    evidence_id=entry.evidence.id,
                    entity=entry.evidence.entity,
                    source=entry.evidence.source,
                    score=entry.score,
                    reason="did not fit the token budget",
                )
            )
            continue
        included.append(entry)
        remaining -= entry.tokens

    return HandoffView(
        investigation_id=context.investigation_id,
        context_version=context.version,
        agent=request.agent,
        task=request.task,
        trigger_alarm_id=context.trigger_alarm_id,
        scope_entities=context.scope_entities,
        evidence=tuple(included),
        hypotheses=hypotheses,
        open_questions=questions,
        excluded=tuple(excluded),
        estimated_tokens=frame_tokens + sum(entry.tokens for entry in included),
        token_budget=request.token_budget,
    )
