"""Handoff views: ranking, token budgets and honest reporting of what was omitted."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nettrace.context.handoff import (
    BUDGET_SAFETY_MARGIN,
    HandoffBudgetError,
    HandoffRequest,
    build_handoff,
    rank_evidence,
)
from nettrace.context.schemas import EvidenceSource
from tests.factories import (
    make_context,
    make_evidence,
    make_evidence_batch,
    make_hypothesis,
    make_question,
)


def _request(**overrides: object) -> HandoffRequest:
    defaults: dict[str, object] = {
        "agent": "kpi_analyst",
        "task": "assess KPI deviation on the affected cell",
        "focus_entities": frozenset({"cell:BLR-0142"}),
        "token_budget": 4000,
    }
    return HandoffRequest(**{**defaults, **overrides})  # type: ignore[arg-type]


# --- ranking ------------------------------------------------------------------------


def test_evidence_about_the_focus_entity_outranks_everything_else() -> None:
    """The commonest handoff failure is handing an analyst the wrong entities' evidence."""
    focus = make_evidence(key="alm-focus", entity="cell:BLR-0142", confidence=0.6)
    unrelated = make_evidence(key="alm-other", entity="cell:BLR-0201", confidence=0.95)
    context = make_context(evidence=[focus, unrelated], scope_entities=("cell:BLR-0142",))

    ranked = rank_evidence(context, _request())

    assert ranked[0].evidence.id == focus.id
    assert ranked[0].factors["entity_relevance"] == 1.0
    assert ranked[1].factors["entity_relevance"] < 1.0


def test_related_entities_rank_above_unrelated_ones() -> None:
    """Topology neighbours matter: a site outage explains its cells' symptoms."""
    related = make_evidence(key="alm-site", entity="site:BLR-014", confidence=0.5)
    unrelated = make_evidence(key="alm-far", entity="cell:BLR-0201", confidence=0.5)
    context = make_context(evidence=[related, unrelated], scope_entities=())

    ranked = rank_evidence(
        context, _request(related_entities=frozenset({"site:BLR-014"}), focus_entities=frozenset())
    )
    assert ranked[0].evidence.id == related.id


def test_confidence_breaks_ties_between_equally_relevant_evidence() -> None:
    weak = make_evidence(key="alm-weak", entity="cell:BLR-0142", confidence=0.4)
    strong = make_evidence(key="alm-strong", entity="cell:BLR-0142", confidence=0.95)
    context = make_context(evidence=[weak, strong])

    ranked = rank_evidence(context, _request())
    assert ranked[0].evidence.id == strong.id


def test_preferred_sources_are_favoured() -> None:
    kpi = make_evidence(
        key="kpi-1", source=EvidenceSource.KPI, entity="cell:BLR-0142", confidence=0.8
    )
    log = make_evidence(
        key="log-1", source=EvidenceSource.LOG, entity="cell:BLR-0142", confidence=0.8
    )
    context = make_context(evidence=[kpi, log])

    ranked = rank_evidence(context, _request(preferred_sources=frozenset({EvidenceSource.KPI})))
    assert ranked[0].evidence.source is EvidenceSource.KPI
    assert ranked[0].factors["source_relevance"] == 1.0
    assert ranked[1].factors["source_relevance"] == 0.5


def test_recency_is_normalized_across_the_contexts_own_span() -> None:
    oldest = make_evidence(key="a", entity="cell:BLR-0142", minutes=0)
    newest = make_evidence(key="b", entity="cell:BLR-0142", minutes=120)
    context = make_context(evidence=[oldest, newest])

    scores = {
        item.evidence.id: item.factors["recency"] for item in rank_evidence(context, _request())
    }
    assert scores[oldest.id] == 0.0
    assert scores[newest.id] == 1.0


def test_identical_timestamps_do_not_break_recency_scoring() -> None:
    """A context whose evidence shares one timestamp has a zero span; division must not blow up."""
    items = [make_evidence(key=f"alm-{index}", minutes=0) for index in range(3)]
    context = make_context(evidence=items)

    ranked = rank_evidence(context, _request())
    assert all(item.factors["recency"] == 1.0 for item in ranked)


