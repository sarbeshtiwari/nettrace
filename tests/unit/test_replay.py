"""Replay consistency and diffing.

The acceptance criterion "replaying all patches reproduces the head" is the whole reason
the context is stored as a patch history rather than as a materialised document. These
tests assert it directly, in process and without a database, so a regression in the merge
rules fails here before it reaches the service layer.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nettrace.context.patches import (
    ContextPatch,
    HypothesisRescore,
    QuestionAnswer,
    apply_patch,
)
from nettrace.context.replay import diff_contexts, replay_patches
from nettrace.context.schemas import EvidenceSource, InvestigationContext, InvestigationStatus
from tests.factories import (
    make_context,
    make_evidence,
    make_evidence_batch,
    make_hypothesis,
    make_patch,
    make_question,
)


def _history() -> tuple[InvestigationContext, list[ContextPatch]]:
    """A representative investigation: triage, two analysts, a ranker.

    Returns the genesis context and the patches that follow it.
    """
    genesis = make_context(scope_entities=("site:BLR-014",), token_budget=20_000)

    alarm_evidence = make_evidence(key="alm-trigger", entity="cell:BLR-0142", minutes=3)
    config_evidence = make_evidence(
        key="cfg-lock",
        source=EvidenceSource.CONFIG_CHANGE,
        entity="site:BLR-014",
        minutes=0,
        confidence=0.95,
    )
    kpi_evidence = make_evidence(
        key="cell:BLR-0142:availability_pct",
        source=EvidenceSource.KPI,
        entity="cell:BLR-0142",
        minutes=5,
        span_minutes=60,
        confidence=0.85,
    )
    question = make_question(question_id="q-rollback")
    hypothesis = make_hypothesis(
        hypothesis_id="hyp-config",
        supporting=(config_evidence.id, alarm_evidence.id),
        score=0.4,
    )

    patches = [
        make_patch(
            parent_version=0,
            author="triage",
            add_evidence=(alarm_evidence,),
            add_scope_entities=("cell:BLR-0142",),
            open_questions=(question,),
            set_status=InvestigationStatus.INVESTIGATING,
            advance_round=True,
            tokens_spent=1200,
        ),
        make_patch(
            parent_version=1,
            author="config_analyst",
            add_evidence=(config_evidence,),
            add_hypotheses=(hypothesis,),
            tokens_spent=2400,
        ),
        make_patch(
            parent_version=2,
            author="kpi_analyst",
            add_evidence=(kpi_evidence,),
            tokens_spent=3100,
        ),
        make_patch(
            parent_version=3,
            author="hypothesis_ranker",
            rescore_hypotheses=(
                HypothesisRescore(
                    hypothesis_id="hyp-config",
                    score=0.88,
                    add_supporting=(kpi_evidence.id,),
                    score_factors={"temporal_correlation": 0.95, "topology_fit": 0.9},
                ),
            ),
            close_questions=(
                QuestionAnswer(
                    question_id="q-rollback",
                    answer="not yet rolled back",
                    answered_by="config_analyst",
                ),
            ),
            set_status=InvestigationStatus.RANKING,
            tokens_spent=1800,
        ),
    ]
    return genesis, patches


def test_replaying_every_patch_reproduces_the_head() -> None:
    """The acceptance criterion, asserted on a full investigation history."""
    genesis, patches = _history()

    stepwise = genesis
    for patch in patches:
        stepwise = apply_patch(stepwise, patch)

    replayed = replay_patches(genesis, list(patches))

    assert replayed == stepwise
    assert replayed.model_dump(mode="json") == stepwise.model_dump(mode="json")


def test_replay_reproduces_the_head_from_serialized_patches() -> None:
    """Patches survive the round trip through storage.

    The service stores patches as JSON, so a field that does not serialise faithfully would
    make the stored history replay to something different from what ran.
    """
    genesis, patches = _history()
    expected = replay_patches(genesis, list(patches))

    as_json = [patch.model_dump(mode="json") for patch in patches]
    rehydrated = replay_patches(genesis, as_json)

    assert rehydrated == expected


def test_partial_replay_reproduces_an_intermediate_version() -> None:
    """Replaying a prefix must give exactly the context that existed at that version."""
    genesis, patches = _history()

    expected = genesis
    for patch in patches[:2]:
        expected = apply_patch(expected, patch)

    assert replay_patches(genesis, list(patches[:2])) == expected


def test_the_head_carries_the_expected_investigation_state() -> None:
    """A readable assertion on what the worked example actually produces."""
    genesis, patches = _history()
    head = replay_patches(genesis, list(patches))

    assert head.version == 4
    assert len(head.evidence) == 3
    assert head.status is InvestigationStatus.RANKING
    assert head.round_number == 1
    assert head.remaining_token_budget == 20_000 - (1200 + 2400 + 3100 + 1800)
    assert head.ranked_hypotheses()[0].score == 0.88
    assert not head.open_questions
    assert head.closed_questions["q-rollback"].is_answered
    assert not head.dangling_evidence_references()


# --- diffing ----------------------------------------------------------------------


def test_diff_reports_what_changed_between_two_versions() -> None:
    genesis, patches = _history()
    before = apply_patch(genesis, patches[0])
    after = apply_patch(before, patches[1])

    diff = diff_contexts(before, after)

    assert diff.from_version == 1
    assert diff.to_version == 2
    assert len(diff.evidence_added) == 1
    assert len(diff.hypotheses_added) == 1
    assert diff.tokens_spent == 2400
    assert diff.status_change is None
    assert not diff.is_empty
    assert "+1 evidence" in diff.summary()


def test_diff_reports_rescoring_with_its_delta() -> None:
    genesis, patches = _history()
    before = genesis
    for patch in patches[:3]:
        before = apply_patch(before, patch)
    after = apply_patch(before, patches[3])

    diff = diff_contexts(before, after)

    assert len(diff.hypotheses_updated) == 1
    change = diff.hypotheses_updated[0]
    assert change.before.score == 0.4
    assert change.after.score == 0.88
    assert change.score_delta == pytest.approx(0.48)
    assert len(diff.questions_closed) == 1
    assert diff.status_change == (InvestigationStatus.INVESTIGATING, InvestigationStatus.RANKING)


def test_diff_across_the_whole_history_aggregates_every_change() -> None:
    """A diff is not limited to adjacent versions."""
    genesis, patches = _history()
    head = replay_patches(genesis, list(patches))

    diff = diff_contexts(genesis, head)

    assert diff.from_version == 0
    assert diff.to_version == 4
    assert len(diff.evidence_added) == 3
    assert len(diff.hypotheses_added) == 1
    # The hypothesis was added and then rescored within the range, so it reads as added
    # rather than updated - there is no "before" state at version 0 to compare against.
    assert not diff.hypotheses_updated
    assert diff.tokens_spent == 8500
    assert diff.rounds_advanced == 1
    assert diff.scope_added == ("cell:BLR-0142",)


def test_diff_of_a_context_with_itself_is_empty() -> None:
    genesis, _ = _history()
    diff = diff_contexts(genesis, genesis)
    assert diff.is_empty
    assert diff.summary() == "no changes"


def test_diff_detects_an_evidence_record_being_upgraded() -> None:
    """Deduplication onto a more confident reading shows as an update, not an addition."""
    weak = make_evidence(key="alm-same", confidence=0.4)
    strong = make_evidence(key="alm-same", confidence=0.9)

    before = apply_patch(make_context(), make_patch(add_evidence=(weak,)))
    after = apply_patch(before, make_patch(parent_version=1, add_evidence=(strong,)))

    diff = diff_contexts(before, after)
    assert not diff.evidence_added
    assert len(diff.evidence_updated) == 1
    assert diff.evidence_updated[0].before.confidence == 0.4
    assert diff.evidence_updated[0].after.confidence == 0.9
    assert "~1 evidence updated" in diff.summary()


def test_diffing_different_investigations_is_rejected() -> None:
    with pytest.raises(ValueError, match="different investigations"):
        diff_contexts(
            make_context(investigation_id="inv-A"), make_context(investigation_id="inv-B")
        )


# --- properties ---------------------------------------------------------------------


@settings(max_examples=40, deadline=None)
@given(sizes=st.lists(st.integers(min_value=0, max_value=3), min_size=1, max_size=10))
def test_replay_always_reproduces_stepwise_application(sizes: list[int]) -> None:
    """Property: folding a history equals applying it one patch at a time, for any history."""
    genesis = make_context()
    patches = []
    context = genesis
    for index, size in enumerate(sizes):
        patch = ContextPatch(
            investigation_id=genesis.investigation_id,
            parent_version=index,
            author=f"agent-{index}",
            add_evidence=tuple(
                make_evidence_batch(
                    size, entity=f"cell:BLR-0{index % 9 + 1}11", start_minutes=index * 50
                )
            ),
            tokens_spent=size * 10,
        )
        patches.append(patch)
        context = apply_patch(context, patch)

    assert replay_patches(genesis, patches) == context


@settings(max_examples=40, deadline=None)
@given(count=st.integers(min_value=1, max_value=12))
def test_evidence_added_by_a_diff_matches_what_the_patch_introduced(count: int) -> None:
    """Property: the diff accounts for every new piece of evidence, never more or fewer."""
    before = make_context()
    batch = make_evidence_batch(count, entity="cell:BLR-0142")
    after = apply_patch(before, make_patch(add_evidence=tuple(batch)))

    diff = diff_contexts(before, after)
    assert {item.id for item in diff.evidence_added} == {item.id for item in batch}
