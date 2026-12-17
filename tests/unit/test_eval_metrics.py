"""Grading, graded.

The harness is the thing that decides whether everything else works, so a bug here is worse
than a bug anywhere else: it does not break a run, it reports the wrong number and nobody
notices. These tests construct contexts and rankings by hand and check the arithmetic against
cases where the right answer is obvious by inspection.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from nettrace.context.schemas import (
    Evidence,
    EvidenceSource,
    Hypothesis,
    InvestigationContext,
    evidence_id,
)
from nettrace.eval.dataset import GoldenCase, GroundTruthError, Truth, read_truth
from nettrace.eval.metrics import (
    CostGrade,
    context_precision,
    entity_coverage,
    grade_conclusion,
    grade_context,
    split_relevant_entities,
)
from nettrace.eval.report import RunMetadata, render
from nettrace.eval.runner import CaseResult
from nettrace.graph.scoring import Ranking, ScoreBreakdown
from nettrace.simulator.topology import build_topology

MOMENT = datetime(2026, 12, 1, 5, 0, tzinfo=UTC)


def _truth(
    *,
    root_cause: str = "bad_config_push",
    root_entity: str | None = "site:BLR-004",
    relevant: tuple[str, ...] = ("site:BLR-004", "cell:BLR-0041"),
) -> Truth:
    return Truth(
        root_cause_type=root_cause,
        root_entity=root_entity,
        incident_start=MOMENT,
        relevant_entities=frozenset(relevant),
        trigger_alarm_id="alm-test",
    )


def _evidence(entity: str, *, source: EvidenceSource = EvidenceSource.ALARM) -> Evidence:
    return Evidence(
        id=evidence_id(source, f"{entity}-{source.value}", MOMENT),
        source=source,
        entity=entity,
        observed_at=MOMENT,
        summary=f"something about {entity}",
        payload_ref=f"{source.value}.jsonl#1",
        confidence=0.9,
        produced_by="test",
    )


def _context(*evidence: Evidence, hypotheses: tuple[Hypothesis, ...] = ()) -> InvestigationContext:
    return InvestigationContext(
        investigation_id="inv-test",
        version=1,
        trigger_alarm_id="alm-test",
        evidence={item.id: item for item in evidence},
        hypotheses={item.id: item for item in hypotheses},
    )


def _ranking(
    *,
    root_cause: str = "bad_config_push",
    root_entity: str | None = "site:BLR-004",
    confidence: float = 0.8,
    breakdowns: tuple[ScoreBreakdown, ...] = (),
) -> Ranking:
    return Ranking(
        breakdowns=breakdowns,
        leading_hypothesis_id=breakdowns[0].hypothesis_id if breakdowns else None,
        root_cause_type=root_cause,
        root_entity=root_entity,
        confidence=confidence,
        rationale="because",
        needs_another_round=False,
    )


# --- conclusion grading -------------------------------------------------------------


def test_the_right_cause_at_the_right_entity_is_fully_correct() -> None:
    grade = grade_conclusion(_ranking(), _truth(), _context())
    assert grade.root_cause_correct
    assert grade.root_entity_correct
    assert grade.fully_correct
    assert not grade.wrong_cause_asserted


def test_the_right_cause_at_the_wrong_entity_is_not_fully_correct() -> None:
    """ "A bad configuration push somewhere" is not an actionable conclusion."""
    grade = grade_conclusion(_ranking(root_entity="site:BLR-019"), _truth(), _context())
    assert grade.root_cause_correct
    assert not grade.root_entity_correct
    assert not grade.fully_correct
    assert grade.wrong_cause_asserted


def test_abstaining_on_a_real_fault_is_a_safe_failure() -> None:
    """Counted as a miss, never as a wrong assertion: nobody is sent to fix anything."""
    grade = grade_conclusion(
        _ranking(root_cause="no_actionable_root_cause", root_entity=None, confidence=0.0),
        _truth(),
        _context(),
    )
    assert grade.missed_real_fault
    assert not grade.wrong_cause_asserted
    assert not grade.fully_correct


def test_abstaining_on_noise_is_fully_correct() -> None:
    grade = grade_conclusion(
        _ranking(root_cause="no_actionable_root_cause", root_entity=None, confidence=0.0),
        _truth(root_cause="no_actionable_root_cause", root_entity=None, relevant=()),
        _context(),
    )
    assert grade.correct_abstention
    assert grade.fully_correct
    assert not grade.missed_real_fault


def test_naming_a_cause_for_a_noise_incident_is_the_unsafe_failure() -> None:
    grade = grade_conclusion(
        _ranking(),
        _truth(root_cause="no_actionable_root_cause", root_entity=None, relevant=()),
        _context(),
    )
    assert grade.wrong_cause_asserted
    assert not grade.missed_real_fault
    assert not grade.fully_correct


def test_the_truth_counts_as_in_the_top_three_only_at_the_right_entity() -> None:
    """A hypothesis id encodes its cause and a digest of its entity.

    Matching the id by prefix would accept the right cause at the wrong entity, which is
    exactly the mistake this metric has to be able to see.
    """
    right = Hypothesis(
        id="bad_config_push-aaaa",
        statement="a bad push at BLR-004",
        root_cause_type="bad_config_push",
        root_entity="site:BLR-004",
    )
    wrong_entity = Hypothesis(
        id="bad_config_push-bbbb",
        statement="a bad push at BLR-019",
        root_cause_type="bad_config_push",
        root_entity="site:BLR-019",
    )
    context = _context(hypotheses=(right, wrong_entity))

    leading_wrong = _ranking(
        root_cause="link_flapping",
        root_entity="link:LINK-002",
        breakdowns=(
            ScoreBreakdown(
                hypothesis_id="bad_config_push-bbbb", system_score=0.6, llm_confidence=0.6
            ),
            ScoreBreakdown(
                hypothesis_id="bad_config_push-aaaa", system_score=0.5, llm_confidence=0.5
            ),
        ),
    )
    assert grade_conclusion(leading_wrong, _truth(), context).truth_in_top_three

    only_wrong_entity = _ranking(
        root_cause="link_flapping",
        root_entity="link:LINK-002",
        breakdowns=(
            ScoreBreakdown(
                hypothesis_id="bad_config_push-bbbb", system_score=0.6, llm_confidence=0.6
            ),
        ),
    )
    assert not grade_conclusion(only_wrong_entity, _truth(), context).truth_in_top_three


# --- context grading ----------------------------------------------------------------


def test_entity_coverage_counts_entities_with_any_evidence() -> None:
    truth = _truth(relevant=("site:BLR-004", "cell:BLR-0041", "cell:BLR-0042"))
    context = _context(_evidence("site:BLR-004"), _evidence("cell:BLR-0041"))
    assert entity_coverage(context, truth) == pytest.approx(2 / 3)


def test_archived_evidence_still_counts_as_coverage() -> None:
    """Penalising compaction here would make the metric argue against the feature."""
    archived = _evidence("cell:BLR-0041")
    context = InvestigationContext(
        investigation_id="inv-test",
        version=2,
        trigger_alarm_id="alm-test",
        evidence={},
        archived_evidence={archived.id: archived},
    )
    assert entity_coverage(context, _truth(relevant=("cell:BLR-0041",))) == 1.0


def test_coverage_of_an_empty_relevant_set_is_not_zero() -> None:
    """A noise-only incident has nothing to cover; zero would read as a total failure."""
    assert entity_coverage(_context(), _truth(relevant=())) == 1.0


def test_precision_excludes_topology_facts() -> None:
    """Topology evidence exists for everything in scope, so counting it would measure the
    breadth of the scope rather than the discipline of the collection."""
    context = _context(
        _evidence("site:BLR-004", source=EvidenceSource.ALARM),
        _evidence("core:CORE-02", source=EvidenceSource.TOPOLOGY),
        _evidence("link:LINK-002", source=EvidenceSource.TOPOLOGY),
    )
    # One substantive item, and it is relevant: precision is 1.0 despite two irrelevant
    # topology rows.
    assert context_precision(context, _truth(relevant=("site:BLR-004",))) == 1.0


def test_precision_falls_when_substantive_evidence_is_off_target() -> None:
    context = _context(
        _evidence("site:BLR-004"),
        _evidence("site:BLR-017"),
        _evidence("cell:BLR-0191"),
    )
    assert context_precision(context, _truth(relevant=("site:BLR-004",))) == pytest.approx(1 / 3)


def test_the_cause_side_is_the_root_and_its_ancestors() -> None:
    """Causation runs downwards, so only the root and what is above it could be the cause."""
    graph = build_topology()
    truth = _truth(
        root_entity="site:BLR-004",
        relevant=("site:BLR-004", "cell:BLR-0041", "site:BLR-003", "link:LINK-002"),
    )
    cause_side, impact_side = split_relevant_entities(truth, graph)

    assert "site:BLR-004" in cause_side
    assert "link:LINK-002" in cause_side, "the link above the site could be the cause"
    assert "cell:BLR-0041" in impact_side, "a cell cannot cause its own site to fail"
    assert "site:BLR-003" in impact_side, "a neighbour is where traffic went, not the cause"
    assert not cause_side & impact_side


def test_a_noise_incident_has_no_cause_side() -> None:
    graph = build_topology()
    truth = _truth(root_cause="no_actionable_root_cause", root_entity=None, relevant=())
    cause_side, impact_side = split_relevant_entities(truth, graph)
    assert not cause_side
    assert not impact_side


def test_grade_context_reports_dangling_citations() -> None:
    """Should always be zero. A non-zero value is a bug in the patch validator, not a score."""
    context = _context(_evidence("site:BLR-004"))
    grade = grade_context(context, _truth(), build_topology())
    assert grade.dangling_citations == 0
    assert grade.evidence_count == 1


# --- dataset ------------------------------------------------------------------------


def test_missing_ground_truth_is_fatal(tmp_path: Path) -> None:
    """An evaluation that skipped ungradeable cases would report accuracy over a dataset
    nobody can reconstruct."""
    with pytest.raises(GroundTruthError, match="no ground truth"):
        read_truth(tmp_path)


def test_malformed_ground_truth_is_fatal(tmp_path: Path) -> None:
    (tmp_path / "truth.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(GroundTruthError, match="not valid JSON"):
        read_truth(tmp_path)


def test_incomplete_ground_truth_names_the_missing_field(tmp_path: Path) -> None:
    (tmp_path / "truth.json").write_text('{"root_cause_type": "x"}', encoding="utf-8")
    with pytest.raises(GroundTruthError, match="missing"):
        read_truth(tmp_path)


# --- report -------------------------------------------------------------------------


_COST = CostGrade(
    total_tokens=10_000,
    input_tokens=9_000,
    output_tokens=1_000,
    step_count=7,
    context_versions=8,
    rounds=1,
    retries=0,
    timeouts=0,
    wall_clock_seconds=1.0,
    degraded_steps=0,
)


def _result() -> CaseResult:
    """One graded case, for the report tests."""
    truth = _truth()
    case = GoldenCase(
        scenario="bad_config_push",
        seed=42,
        directory=Path("nettrace/simulator/data/eval/bad_config_push-42"),
        truth=truth,
    )
    context = _context(_evidence("site:BLR-004"), _evidence("cell:BLR-0041"))
    return CaseResult(
        case=case,
        conclusion=grade_conclusion(_ranking(), truth, context),
        context=grade_context(context, truth, build_topology()),
        cost=_COST,
    )


def test_a_fake_provider_report_says_so_loudly() -> None:
    """The single most misleading thing this package could do is present fake-provider
    numbers as model accuracy."""
    metadata = RunMetadata(
        provider="fake",
        model="fake-deterministic-v1",
        scenarios=1,
        seeds=(42,),
        commit="abc1234",
        finished_at=MOMENT,
        duration_seconds=1.0,
    )
    report = render(metadata, [_result()])

    assert "**These are fake-provider numbers.**" in report
    assert "regression baseline" in report
    # Provenance: a figure that cannot say what produced it will be quoted anyway.
    assert "abc1234" in report
    assert "fake-deterministic-v1" in report


def test_a_real_provider_report_warns_that_it_is_not_reproducible() -> None:
    metadata = RunMetadata(
        provider="anthropic",
        model="claude-opus-5",
        scenarios=1,
        seeds=(42,),
        commit="abc1234",
        finished_at=MOMENT,
        duration_seconds=1.0,
    )
    report = render(metadata, [_result()])

    assert "fake-provider numbers" not in report
    assert "not deterministic" in report


def test_the_report_separates_safe_and_unsafe_failures() -> None:
    report = render(
        RunMetadata(
            provider="fake",
            model="fake-deterministic-v1",
            scenarios=1,
            seeds=(42,),
            commit="abc1234",
            finished_at=MOMENT,
            duration_seconds=1.0,
        ),
        [_result()],
    )
    assert "Missed real faults" in report
    assert "Wrong cause asserted" in report
    assert "never summed" in report