def test_ranking_is_stable_under_identical_scores() -> None:
    """Handoff-loss measurements in milestone 5 need a reproducible ordering."""
    items = make_evidence_batch(5, entity="cell:BLR-0142")
    context = make_context(evidence=items)

    first = [item.evidence.id for item in rank_evidence(context, _request())]
    second = [item.evidence.id for item in rank_evidence(context, _request())]
    assert first == second


def test_every_ranked_item_exposes_its_factors() -> None:
    """A surprising ranking has to be explainable from recorded factors, not re-derived."""
    context = make_context(evidence=make_evidence_batch(3, entity="cell:BLR-0142"))
    for item in rank_evidence(context, _request()):
        assert set(item.factors) == {
            "entity_relevance",
            "confidence",
            "recency",
            "source_relevance",
        }
        assert 0.0 <= item.score <= 1.0


# --- budget enforcement ----------------------------------------------------------------


def test_a_view_never_exceeds_its_token_budget() -> None:
    """The acceptance criterion: handoff views respect token budgets."""
    context = make_context(evidence=make_evidence_batch(200, entity="cell:BLR-0142"))
    view = build_handoff(context, _request(token_budget=1500, max_evidence=500))

    assert view.estimated_tokens <= 1500
    assert view.excluded


def test_the_safety_margin_is_actually_held_back() -> None:
    """Token estimation is approximate, so the budget is not spent to the last token."""
    context = make_context(evidence=make_evidence_batch(300, entity="cell:BLR-0142"))
    view = build_handoff(context, _request(token_budget=2000, max_evidence=500))

    assert view.estimated_tokens <= int(2000 * (1 - BUDGET_SAFETY_MARGIN))


def test_a_small_context_fits_entirely_and_says_so() -> None:
    context = make_context(evidence=make_evidence_batch(3, entity="cell:BLR-0142"))
    view = build_handoff(context, _request(token_budget=4000))

    assert view.is_complete
    assert not view.excluded
    assert len(view.evidence) == 3
    assert "all evidence" in view.exclusion_note()


def test_the_evidence_count_limit_is_enforced_independently_of_tokens() -> None:
    """A view with a thousand one-line items is unusable even if it fits."""
    context = make_context(evidence=make_evidence_batch(60, entity="cell:BLR-0142"))
    view = build_handoff(context, _request(token_budget=100_000, max_evidence=10))

    assert len(view.evidence) == 10
    assert len(view.excluded) == 50
    assert all(item.reason == "over the evidence-count limit" for item in view.excluded)


def test_a_budget_too_small_for_the_frame_is_rejected() -> None:
    """Silently returning an empty view would fail far more confusingly downstream."""
    context = make_context(
        hypotheses=[make_hypothesis(hypothesis_id=f"hyp-{i}") for i in range(20)],
        open_questions=[make_question(question_id=f"q-{i}") for i in range(20)],
    )
    with pytest.raises(HandoffBudgetError, match="cannot fit the view frame"):
        build_handoff(context, _request(token_budget=50))


def test_filling_continues_past_an_item_that_does_not_fit() -> None:
    """A single large item must not block the smaller useful ones behind it.

    The consequence - a lower-scored item appearing while a higher-scored one is omitted -
    is intentional, and visible in the exclusion list rather than hidden.

    The budget is calibrated from the module's own estimates rather than hardcoded, so the
    test keeps testing the intended behaviour if the estimator changes.
    """
    huge = make_evidence(
        key="alm-huge",
        entity="cell:BLR-0142",
        summary="x" * 390,
        confidence=0.99,
        minutes=50,
    )
    small = [
        make_evidence(
            key=f"alm-small-{i}", entity="cell:BLR-0142", summary="short", confidence=0.95
        )
        for i in range(3)
    ]
    context = make_context(evidence=[huge, *small])

    # With a generous budget everything fits, which also tells us the frame's cost.
    generous = build_handoff(context, _request(token_budget=10_000))
    assert generous.is_complete
    costs = {item.evidence.id: item.tokens for item in generous.evidence}
    frame_tokens = generous.estimated_tokens - sum(costs.values())

    huge_cost = costs[huge.id]
    small_cost = sum(costs[item.id] for item in small)
    assert huge_cost > small_cost, "the large item must dominate for this test to mean anything"

    # Enough for the frame and every small item, but not for the large one.
    usable = frame_tokens + small_cost
    view = build_handoff(
        context,
        _request(token_budget=int(usable / (1 - BUDGET_SAFETY_MARGIN)) + 1),
    )

    assert huge.id in {item.evidence_id for item in view.excluded}
    assert {item.evidence.id for item in view.evidence} == {item.id for item in small}
    assert view.excluded[0].reason == "did not fit the token budget"


