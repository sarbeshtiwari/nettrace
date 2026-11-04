"""Patch application: merge rules, validation and concurrency semantics.

All pure - no database. The merge rules are the heart of the context fabric, and testing
them without infrastructure means they can be exercised exhaustively and by Hypothesis.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nettrace.context.patches import (
    ContextPatch,
    HypothesisRescore,
    PatchValidationError,
    QuestionAnswer,
    StaleContextPatchError,
    apply_patch,
)
from nettrace.context.schemas import EvidenceSource, InvestigationStatus
from tests.factories import (
    make_context,
    make_evidence,
    make_evidence_batch,
    make_hypothesis,
    make_patch,
    make_question,
)

# --- version discipline ----------------------------------------------------------


def test_applying_a_patch_advances_the_version_by_one() -> None:
    context = make_context()
    updated = apply_patch(context, make_patch(parent_version=0))
    assert updated.version == 1


def test_a_patch_built_against_an_older_version_is_rejected() -> None:
    """The central optimistic-concurrency rule.

    Two agents run in parallel, both read version 3, and the first one back advances the
    head to 4. The second must not be applied: it reasoned about a context that no longer
    exists, and silently applying it would let its conclusions rest on evidence it never
    saw.
    """
    context = make_context(version=4)
    with pytest.raises(StaleContextPatchError) as raised:
        apply_patch(context, make_patch(parent_version=3))

    assert raised.value.expected == 3
    assert raised.value.actual == 4
    assert "rebase and retry" in str(raised.value)


def test_a_patch_from_the_future_is_also_rejected() -> None:
    """A parent ahead of the head is as wrong as one behind it."""
    context = make_context(version=1)
    with pytest.raises(StaleContextPatchError):
        apply_patch(context, make_patch(parent_version=2))


def test_a_patch_for_another_investigation_is_rejected() -> None:
    context = make_context(investigation_id="inv-A")
    with pytest.raises(PatchValidationError, match="targets investigation"):
        apply_patch(context, make_patch(investigation_id="inv-B"))


def test_an_empty_patch_still_produces_a_version() -> None:
    """An agent that looked and found nothing must leave a trace.

    Otherwise "the log analyst ran and found nothing" is indistinguishable from "the log
    analyst never ran", and a reader of the history cannot tell which.
    """
    patch = make_patch()
    assert patch.is_empty()
    assert patch.summary() == "no changes"
    assert apply_patch(make_context(), patch).version == 1


# --- evidence merging ------------------------------------------------------------


def test_evidence_is_added_by_identifier() -> None:
    evidence = make_evidence()
    updated = apply_patch(make_context(), make_patch(add_evidence=(evidence,)))
    assert updated.evidence == {evidence.id: evidence}


def test_the_same_observation_normalized_twice_deduplicates() -> None:
    """Two agents reading the same alarm must produce one piece of evidence.

    Without this, every count that rests on evidence - supporting evidence, recall,
    precision - is inflated by however many agents happened to look at the same record.
    """
    first = make_evidence(key="alm-0001", produced_by="triage")
    second = make_evidence(key="alm-0001", produced_by="alarm_analyst")
    assert first.id == second.id

    context = apply_patch(make_context(), make_patch(add_evidence=(first,)))
    context = apply_patch(context, make_patch(parent_version=1, add_evidence=(second,)))

    assert len(context.evidence) == 1


def test_a_more_confident_reading_replaces_a_weaker_one() -> None:
    weak = make_evidence(key="alm-0001", confidence=0.5, produced_by="triage")
    strong = make_evidence(key="alm-0001", confidence=0.95, produced_by="alarm_analyst")

    context = apply_patch(make_context(), make_patch(add_evidence=(weak,)))
    context = apply_patch(context, make_patch(parent_version=1, add_evidence=(strong,)))

    assert context.evidence[strong.id].confidence == 0.95
    assert context.evidence[strong.id].produced_by == "alarm_analyst"


def test_a_weaker_reading_does_not_displace_a_stronger_one() -> None:
    strong = make_evidence(key="alm-0001", confidence=0.95, produced_by="alarm_analyst")
    weak = make_evidence(key="alm-0001", confidence=0.5, produced_by="triage")

    context = apply_patch(make_context(), make_patch(add_evidence=(strong,)))
    context = apply_patch(context, make_patch(parent_version=1, add_evidence=(weak,)))

    assert context.evidence[strong.id].confidence == 0.95
    assert context.evidence[strong.id].produced_by == "alarm_analyst"


def test_a_patch_adding_the_same_evidence_twice_is_rejected() -> None:
    """Within one patch this is a producer bug, not a merge to perform silently."""
    evidence = make_evidence()
    with pytest.raises(PatchValidationError, match="twice"):
        apply_patch(make_context(), make_patch(add_evidence=(evidence, evidence)))


def test_evidence_merging_converges_regardless_of_arrival_order() -> None:
    """Two agents submitting the same observation converge on the same head.

    Duplicates arrive as separate patches, never within one: an agent emitting the same
    observation twice in a single patch is a producer bug, which the validator rejects
    rather than quietly merging.
    """
    weak = make_evidence(key="alm-X", confidence=0.4, produced_by="triage")
    strong = make_evidence(key="alm-X", confidence=0.8, produced_by="alarm_analyst")

    forwards = apply_patch(make_context(), make_patch(add_evidence=(weak,)))
    forwards = apply_patch(forwards, make_patch(parent_version=1, add_evidence=(strong,)))

    backwards = apply_patch(make_context(), make_patch(add_evidence=(strong,)))
    backwards = apply_patch(backwards, make_patch(parent_version=1, add_evidence=(weak,)))

    assert forwards.evidence == backwards.evidence
    assert forwards.evidence[strong.id].confidence == 0.8


# --- hypotheses ------------------------------------------------------------------


def test_a_hypothesis_may_cite_evidence_added_by_the_same_patch() -> None:
    """The normal case for an analyst: find the evidence, state the conclusion, in one go."""
    evidence = make_evidence()
    hypothesis = make_hypothesis(supporting=(evidence.id,))

    updated = apply_patch(
        make_context(),
        make_patch(add_evidence=(evidence,), add_hypotheses=(hypothesis,)),
    )
    assert updated.hypotheses[hypothesis.id].supporting_evidence == (evidence.id,)
    assert not updated.dangling_evidence_references()


def test_a_hypothesis_citing_unknown_evidence_is_rejected() -> None:
    """A conclusion resting on evidence that does not exist is unauditable."""
    with pytest.raises(PatchValidationError, match="cites unknown evidence"):
        apply_patch(
            make_context(),
            make_patch(add_hypotheses=(make_hypothesis(supporting=("ev-nonexistent",)),)),
        )


def test_adding_an_existing_hypothesis_is_rejected() -> None:
    hypothesis = make_hypothesis()
    context = make_context(hypotheses=[hypothesis])
    with pytest.raises(PatchValidationError, match="already exists; rescore it instead"):
        apply_patch(context, make_patch(add_hypotheses=(hypothesis,)))


def test_rescoring_updates_the_score_and_appends_evidence_links() -> None:
    evidence = make_evidence(key="alm-1")
    extra = make_evidence(key="alm-2", minutes=5)
    hypothesis = make_hypothesis(supporting=(evidence.id,), score=0.3)
    context = make_context(evidence=[evidence, extra], hypotheses=[hypothesis])

    updated = apply_patch(
        context,
        make_patch(
            author="hypothesis_ranker",
            rescore_hypotheses=(
                HypothesisRescore(
                    hypothesis_id=hypothesis.id,
                    score=0.82,
                    add_supporting=(extra.id,),
                    score_factors={"temporal_correlation": 0.9},
                ),
            ),
        ),
    )

    revised = updated.hypotheses[hypothesis.id]
    assert revised.score == 0.82
    assert revised.supporting_evidence == (evidence.id, extra.id)
    assert revised.score_factors == {"temporal_correlation": 0.9}
    # The statement and author are untouched: rescoring is not re-authoring.
    assert revised.statement == hypothesis.statement
    assert revised.proposed_by == hypothesis.proposed_by


def test_rescoring_an_unknown_hypothesis_is_rejected() -> None:
    with pytest.raises(PatchValidationError, match="cannot rescore unknown hypothesis"):
        apply_patch(
            make_context(),
            make_patch(rescore_hypotheses=(HypothesisRescore(hypothesis_id="hyp-x", score=0.5),)),
        )


def test_rescoring_cannot_make_evidence_both_support_and_contradict() -> None:
    """A contradiction in the model would make any score meaningless."""
    evidence = make_evidence()
    hypothesis = make_hypothesis(supporting=(evidence.id,))
    context = make_context(evidence=[evidence], hypotheses=[hypothesis])

    with pytest.raises(PatchValidationError, match="both support and contradict"):
        apply_patch(
            context,
            make_patch(
                rescore_hypotheses=(
                    HypothesisRescore(
                        hypothesis_id=hypothesis.id,
                        score=0.4,
                        add_contradicting=(evidence.id,),
                    ),
                )
            ),
        )


def test_repeated_evidence_links_are_not_duplicated_by_rescoring() -> None:
    evidence = make_evidence()
    hypothesis = make_hypothesis(supporting=(evidence.id,))
    context = make_context(evidence=[evidence], hypotheses=[hypothesis])

    updated = apply_patch(
        context,
        make_patch(
            rescore_hypotheses=(
                HypothesisRescore(
                    hypothesis_id=hypothesis.id, score=0.6, add_supporting=(evidence.id,)
                ),
            )
        ),
    )
    assert updated.hypotheses[hypothesis.id].supporting_evidence == (evidence.id,)


def test_ranked_hypotheses_order_is_stable_under_ties() -> None:
    """Top-1 accuracy must not depend on dictionary iteration order."""
    context = make_context(
        hypotheses=[
            make_hypothesis(hypothesis_id="hyp-b", score=0.5),
            make_hypothesis(hypothesis_id="hyp-a", score=0.5),
            make_hypothesis(hypothesis_id="hyp-c", score=0.9),
        ]
    )
    assert [h.id for h in context.ranked_hypotheses()] == ["hyp-c", "hyp-a", "hyp-b"]


# --- questions ---------------------------------------------------------------------


def test_opening_and_closing_a_question_moves_it_with_its_answer() -> None:
    question = make_question()
    context = apply_patch(make_context(), make_patch(open_questions=(question,)))
    assert question.id in context.open_questions

    closed = apply_patch(
        context,
        make_patch(
            parent_version=1,
            close_questions=(
                QuestionAnswer(
                    question_id=question.id,
                    answer="yes, change ticket CHG-46048",
                    answered_by="config_analyst",
                ),
            ),
        ),
    )
    assert question.id not in closed.open_questions
    answered = closed.closed_questions[question.id]
    assert answered.is_answered
    assert answered.answered_by == "config_analyst"
    # The original text survives; closing records an answer, it does not rewrite the ask.
    assert answered.text == question.text


def test_closing_an_unknown_question_is_rejected() -> None:
    with pytest.raises(PatchValidationError, match="cannot close unknown"):
        apply_patch(
            make_context(),
            make_patch(
                close_questions=(
                    QuestionAnswer(question_id="q-missing", answer="x", answered_by="a"),
                )
            ),
        )


def test_reopening_an_already_open_question_is_rejected() -> None:
    question = make_question()
    context = make_context(open_questions=[question])
    with pytest.raises(PatchValidationError, match="already open"):
        apply_patch(context, make_patch(open_questions=(question,)))


# --- scope, budget, status, rounds ----------------------------------------------------


def test_scope_entities_accumulate_without_duplicates() -> None:
    context = make_context(scope_entities=("site:BLR-014",))
    updated = apply_patch(
        context,
        make_patch(add_scope_entities=("cell:BLR-0142", "site:BLR-014", "cell:BLR-0141")),
    )
    assert updated.scope_entities == ("site:BLR-014", "cell:BLR-0142", "cell:BLR-0141")


def test_token_spend_reduces_the_budget() -> None:
    context = make_context(token_budget=1000)
    updated = apply_patch(context, make_patch(tokens_spent=300))
    assert updated.remaining_token_budget == 700


def test_overspending_clamps_the_budget_at_zero() -> None:
    """A negative budget is not a meaningful number to carry forward."""
    context = make_context(token_budget=100)
    updated = apply_patch(context, make_patch(tokens_spent=500))
    assert updated.remaining_token_budget == 0


def test_status_and_round_transitions_are_recorded() -> None:
    context = make_context(status=InvestigationStatus.TRIAGING)
    updated = apply_patch(
        context,
        make_patch(set_status=InvestigationStatus.INVESTIGATING, advance_round=True),
    )
    assert updated.status is InvestigationStatus.INVESTIGATING
    assert updated.round_number == 1

    unchanged = apply_patch(updated, make_patch(parent_version=1))
    assert unchanged.status is InvestigationStatus.INVESTIGATING
    assert unchanged.round_number == 1


# --- immutability ---------------------------------------------------------------------


def test_applying_a_patch_does_not_mutate_the_input_context() -> None:
    """Replay correctness depends on this.

    If applying a patch mutated its input, folding a history would not be reproducible and
    two replays of the same patches could disagree.
    """
    context = make_context(evidence=[make_evidence(key="alm-original")])
    before = context.model_dump(mode="json")

    apply_patch(context, make_patch(add_evidence=(make_evidence(key="alm-new", minutes=9),)))

    assert context.model_dump(mode="json") == before
    assert len(context.evidence) == 1


def test_patch_summary_describes_its_contents() -> None:
    patch = make_patch(
        add_evidence=tuple(make_evidence_batch(2)),
        add_hypotheses=(make_hypothesis(),),
        set_status=InvestigationStatus.RANKING,
    )
    text = patch.summary()
    assert "+2 evidence" in text
    assert "+1 hypotheses" in text
    assert "status=ranking" in text


# --- properties -------------------------------------------------------------------------


@settings(max_examples=50, deadline=None)
@given(
    counts=st.lists(st.integers(min_value=0, max_value=4), min_size=1, max_size=8),
)
def test_version_always_equals_the_number_of_patches_applied(counts: list[int]) -> None:
    """Property: the version is exactly the count of applied patches.

    This is what makes a version number meaningful as a concurrency token. If a patch could
    advance the version by anything other than one, a parent-version check would not
    identify a unique predecessor state.
    """
    context = make_context()
    for index, count in enumerate(counts):
        batch = make_evidence_batch(
            count, entity=f"cell:BLR-01{index % 9 + 1}1", start_minutes=index * 100
        )
        context = apply_patch(
            context,
            ContextPatch(
                investigation_id=context.investigation_id,
                parent_version=context.version,
                author=f"agent-{index}",
                add_evidence=tuple(batch),
            ),
        )
    assert context.version == len(counts)


@settings(max_examples=50, deadline=None)
@given(confidences=st.lists(st.floats(min_value=0.0, max_value=1.0), min_size=2, max_size=6))
def test_merging_one_observation_repeatedly_keeps_the_highest_confidence(
    confidences: list[float],
) -> None:
    """Property: deduplication converges on the most confident reading, in any order."""
    context = make_context()
    for confidence in confidences:
        context = apply_patch(
            context,
            ContextPatch(
                investigation_id=context.investigation_id,
                parent_version=context.version,
                author="analyst",
                add_evidence=(make_evidence(key="alm-same", confidence=confidence),),
            ),
        )

    assert len(context.evidence) == 1
    kept = next(iter(context.evidence.values()))
    assert kept.confidence == pytest.approx(max(confidences))


@settings(max_examples=50, deadline=None)
@given(
    sources=st.lists(
        st.sampled_from(list(EvidenceSource)),
        min_size=1,
        max_size=10,
    )
)
def test_no_hypothesis_ever_references_missing_evidence(sources: list[EvidenceSource]) -> None:
    """Property: the context never contains a dangling evidence citation.

    The patch validator is the only thing standing between an agent and an unauditable
    conclusion, so the invariant is asserted across arbitrary source mixes.
    """
    evidence = [
        make_evidence(key=f"rec-{index}", source=source, minutes=index)
        for index, source in enumerate(sources)
    ]
    context = apply_patch(make_context(), make_patch(add_evidence=tuple(evidence)))
    context = apply_patch(
        context,
        make_patch(
            parent_version=1,
            add_hypotheses=(make_hypothesis(supporting=tuple(item.id for item in evidence)),),
        ),
    )
    assert not context.dangling_evidence_references()
