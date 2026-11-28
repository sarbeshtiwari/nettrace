"""Deterministic root-cause scoring.

The properties that matter: the ranking is reproducible, it does not inherit the model's
own confidence, correlated evidence is not counted twice, a hypothesis whose blast radius
misses the symptoms is penalised, and a weak field concludes "no actionable root cause"
rather than promoting its best guess.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nettrace.context.schemas import Evidence, EvidenceSource, evidence_id
from nettrace.graph.scoring import (
    NO_ACTIONABLE_ROOT_CAUSE,
    ScoringThresholds,
    ScoringWeights,
    rank_hypotheses,
    score_hypothesis,
)
from nettrace.simulator.topology import build_topology
from tests.factories import BASE_TIME, make_context, make_evidence, make_hypothesis

GRAPH = build_topology()
T0 = BASE_TIME

#: A realistic symptom set: the locked cell and its site.
SYMPTOMS = frozenset({"cell:BLR-0142", "site:BLR-014"})


def _config_evidence(minutes: float = 0.0, confidence: float = 0.95) -> Evidence:
    return make_evidence(
        key="cfg-lock",
        source=EvidenceSource.CONFIG_CHANGE,
        entity="site:BLR-014",
        minutes=minutes,
        confidence=confidence,
    )


def _alarm_evidence(minutes: float = 3.0, key: str = "alm-1", confidence: float = 0.9) -> Evidence:
    return make_evidence(
        key=key,
        source=EvidenceSource.ALARM,
        entity="cell:BLR-0142",
        minutes=minutes,
        confidence=confidence,
    )


# --- weights and configuration -----------------------------------------------------


def test_the_positive_weights_are_normalised() -> None:
    """Scores are comparable only if the positive factors sum to one."""
    assert ScoringWeights().positive_total() == pytest.approx(1.0)


def test_contradiction_is_a_penalty_not_a_weighted_factor() -> None:
    """A hypothesis the evidence argues against is not a near miss."""
    weights = ScoringWeights()
    assert weights.contradiction_penalty > weights.supporting_evidence


# --- the seven factors ---------------------------------------------------------------


def test_a_well_supported_hypothesis_scores_highly() -> None:
    config = _config_evidence()
    alarm = _alarm_evidence()
    hypothesis = make_hypothesis(
        supporting=(config.id, alarm.id),
        score=0.4,
        root_entity="site:BLR-014",
    )
    context = make_context(evidence=[config, alarm], hypotheses=[hypothesis])

    breakdown = score_hypothesis(
        hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )

    assert breakdown.system_score > 0.6
    assert breakdown.factors["temporal_correlation"] == 1.0, "the change landed at T0"
    assert breakdown.factors["topology_fit"] == 1.0, "the site explains both symptoms"
    assert breakdown.independent_support == 2


def test_the_system_score_is_independent_of_what_the_model_claimed() -> None:
    """The central separation: a confident model cannot talk its way up the ranking."""
    config = _config_evidence()
    modest = make_hypothesis(
        hypothesis_id="hyp-modest", supporting=(config.id,), score=0.1, root_entity="site:BLR-014"
    )
    boastful = make_hypothesis(
        hypothesis_id="hyp-boastful",
        supporting=(config.id,),
        score=0.99,
        root_entity="site:BLR-014",
    )
    context = make_context(evidence=[config], hypotheses=[modest, boastful])

    scores = {
        hypothesis.id: score_hypothesis(
            hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
        )
        for hypothesis in (modest, boastful)
    }

    assert scores["hyp-modest"].system_score == scores["hyp-boastful"].system_score
    # The claim is recorded, just not acted on.
    assert scores["hyp-modest"].llm_confidence == 0.1
    assert scores["hyp-boastful"].llm_confidence == 0.99


def test_temporal_correlation_decays_with_distance_from_the_incident() -> None:
    """The closest supporting evidence is what identifies a cause."""
    at_t0 = _config_evidence(minutes=0)
    much_later = _config_evidence(minutes=29)

    scores = []
    for evidence in (at_t0, much_later):
        hypothesis = make_hypothesis(supporting=(evidence.id,), root_entity="site:BLR-014")
        context = make_context(evidence=[evidence], hypotheses=[hypothesis])
        scores.append(
            score_hypothesis(
                hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
            ).factors["temporal_correlation"]
        )

    assert scores[0] == 1.0
    assert 0.0 < scores[1] < 0.1


def test_evidence_outside_the_correlation_window_scores_zero() -> None:
    distant = _config_evidence(minutes=120)
    hypothesis = make_hypothesis(supporting=(distant.id,), root_entity="site:BLR-014")
    context = make_context(evidence=[distant], hypotheses=[hypothesis])

    breakdown = score_hypothesis(
        hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )
    assert breakdown.factors["temporal_correlation"] == 0.0


def test_a_cause_that_cannot_explain_the_symptoms_is_penalised() -> None:
    """The factor that separates a cause from a coincidence.

    A fault at an unrelated cell cannot explain symptoms at a different site, whatever
    alarms accompany it.
    """
    config = _config_evidence()
    wrong_entity = make_hypothesis(
        supporting=(config.id,),
        root_entity="cell:BLR-0201",
    )
    context = make_context(evidence=[config], hypotheses=[wrong_entity])

    breakdown = score_hypothesis(
        wrong_entity, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )

    assert breakdown.factors["topology_fit"] == 0.0
    assert any("would not explain" in note for note in breakdown.notes)


def test_a_site_outranks_its_own_cell_when_the_whole_site_is_affected() -> None:
    """The loudest entity is usually a symptom; the cause sits above it."""
    config = _config_evidence()
    cell_hypothesis = make_hypothesis(
        hypothesis_id="hyp-cell", supporting=(config.id,), root_entity="cell:BLR-0142"
    )
    site_hypothesis = make_hypothesis(
        hypothesis_id="hyp-site", supporting=(config.id,), root_entity="site:BLR-014"
    )
    context = make_context(evidence=[config], hypotheses=[cell_hypothesis, site_hypothesis])

    cell_score = score_hypothesis(
        cell_hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )
    site_score = score_hypothesis(
        site_hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )

    assert site_score.system_score > cell_score.system_score


def test_blaming_a_core_for_a_local_fault_is_penalised_on_impact() -> None:
    """A core explains every symptom trivially; entity impact says how little it explains.

    Without this factor, the upstream-most entity would always win, because everything
    depends on it.
    """
    config = _config_evidence()
    core_hypothesis = make_hypothesis(
        hypothesis_id="hyp-core", supporting=(config.id,), root_entity="core:CORE-01"
    )
    site_hypothesis = make_hypothesis(
        hypothesis_id="hyp-site", supporting=(config.id,), root_entity="site:BLR-014"
    )
    context = make_context(evidence=[config], hypotheses=[core_hypothesis, site_hypothesis])

    core_score = score_hypothesis(
        core_hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )
    site_score = score_hypothesis(
        site_hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )

    assert core_score.factors["entity_impact"] < site_score.factors["entity_impact"]
    assert site_score.system_score > core_score.system_score


def test_source_reliability_follows_the_strongest_source() -> None:
    """One audit record is better grounds than a dozen log lines."""
    log = make_evidence(
        key="log-1", source=EvidenceSource.LOG, entity="site:BLR-014", confidence=0.7
    )
    config = _config_evidence()

    log_only = make_hypothesis(
        hypothesis_id="hyp-log", supporting=(log.id,), root_entity="site:BLR-014"
    )
    with_config = make_hypothesis(
        hypothesis_id="hyp-cfg", supporting=(log.id, config.id), root_entity="site:BLR-014"
    )
    context = make_context(evidence=[log, config], hypotheses=[log_only, with_config])

    log_score = score_hypothesis(
        log_only, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )
    config_score = score_hypothesis(
        with_config, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )

    assert config_score.factors["source_reliability"] > log_score.factors["source_reliability"]


def test_contradicting_evidence_reduces_the_score() -> None:
    config = _config_evidence()
    contradiction = make_evidence(
        key="kpi-healthy",
        source=EvidenceSource.KPI,
        entity="cell:BLR-0142",
        minutes=10,
        confidence=0.85,
    )

    clean = make_hypothesis(
        hypothesis_id="hyp-clean", supporting=(config.id,), root_entity="site:BLR-014"
    )
    contradicted = make_hypothesis(
        hypothesis_id="hyp-contradicted",
        supporting=(config.id,),
        contradicting=(contradiction.id,),
        root_entity="site:BLR-014",
    )
    context = make_context(evidence=[config, contradiction], hypotheses=[clean, contradicted])

    clean_score = score_hypothesis(
        clean, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )
    contradicted_score = score_hypothesis(
        contradicted, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )

    assert contradicted_score.system_score < clean_score.system_score
    assert contradicted_score.factors["contradiction_penalty"] > 0
    assert any("contradicted by" in note for note in contradicted_score.notes)


# --- double counting ---------------------------------------------------------------------


def test_repeated_evidence_on_one_entity_counts_once() -> None:
    """Five alarms on one cell are one observation repeated, not five facts.

    Without this, the noisiest hypothesis always wins - and the noisiest entity is usually
    a symptom rather than the cause.
    """
    alarms = [_alarm_evidence(minutes=3 + index, key=f"alm-{index}") for index in range(5)]
    hypothesis = make_hypothesis(
        supporting=tuple(item.id for item in alarms), root_entity="site:BLR-014"
    )
    context = make_context(evidence=alarms, hypotheses=[hypothesis])

    breakdown = score_hypothesis(
        hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )

    assert breakdown.independent_support == 1, "same entity, same source"
    assert any("reduce to 1 independent group" in note for note in breakdown.notes)


def test_evidence_from_different_sources_counts_separately() -> None:
    """Corroboration across sources is real corroboration."""
    alarm = _alarm_evidence()
    log = make_evidence(key="log-1", source=EvidenceSource.LOG, entity="cell:BLR-0142", minutes=2)
    kpi = make_evidence(key="kpi-1", source=EvidenceSource.KPI, entity="cell:BLR-0142", minutes=5)
    hypothesis = make_hypothesis(supporting=(alarm.id, log.id, kpi.id), root_entity="site:BLR-014")
    context = make_context(evidence=[alarm, log, kpi], hypotheses=[hypothesis])

    breakdown = score_hypothesis(
        hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )
    assert breakdown.independent_support == 3


def test_a_compaction_summary_does_not_count_alongside_its_members() -> None:
    """A summary and the records it replaced are the same evidence twice."""
    members = [
        make_evidence(
            key=f"log-{index}", source=EvidenceSource.LOG, entity="site:BLR-014", minutes=index
        )
        for index in range(3)
    ]
    summary = make_evidence(
        key="summary",
        source=EvidenceSource.DERIVED,
        entity="site:BLR-014",
        minutes=0,
        compacted_from=tuple(item.id for item in members),
    )
    hypothesis = make_hypothesis(
        supporting=(summary.id, *[item.id for item in members]),
        root_entity="site:BLR-014",
    )
    context = make_context(evidence=[*members, summary], hypotheses=[hypothesis])

    breakdown = score_hypothesis(
        hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )

    assert breakdown.independent_support == 1, "the summary stands for its members"


def test_support_has_diminishing_returns() -> None:
    """Breadth should help, but volume alone must not carry a hypothesis to first place."""
    few = [
        make_evidence(key=f"e-{i}", source=EvidenceSource.LOG, entity=f"cell:BLR-01{i}1", minutes=i)
        for i in range(2)
    ]
    many = [
        make_evidence(key=f"e-{i}", source=EvidenceSource.LOG, entity=f"cell:BLR-01{i}1", minutes=i)
        for i in range(9)
    ]

    results = []
    for evidence in (few, many):
        hypothesis = make_hypothesis(
            supporting=tuple(item.id for item in evidence), root_entity="site:BLR-014"
        )
        context = make_context(evidence=evidence, hypotheses=[hypothesis])
        results.append(
            score_hypothesis(
                hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
            ).factors["supporting_evidence"]
        )

    assert results[1] > results[0]
    assert results[1] <= 1.0, "the factor is capped"


def test_a_hypothesis_with_no_evidence_scores_near_zero() -> None:
    hypothesis = make_hypothesis(supporting=(), root_entity="site:BLR-014")
    context = make_context(hypotheses=[hypothesis])

    breakdown = score_hypothesis(
        hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )

    assert breakdown.factors["temporal_correlation"] == 0.0
    assert breakdown.factors["source_reliability"] == 0.0
    assert "no supporting evidence" in breakdown.notes


# --- ranking and the no-cause conclusion ---------------------------------------------------


def test_ranking_orders_by_system_score_and_is_reproducible() -> None:
    config = _config_evidence()
    alarm = _alarm_evidence()
    strong = make_hypothesis(
        hypothesis_id="hyp-strong",
        supporting=(config.id, alarm.id),
        root_entity="site:BLR-014",
        score=0.1,
    )
    weak = make_hypothesis(
        hypothesis_id="hyp-weak",
        supporting=(),
        root_entity="cell:BLR-0201",
        score=0.99,
    )
    context = make_context(
        evidence=[config, alarm], hypotheses=[strong, weak], scope_entities=tuple(SYMPTOMS)
    )

    first = rank_hypotheses(context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS)
    second = rank_hypotheses(context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS)

    assert first.breakdowns[0].hypothesis_id == "hyp-strong"
    assert [b.hypothesis_id for b in first.breakdowns] == [
        b.hypothesis_id for b in second.breakdowns
    ]


def test_an_empty_field_concludes_no_actionable_root_cause() -> None:
    ranking = rank_hypotheses(make_context(), GRAPH, incident_start=T0)

    assert ranking.root_cause_type == NO_ACTIONABLE_ROOT_CAUSE
    assert ranking.root_entity is None
    assert not ranking.is_actionable
    assert ranking.needs_another_round
    assert "no hypotheses" in ranking.rationale


def test_a_weak_leader_concludes_no_actionable_root_cause() -> None:
    """The noise-only scenario's correct answer.

    A weak best guess reported as a conclusion is worse than admitting there is no answer,
    because in production most alarms are not incidents.
    """
    stray = make_evidence(
        key="log-stray", source=EvidenceSource.LOG, entity="cell:BLR-0201", minutes=90
    )
    weak = make_hypothesis(supporting=(stray.id,), root_entity="cell:BLR-0201", score=0.8)
    context = make_context(evidence=[stray], hypotheses=[weak])

    ranking = rank_hypotheses(
        context, GRAPH, incident_start=T0, symptom_entities=frozenset({"cell:BLR-0142"})
    )

    assert ranking.root_cause_type == NO_ACTIONABLE_ROOT_CAUSE
    assert ranking.leading_hypothesis_id == weak.id, "the leader is still reported"
    assert "below the" in ranking.rationale


def test_two_equally_plausible_explanations_do_not_produce_a_winner() -> None:
    """A tie means the investigation is unfinished, not that the first one wins."""
    config = _config_evidence()
    first = make_hypothesis(
        hypothesis_id="hyp-a", supporting=(config.id,), root_entity="site:BLR-014"
    )
    second = make_hypothesis(
        hypothesis_id="hyp-b", supporting=(config.id,), root_entity="site:BLR-014"
    )
    context = make_context(evidence=[config], hypotheses=[first, second])

    ranking = rank_hypotheses(
        context,
        GRAPH,
        incident_start=T0,
        symptom_entities=SYMPTOMS,
        thresholds=ScoringThresholds(min_score_to_conclude=0.1, min_margin_over_runner_up=0.2),
    )

    assert ranking.root_cause_type == NO_ACTIONABLE_ROOT_CAUSE
    assert "too close to separate" in ranking.rationale


def test_a_strong_leader_produces_an_actionable_conclusion() -> None:
    config = _config_evidence()
    alarm = _alarm_evidence()
    kpi = make_evidence(
        key="kpi-avail", source=EvidenceSource.KPI, entity="cell:BLR-0142", minutes=5
    )
    strong = make_hypothesis(
        supporting=(config.id, alarm.id, kpi.id),
        root_entity="site:BLR-014",
        root_cause_type="bad_config_push",
    )
    context = make_context(evidence=[config, alarm, kpi], hypotheses=[strong])

    ranking = rank_hypotheses(context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS)

    assert ranking.is_actionable
    assert ranking.root_cause_type == "bad_config_push"
    assert ranking.root_entity == "site:BLR-014"
    assert ranking.confidence > 0.55


def test_thresholds_are_configurable() -> None:
    """The right values are an empirical question, settled against the golden dataset."""
    config = _config_evidence()
    hypothesis = make_hypothesis(supporting=(config.id,), root_entity="site:BLR-014")
    context = make_context(evidence=[config], hypotheses=[hypothesis])

    strict = rank_hypotheses(
        context,
        GRAPH,
        incident_start=T0,
        symptom_entities=SYMPTOMS,
        thresholds=ScoringThresholds(min_score_to_conclude=0.99),
    )
    lenient = rank_hypotheses(
        context,
        GRAPH,
        incident_start=T0,
        symptom_entities=SYMPTOMS,
        thresholds=ScoringThresholds(min_score_to_conclude=0.1),
    )

    assert not strict.is_actionable
    assert lenient.is_actionable


def test_the_top_three_are_available_for_accuracy_measurement() -> None:
    config = _config_evidence()
    hypotheses = [
        make_hypothesis(
            hypothesis_id=f"hyp-{index}", supporting=(config.id,), root_entity="site:BLR-014"
        )
        for index in range(5)
    ]
    context = make_context(evidence=[config], hypotheses=hypotheses)

    ranking = rank_hypotheses(context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS)
    assert len(ranking.top(3)) == 3
    assert len(ranking.breakdowns) == 5


def test_every_breakdown_exposes_the_factors_behind_its_position() -> None:
    """A ranked hypothesis must be explainable without re-deriving the score."""
    config = _config_evidence()
    hypothesis = make_hypothesis(supporting=(config.id,), root_entity="site:BLR-014")
    context = make_context(evidence=[config], hypotheses=[hypothesis])

    breakdown = rank_hypotheses(
        context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    ).breakdowns[0]

    assert set(breakdown.factors) == {
        "temporal_correlation",
        "topology_fit",
        "supporting_evidence",
        "source_reliability",
        "entity_impact",
        "contradiction_penalty",
    }
    explanation = breakdown.explain()
    assert "system score" in explanation
    assert "model said" in explanation


# --- properties -------------------------------------------------------------------------------


@settings(max_examples=60, deadline=None)
@given(
    support_count=st.integers(min_value=0, max_value=8),
    contradiction_count=st.integers(min_value=0, max_value=4),
    offset=st.integers(min_value=0, max_value=200),
    claimed=st.floats(min_value=0.0, max_value=1.0),
)
def test_the_score_is_always_a_probability(
    support_count: int, contradiction_count: int, offset: int, claimed: float
) -> None:
    """Property: however the evidence falls, the score stays in [0, 1]."""
    supporting = [
        make_evidence(
            key=f"s-{i}", source=EvidenceSource.LOG, entity=f"cell:BLR-01{i}1", minutes=offset + i
        )
        for i in range(support_count)
    ]
    contradicting = [
        make_evidence(
            key=f"c-{i}", source=EvidenceSource.KPI, entity=f"cell:BLR-02{i}1", minutes=offset + i
        )
        for i in range(contradiction_count)
    ]
    hypothesis = make_hypothesis(
        supporting=tuple(item.id for item in supporting),
        contradicting=tuple(item.id for item in contradicting),
        score=claimed,
        root_entity="site:BLR-014",
    )
    context = make_context(evidence=[*supporting, *contradicting], hypotheses=[hypothesis])

    breakdown = score_hypothesis(
        hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )
    assert 0.0 <= breakdown.system_score <= 1.0


@settings(max_examples=40, deadline=None)
@given(minutes=st.integers(min_value=0, max_value=400))
def test_moving_evidence_away_from_the_incident_never_raises_its_correlation(
    minutes: int,
) -> None:
    """Property: temporal correlation is monotonically non-increasing with distance."""
    near = _config_evidence(minutes=0)
    far = _config_evidence(minutes=minutes)

    scores = []
    for evidence in (near, far):
        hypothesis = make_hypothesis(supporting=(evidence.id,), root_entity="site:BLR-014")
        context = make_context(evidence=[evidence], hypotheses=[hypothesis])
        scores.append(
            score_hypothesis(
                hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
            ).factors["temporal_correlation"]
        )

    assert scores[0] >= scores[1]


def test_scoring_ignores_evidence_identifiers_it_cannot_resolve() -> None:
    """A citation the context cannot resolve must not crash the ranking.

    The patch validator prevents dangling citations, but the scorer is also reached from the
    evaluation harness over stored contexts, where it should degrade rather than fail.
    """
    phantom = evidence_id(EvidenceSource.ALARM, "ghost", T0 + timedelta(minutes=1))
    hypothesis = make_hypothesis(supporting=(phantom,), root_entity="site:BLR-014")
    context = make_context(hypotheses=[hypothesis])

    breakdown = score_hypothesis(
        hypothesis, context, GRAPH, incident_start=T0, symptom_entities=SYMPTOMS
    )
    assert breakdown.independent_support == 0