# --- honest reporting ----------------------------------------------------------------------


def test_an_incomplete_view_tells_the_agent_it_is_incomplete() -> None:
    """An agent that believes it has everything will over-claim.

    The note is written to go into the prompt verbatim, so it has to name the omission and
    say what to do about it.
    """
    context = make_context(
        evidence=[
            *make_evidence_batch(40, entity="cell:BLR-0142"),
            *make_evidence_batch(40, entity="cell:BLR-0201", start_minutes=200),
        ]
    )
    view = build_handoff(context, _request(token_budget=1200, max_evidence=500))

    note = view.exclusion_note()
    assert "partial" in note
    assert str(len(view.excluded)) in note
    assert "open a question" in note
    assert "cell:BLR-0201" in note or "cell:BLR-0142" in note


def test_the_view_carries_hypotheses_and_open_questions() -> None:
    context = make_context(
        evidence=make_evidence_batch(2, entity="cell:BLR-0142"),
        hypotheses=[make_hypothesis(score=0.7), make_hypothesis(hypothesis_id="hyp-2", score=0.9)],
        open_questions=[make_question()],
    )
    view = build_handoff(context, _request())

    assert [h.id for h in view.hypotheses] == ["hyp-2", "hyp-0001"]
    assert len(view.open_questions) == 1
    assert view.context_version == context.version
    assert view.trigger_alarm_id == context.trigger_alarm_id


def test_the_view_reports_which_evidence_it_carries() -> None:
    items = make_evidence_batch(5, entity="cell:BLR-0142")
    context = make_context(evidence=items)
    view = build_handoff(context, _request(max_evidence=3))

    assert len(view.evidence_ids) == 3
    assert view.evidence_ids <= {item.id for item in items}


def test_archived_evidence_is_not_offered_to_handoffs() -> None:
    """Compaction reclaims prompt space, which only works if views ignore the archive."""
    active = make_evidence(key="alm-active", entity="cell:BLR-0142")
    archived = make_evidence(key="alm-archived", entity="cell:BLR-0142", minutes=1)
    context = make_context(evidence=[active]).model_copy(
        update={"archived_evidence": {archived.id: archived}}
    )

    view = build_handoff(context, _request())
    assert view.evidence_ids == {active.id}
    # Still reachable for citation and for the final report.
    assert context.find_evidence(archived.id) is not None


def test_an_empty_context_produces_an_empty_but_valid_view() -> None:
    view = build_handoff(make_context(), _request())
    assert not view.evidence
    assert view.is_complete


# --- properties -------------------------------------------------------------------------------


@settings(max_examples=40, deadline=None)
@given(
    count=st.integers(min_value=0, max_value=120),
    budget=st.integers(min_value=600, max_value=8000),
)
def test_a_view_fits_its_budget_for_any_context_size(count: int, budget: int) -> None:
    """Property: the budget is never exceeded, whatever the context holds."""
    context = make_context(evidence=make_evidence_batch(count, entity="cell:BLR-0142"))
    view = build_handoff(context, _request(token_budget=budget, max_evidence=500))

    assert view.estimated_tokens <= budget
    assert len(view.evidence) + len(view.excluded) == count


@settings(max_examples=40, deadline=None)
@given(count=st.integers(min_value=1, max_value=60))
def test_included_and_excluded_evidence_partition_the_context(count: int) -> None:
    """Property: nothing is counted twice and nothing silently disappears."""
    items = make_evidence_batch(count, entity="cell:BLR-0142")
    context = make_context(evidence=items)
    view = build_handoff(context, _request(token_budget=1200, max_evidence=500))

    included = {item.evidence.id for item in view.evidence}
    excluded = {item.evidence_id for item in view.excluded}

    assert not included & excluded
    assert included | excluded == {item.id for item in items}
