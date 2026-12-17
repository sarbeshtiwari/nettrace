"""Deterministic root-cause scoring.

The final ranking must not be a number a model chose. A model asked "how confident are
you?" produces a plausible-looking figure that cannot be audited, cannot be compared
between runs, and cannot be debugged when it is wrong. So NetTrace scores hypotheses in
Python, from the evidence, with published weights.

Three numbers are kept deliberately separate on every hypothesis:

* **LLM confidence** - what the model said about its own conclusion. Recorded, never used
  to rank.
* **System score** - computed here from seven factors, each one inspectable.
* **Final rank** - the ordering the system acts on, which is the system score.

Keeping them apart is what makes a surprising ranking answerable. When a hypothesis the
model loved ranks third, the factor breakdown says which evidence it lacked.

**Double counting is the failure mode this module works hardest to avoid.** Five alarms on
one cell from one source are *one* line of evidence, not five. A compaction summary and the
records it replaced are the same evidence twice. An investigator that counts raw evidence
items will always prefer the noisiest hypothesis, which is usually the wrong one - so
support is counted in independent groups, not in records.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final

import networkx as nx

from nettrace.context.normalizers.common import SOURCE_RELIABILITY
from nettrace.context.schemas import (
    Evidence,
    EvidenceSource,
    Hypothesis,
    InvestigationContext,
)
from nettrace.simulator.topology import descendants_of

#: The answer when no hypothesis is strong enough. Matches the simulator's ground-truth
#: label for the noise-only scenario, so the evaluation harness compares like with like.
NO_ACTIONABLE_ROOT_CAUSE: Final = "no_actionable_root_cause"


@dataclass(frozen=True, slots=True)
class ScoringWeights:
    """Relative weight of each scoring factor.

    Published rather than tuned in private. They sum to 1.0 across the positive factors;
    contradiction is applied as a penalty on top, because contradicted evidence should be
    able to sink a hypothesis that scores well on everything else.
    """

    #: Did the suspected cause happen when the incident started? The strongest single
    #: signal in practice, and the one a human checks first.
    temporal_correlation: float = 0.28
    #: Would a fault at this entity actually affect the entities reporting symptoms?
    topology_fit: float = 0.24
    #: How many *independent* lines of evidence support it.
    supporting_evidence: float = 0.22
    #: How much the supporting sources are trusted.
    source_reliability: float = 0.16
    #: How much of the suspected entity's blast radius is actually affected.
    entity_impact: float = 0.10

    #: Subtracted, not weighted in. One solid contradiction should outweigh several weak
    #: supports: a hypothesis the evidence argues against is not a near miss.
    contradiction_penalty: float = 0.35

    def positive_total(self) -> float:
        """Sum of the positive weights, for the normalisation assertion in tests."""
        return (
            self.temporal_correlation
            + self.topology_fit
            + self.supporting_evidence
            + self.source_reliability
            + self.entity_impact
        )


@dataclass(frozen=True, slots=True)
class ScoringThresholds:
    """When a ranking is strong enough to act on.

    Configurable because the right values are an empirical question, answered against the
    golden dataset rather than asserted here. The defaults below are what 18/18 of that
    dataset currently concludes correctly on, which is evidence rather than proof.
    """

    #: Below this, the investigation concludes ``no_actionable_root_cause`` however the
    #: hypotheses rank against each other. A weak best guess is worse than admitting there
    #: is no answer.
    min_score_to_conclude: float = 0.55
    #: The leader must beat the runner-up by this much. Two equally plausible explanations
    #: mean the investigation has not finished, not that the first one wins.
    min_margin_over_runner_up: float = 0.08
    #: Below this, another investigation round is worth running if any remain.
    min_score_to_stop_investigating: float = 0.70


@dataclass(frozen=True, slots=True)
class ScoreBreakdown:
    """One hypothesis's score and the factors that produced it."""

    hypothesis_id: str
    #: The deterministic score this module computed. This is what ranks.
    system_score: float
    #: What the model claimed about its own conclusion. Recorded, never ranked on.
    llm_confidence: float
    factors: dict[str, float] = field(default_factory=dict)
    #: Independent supporting groups, after de-duplication by entity and source.
    independent_support: int = 0
    independent_contradiction: int = 0
    notes: tuple[str, ...] = ()

    def explain(self) -> str:
        """A human-readable account of how the score was reached."""
        parts = [f"{name}={value:.3f}" for name, value in sorted(self.factors.items())]
        text = (
            f"{self.hypothesis_id}: system score {self.system_score:.3f} "
            f"(model said {self.llm_confidence:.2f}) from {', '.join(parts)}; "
            f"{self.independent_support} independent supporting group(s), "
            f"{self.independent_contradiction} contradicting"
        )
        if self.notes:
            text += ". " + " ".join(self.notes)
        return text


