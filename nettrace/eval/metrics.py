"""Deterministic grading.

Pure functions over a finished context and its ground truth. No database, no model, no clock -
so every number here is reproducible from the two inputs, and a disagreement between two runs
is a real difference rather than a measurement artefact.

**Metric names say what is actually counted.** "Evidence recall" would be a lie here: ground
truth lists the *entities* a fault involved, not the evidence items a correct investigation
should have found, so what can honestly be measured is whether each of those entities has any
evidence in the final context. That is entity coverage, and it is named that way. Inventing a
denominator to make the metric sound stronger would be fabricating a measurement.

**Nothing is averaged across failure modes with different costs.** Abstaining on a real fault
and confidently naming the wrong cause are both wrong, but one sends an engineer to read the
report and the other sends them to restart the wrong site. They are counted separately and
never summed into a single accuracy figure.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

import networkx as nx

from nettrace.context.schemas import Evidence, EvidenceSource, InvestigationContext
from nettrace.eval.dataset import Truth
from nettrace.graph.scoring import NO_ACTIONABLE_ROOT_CAUSE, Ranking
from nettrace.simulator.topology import ancestors_of

#: Sources that describe the network rather than the incident. Topology facts exist for every
#: entity in scope by construction, so counting them in precision would measure how wide the
#: scope was, not how well the investigation stayed on it.
_STRUCTURAL_SOURCES: Final[frozenset[EvidenceSource]] = frozenset({EvidenceSource.TOPOLOGY})


@dataclass(frozen=True, slots=True)
class ConclusionGrade:
    """Whether the investigation reached the right answer."""

    root_cause_correct: bool
    root_entity_correct: bool
    #: True when the truth appears anywhere in the ranked hypotheses the scorer produced,
    #: even if it did not lead. A system that holds the right answer in second place is a
    #: ranking problem; one that never formed it is an evidence problem.
    truth_in_top_three: bool

    #: Abstained when there was a real fault. A safe failure: the report says it could not
    #: conclude, and a human reads the evidence.
    missed_real_fault: bool
    #: Concluded a cause when the truth is that there is none, or named the wrong cause.
    #: The unsafe failure - this is what sends somebody to fix the wrong thing.
    wrong_cause_asserted: bool
    #: Correctly declined to invent a cause for a noise-only incident.
    correct_abstention: bool

    predicted_root_cause: str
    predicted_root_entity: str | None
    system_confidence: float

    @property
    def fully_correct(self) -> bool:
        """Right cause *and* right entity.

        Both, because "a bad configuration push somewhere" is not an actionable conclusion.
        For a noise-only incident the entity is legitimately absent, and a correct abstention
        counts as fully correct.
        """
        if not self.root_cause_correct:
            return False
        return self.root_entity_correct


@dataclass(frozen=True, slots=True)
class ContextGrade:
    """Whether the answer was derivable from the context the investigation built.

    This is the half that an accuracy figure cannot show. A run that concluded correctly from
    a context that never contained the root entity got lucky; a run that failed with complete
    coverage failed at reasoning rather than at collection. The remedies are opposite, so the
    two have to be distinguishable.
    """

    #: Relevant entities with at least one piece of evidence in the final context.
    entity_coverage: float
    #: Coverage restricted to the root entity and the chain above it - the entities that
    #: could *be* the cause. This is the one that has to be high: a gap here means the
    #: investigation could not have found the answer from the evidence it held.
    cause_side_coverage: float
    #: Coverage of everything else the fault touched - the blast radius and the neighbours
    #: traffic shifted onto. A gap here means the impact was not fully assessed, which is a
    #: thinner report rather than a wrong one, and is partly deliberate: triage includes an
    #: entity only if evidence about it could change the conclusion, and a downstream cell
    #: cannot be the cause of its own site's power failure.
    impact_side_coverage: float
    #: Whether the true root entity had any evidence at all. A zero here means the answer was
    #: not in the context and no amount of reasoning could have found it.
    root_entity_covered: bool
    #: Share of non-structural evidence that concerns a relevant entity. Measures scope
    #: discipline, *not* correctness: an investigation must look at entities before it knows
    #: they are irrelevant, so a precision below 1.0 is expected and only a collapse is a
    #: signal.
    context_precision: float

    evidence_count: int
    archived_evidence_count: int
    hypothesis_count: int
    #: Hypotheses citing evidence that is not in the context. Should always be zero - the
    #: patch validator exists to make it impossible - so a non-zero value is a bug, not a
    #: quality score.
    dangling_citations: int
    #: Evidence identifiers a model cited that never existed, summed over the run's steps.
    phantom_references: int
    open_question_count: int
    unanswered_question_count: int


@dataclass(frozen=True, slots=True)
class CostGrade:
    """What the answer cost.

    Measured from the recorded steps rather than estimated. An investigation that is right
    and costs five times the budget is not a success, and the only way that is visible is if
    cost is graded alongside accuracy.
    """

    total_tokens: int
    input_tokens: int
    output_tokens: int
    step_count: int
    context_versions: int
    rounds: int
    retries: int
    timeouts: int
    wall_clock_seconds: float
    #: Steps that did not end ``ok``. A conclusion reached with a degraded analyst is weaker
    #: than the same conclusion reached with all four.
    degraded_steps: int


def grade_conclusion(
    ranking: Ranking,
    truth: Truth,
    context: InvestigationContext,
) -> ConclusionGrade:
    """Compare what the investigation concluded with what actually happened.

    The comparison is label to label. Both sides come from the same enumeration precisely so
    this can be an equality check rather than an interpretation - a free-text conclusion
    saying "configuration issue on the site" against a truth of ``bad_config_push`` could
    only be graded by guessing.

    *context* is needed to resolve the ranked hypothesis identifiers back to what they assert.
    An identifier encodes its cause and a digest of its entity, so it could be matched by
    prefix - but that would silently accept the right cause at the wrong entity, which is the
    exact mistake the top-three metric is supposed to be able to see.
    """
    predicted = ranking.root_cause_type
    abstained = predicted == NO_ACTIONABLE_ROOT_CAUSE

    cause_correct = predicted == truth.root_cause_type
    # Entities are compared only when a cause was named. An abstention has no entity, and
    # marking that "incorrect" would penalise the same failure twice.
    entity_correct = (
        truth.root_entity is None if abstained else ranking.root_entity == truth.root_entity
    )

    in_top_three = False
    for breakdown in ranking.top(3):
        hypothesis = context.hypotheses.get(breakdown.hypothesis_id)
        if hypothesis is None:
            continue
        if (
            hypothesis.root_cause_type == truth.root_cause_type
            and hypothesis.root_entity == truth.root_entity
        ):
            in_top_three = True
            break

    return ConclusionGrade(
        root_cause_correct=cause_correct,
        root_entity_correct=entity_correct,
        truth_in_top_three=in_top_three or cause_correct,
        missed_real_fault=abstained and truth.is_actionable,
        wrong_cause_asserted=not abstained and not (cause_correct and entity_correct),
        correct_abstention=abstained and not truth.is_actionable,
        predicted_root_cause=predicted,
        predicted_root_entity=ranking.root_entity,
        system_confidence=ranking.confidence,
    )


def split_relevant_entities(
    truth: Truth,
    graph: nx.DiGraph,
) -> tuple[frozenset[str], frozenset[str]]:
    """Partition the relevant entities into the cause side and the impact side.

    The cause side is the root entity and its ancestors: the only entities a fault could have
    originated at, given that causation in this topology runs downwards. Everything else a
    fault touched - its own children, and the neighbours traffic moved to - is impact.

    The partition is computed from the topology rather than listed in ground truth, so it
    stays correct when a scenario's relevant set changes.
    """
    if truth.root_entity is None or truth.root_entity not in graph:
        return frozenset(), truth.relevant_entities

    cause_side = frozenset({truth.root_entity, *ancestors_of(graph, truth.root_entity)})
    return (
        truth.relevant_entities & cause_side,
        truth.relevant_entities - cause_side,
    )


def entity_coverage(context: InvestigationContext, truth: Truth) -> float:
    """Share of the fault's relevant entities that have evidence in the final context.

    Archived evidence counts. Compaction moves evidence out of the active set without
    destroying it, and an entity whose evidence was summarised is still covered - penalising
    compaction here would make the metric argue against the feature it is meant to assess.
    """
    if not truth.relevant_entities:
        return 1.0

    covered = {item.entity for item in context.all_evidence().values()}
    found = truth.relevant_entities & covered
    return len(found) / len(truth.relevant_entities)


def context_precision(context: InvestigationContext, truth: Truth) -> float:
    """Share of substantive evidence that concerns a relevant entity.

    Topology facts are excluded from both sides: they exist for every entity in scope by
    construction, so including them would measure the breadth of the scope rather than the
    discipline of the collection.

    For a noise-only incident there are no relevant entities, so every piece of evidence is
    about something irrelevant - which is correct and not a failure. The metric is reported as
    not applicable there rather than as zero.
    """
    substantive = [
        item for item in context.all_evidence().values() if item.source not in _STRUCTURAL_SOURCES
    ]
    if not substantive or not truth.relevant_entities:
        return 1.0

    relevant = [item for item in substantive if item.entity in truth.relevant_entities]
    return len(relevant) / len(substantive)


def grade_context(
    context: InvestigationContext,
    truth: Truth,
    graph: nx.DiGraph,
    *,
    phantom_references: int = 0,
) -> ContextGrade:
    """Measure the context the investigation finished with.

    *graph* is needed to tell the cause side from the impact side. Blending them into one
    coverage figure was the harness's own first mistake: a site power failure covering the
    site and all three of its cells but not the two neighbouring sites scored 50%, which
    reads as a serious gap and is in fact a complete account of the cause with a partial
    account of the impact.
    """
    cause_entities, impact_entities = split_relevant_entities(truth, graph)
    evidence = context.all_evidence()

    return ContextGrade(
        entity_coverage=entity_coverage(context, truth),
        cause_side_coverage=coverage_of(evidence, cause_entities),
        impact_side_coverage=coverage_of(evidence, impact_entities),
        root_entity_covered=(
            truth.root_entity is None
            or any(item.entity == truth.root_entity for item in context.all_evidence().values())
        ),
        context_precision=context_precision(context, truth),
        evidence_count=len(context.evidence),
        archived_evidence_count=len(context.archived_evidence),
        hypothesis_count=len(context.hypotheses),
        dangling_citations=len(context.dangling_evidence_references()),
        phantom_references=phantom_references,
        open_question_count=len(context.open_questions),
        unanswered_question_count=sum(
            1 for question in context.open_questions.values() if question.answer is None
        ),
    )


def coverage_of(evidence: dict[str, Evidence], entities: frozenset[str]) -> float:
    """Share of *entities* that appear in *evidence*.

    Shared by the context grade and the handoff probe, which ask the same question of
    different evidence sets - the whole context, and the slice one agent was actually shown.
    """
    if not entities:
        return 1.0
    present = {item.entity for item in evidence.values()}
    return len(entities & present) / len(entities)