@dataclass(frozen=True, slots=True)
class Ranking:
    """The scored, ordered hypotheses and the conclusion drawn from them."""

    breakdowns: tuple[ScoreBreakdown, ...]
    #: ``None`` when the evidence does not justify a conclusion.
    leading_hypothesis_id: str | None
    root_cause_type: str
    root_entity: str | None
    confidence: float
    #: Why the conclusion is what it is, including why it is "no actionable root cause".
    rationale: str
    needs_another_round: bool

    @property
    def is_actionable(self) -> bool:
        return self.root_cause_type != NO_ACTIONABLE_ROOT_CAUSE

    def top(self, count: int = 3) -> tuple[ScoreBreakdown, ...]:
        """The strongest *count* hypotheses, for the harness's top-three metric."""
        return self.breakdowns[:count]


#: Sources whose evidence reports a symptom rather than a candidate cause. An alarm or a
#: degraded KPI says something is wrong *here*; a configuration record or a topology fact
#: says something about an entity without claiming it is affected.
_SYMPTOM_SOURCES: Final[frozenset[EvidenceSource]] = frozenset(
    {EvidenceSource.ALARM, EvidenceSource.KPI}
)


def derive_symptom_entities(context: InvestigationContext) -> frozenset[str]:
    """Entities actually reporting symptoms, derived from the evidence.

    Deliberately not the investigation scope. Triage puts an entity's *upstream chain* in
    scope precisely because that is where a cause might be, so the scope is a mix of
    suspects and victims. Scoring topology fit against that mix permanently caps the correct
    answer: a site cannot explain symptoms at its own parent link, so a hypothesis blaming
    the site scores at most the fraction of the scope that sits beneath it - however right it
    is.

    Using the entities that alarmed or degraded instead asks the question that matters:
    would a fault here explain what is actually broken.
    """
    return frozenset(
        item.entity for item in context.evidence.values() if item.source in _SYMPTOM_SOURCES
    )


def _independent_groups(
    evidence_ids: tuple[str, ...],
    context: InvestigationContext,
) -> list[Evidence]:
    """Reduce cited evidence to one representative per independent line of argument.

    Two reductions, both of which prevent the same mistake:

    * **By (entity, source).** Five ``cell_out_of_service`` alarms on one cell are one
      observation repeated, not five corroborating facts.
    * **By compaction lineage.** A summary and the records it replaced are the same evidence
      counted twice, so a summary's members are dropped when the summary itself is cited.

    The most confident member represents each group, since that is the strongest form in
    which the argument was actually made.
    """
    cited = [found for item_id in evidence_ids if (found := context.find_evidence(item_id))]

    covered_by_summary: set[str] = set()
    for item in cited:
        covered_by_summary.update(item.compacted_from)

    groups: dict[tuple[str, str], Evidence] = {}
    for item in cited:
        if item.id in covered_by_summary:
            continue
        key = (item.entity, item.source.value)
        current = groups.get(key)
        if current is None or item.confidence > current.confidence:
            groups[key] = item
    return sorted(groups.values(), key=lambda item: item.id)


def _temporal_correlation(
    supporting: list[Evidence],
    incident_start: datetime,
    *,
    window: timedelta = timedelta(minutes=30),
) -> float:
    """How tightly the supporting evidence clusters around the incident start.

    Scored on the *closest* piece of supporting evidence rather than the average: a cause is
    identified by the one record that coincides with the fault, and averaging in the
    corroborating detail that arrived an hour later would dilute exactly the signal being
    looked for.

    Returns 0 when nothing supports the hypothesis - there is no correlation to measure.
    """
    if not supporting:
        return 0.0

    closest = min(abs((item.observed_at - incident_start).total_seconds()) for item in supporting)
    span = window.total_seconds()
    if closest >= span:
        return 0.0
    # Linear decay: coincident scores 1.0, a full window away scores 0.
    return round(1.0 - closest / span, 4)


def _topology_fit(
    graph: nx.DiGraph,
    root_entity: str | None,
    symptom_entities: frozenset[str],
) -> tuple[float, str | None]:
    """What share of the symptoms a fault at *root_entity* would explain.

    This is the factor that separates a cause from a symptom. A cell that alarmed explains
    only itself; the site above it explains every cell at that site. A hypothesis whose
    blast radius does not reach the entities reporting symptoms is contradicted by the
    network model, whatever its alarms say.

    Returns the score and an optional note when the fit is poor enough to be worth saying
    out loud.
    """
    if root_entity is None or not symptom_entities:
        return 0.0, None
    if root_entity not in graph:
        return 0.0, f"{root_entity} is not in the topology"

    reachable = frozenset(descendants_of(graph, root_entity)) | {root_entity}
    explained = symptom_entities & reachable
    fit = len(explained) / len(symptom_entities)

    note = None
    if fit < 0.5:
        unexplained = sorted(symptom_entities - reachable)[:3]
        note = (
            f"a fault at {root_entity} would not explain {len(symptom_entities - reachable)} "
            f"of the affected entities (for example {', '.join(unexplained)})"
        )
    return round(fit, 4), note


def _source_reliability(supporting: list[Evidence]) -> float:
    """How trustworthy the supporting sources are, best source first.

    Scored on the strongest source rather than the mean. One configuration-audit record is
    better grounds than a dozen log lines, and averaging would let volume dilute it.
    """
    if not supporting:
        return 0.0
    return round(max(SOURCE_RELIABILITY.get(item.source.value, 0.5) for item in supporting), 4)


def _entity_impact(
    graph: nx.DiGraph,
    root_entity: str | None,
    symptom_entities: frozenset[str],
) -> float:
    """How much of the suspected entity's blast radius is actually affected.

    Guards against over-blaming upstream. A core node explains every symptom in the network
    trivially, because everything depends on it - but if only three cells at one site are
    affected, almost none of the core's blast radius is, and this factor says so.
    """
    if root_entity is None or root_entity not in graph:
        return 0.0
    downstream = frozenset(descendants_of(graph, root_entity))
    if not downstream:
        # A leaf entity such as a cell. It affects only itself, which it does completely.
        return 1.0 if root_entity in symptom_entities else 0.0
    return round(len(symptom_entities & downstream) / len(downstream), 4)


def score_hypothesis(
    hypothesis: Hypothesis,
    context: InvestigationContext,
    graph: nx.DiGraph,
    *,
    incident_start: datetime,
    symptom_entities: frozenset[str],
    weights: ScoringWeights | None = None,
) -> ScoreBreakdown:
    """Score one hypothesis from the evidence.

    Pure and deterministic: the same hypothesis against the same context always produces the
    same score.
    """
    settings = weights or ScoringWeights()
    supporting = _independent_groups(hypothesis.supporting_evidence, context)
    contradicting = _independent_groups(hypothesis.contradicting_evidence, context)

    temporal = _temporal_correlation(supporting, incident_start)
    topology, topology_note = _topology_fit(graph, hypothesis.root_entity, symptom_entities)
    reliability = _source_reliability(supporting)
    impact = _entity_impact(graph, hypothesis.root_entity, symptom_entities)

    # Diminishing returns on breadth of support: the second independent line of evidence
    # adds far more than the fifth, and without a ceiling a hypothesis could be ranked
    # first on volume alone.
    support = min(1.0, len(supporting) / 4.0)

    positive = (
        settings.temporal_correlation * temporal
        + settings.topology_fit * topology
        + settings.supporting_evidence * support
        + settings.source_reliability * reliability
        + settings.entity_impact * impact
    )

    # Contradictions scale with their own breadth, capped so that a single contradiction
    # is a serious mark against a hypothesis without being automatically fatal.
    contradiction = min(1.0, len(contradicting) / 2.0)
    penalty = settings.contradiction_penalty * contradiction

    notes: list[str] = []
    if topology_note:
        notes.append(topology_note)
    if not supporting:
        notes.append("no supporting evidence")
    if contradicting:
        entities = ", ".join(sorted({item.entity for item in contradicting})[:3])
        notes.append(f"contradicted by evidence on {entities}")
    if len(hypothesis.supporting_evidence) > len(supporting):
        notes.append(
            f"{len(hypothesis.supporting_evidence)} cited evidence items reduce to "
            f"{len(supporting)} independent group(s)"
        )

    return ScoreBreakdown(
        hypothesis_id=hypothesis.id,
        system_score=round(max(0.0, min(1.0, positive - penalty)), 4),
        llm_confidence=round(hypothesis.score, 4),
        factors={
            "temporal_correlation": temporal,
            "topology_fit": topology,
            "supporting_evidence": round(support, 4),
            "source_reliability": reliability,
            "entity_impact": impact,
            "contradiction_penalty": round(penalty, 4),
        },
        independent_support=len(supporting),
        independent_contradiction=len(contradicting),
        notes=tuple(notes),
    )


def rank_hypotheses(
    context: InvestigationContext,
    graph: nx.DiGraph,
    *,
    incident_start: datetime,
    symptom_entities: frozenset[str] | None = None,
    weights: ScoringWeights | None = None,
    thresholds: ScoringThresholds | None = None,
) -> Ranking:
    """Score every hypothesis and draw a conclusion.

    Args:
        context: The investigation context to score from.
        graph: Network topology, for the structural factors.
        incident_start: When the fault began, for temporal correlation.
        symptom_entities: Entities actually reporting symptoms. Defaults to those with
            alarm or KPI evidence - see :func:`derive_symptom_entities`.
        weights: Factor weights.
        thresholds: When a ranking is strong enough to act on.

    Returns:
        The ranking, including ``no_actionable_root_cause`` when nothing is strong enough.
    """
    limits = thresholds or ScoringThresholds()
    symptoms = (
        symptom_entities if symptom_entities is not None else derive_symptom_entities(context)
    )

    breakdowns = tuple(
        sorted(
            (
                score_hypothesis(
                    hypothesis,
                    context,
                    graph,
                    incident_start=incident_start,
                    symptom_entities=symptoms,
                    weights=weights,
                )
                for hypothesis in context.hypotheses.values()
            ),
            # Ties break on identifier so the ordering is reproducible; top-1 accuracy must
            # not depend on dictionary iteration order.
            key=lambda item: (-item.system_score, item.hypothesis_id),
        )
    )

    if not breakdowns:
        return Ranking(
            breakdowns=(),
            leading_hypothesis_id=None,
            root_cause_type=NO_ACTIONABLE_ROOT_CAUSE,
            root_entity=None,
            confidence=0.0,
            rationale="no hypotheses were proposed",
            needs_another_round=True,
        )

    leader = breakdowns[0]
    runner_up = breakdowns[1] if len(breakdowns) > 1 else None
    margin = leader.system_score - (runner_up.system_score if runner_up else 0.0)
    hypothesis = context.hypotheses[leader.hypothesis_id]

    if leader.system_score < limits.min_score_to_conclude:
        return Ranking(
            breakdowns=breakdowns,
            leading_hypothesis_id=leader.hypothesis_id,
            root_cause_type=NO_ACTIONABLE_ROOT_CAUSE,
            root_entity=None,
            confidence=leader.system_score,
            rationale=(
                f"the strongest hypothesis scored {leader.system_score:.2f}, below the "
                f"{limits.min_score_to_conclude:.2f} needed to conclude. {leader.explain()}"
            ),
            needs_another_round=True,
        )

    if runner_up is not None and margin < limits.min_margin_over_runner_up:
        return Ranking(
            breakdowns=breakdowns,
            leading_hypothesis_id=leader.hypothesis_id,
            root_cause_type=NO_ACTIONABLE_ROOT_CAUSE,
            root_entity=None,
            confidence=leader.system_score,
            rationale=(
                f"{leader.hypothesis_id} ({leader.system_score:.2f}) and "
                f"{runner_up.hypothesis_id} ({runner_up.system_score:.2f}) are too close to "
                f"separate; a margin of {limits.min_margin_over_runner_up:.2f} is required. "
                "Two equally plausible explanations mean the investigation is unfinished."
            ),
            needs_another_round=True,
        )

    return Ranking(
        breakdowns=breakdowns,
        leading_hypothesis_id=leader.hypothesis_id,
        root_cause_type=hypothesis.root_cause_type or NO_ACTIONABLE_ROOT_CAUSE,
        root_entity=hypothesis.root_entity,
        confidence=leader.system_score,
        rationale=leader.explain(),
        needs_another_round=leader.system_score < limits.min_score_to_stop_investigating,
    )
