"""Compaction integrity: shrink the active set, lose nothing.

The acceptance constraint is that compaction must not silently remove important evidence.
Because compaction archives rather than deletes, that holds by construction - and these
tests assert the construction actually behaves that way, including for the three protected
categories that must never be summarised at all.
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from nettrace.context.compaction import (
    COMPACTION_AUTHOR,
    CompactionPolicy,
    compact_context,
)
from nettrace.context.handoff import HandoffRequest, build_handoff
from nettrace.context.schemas import Evidence, EvidenceSource, InvestigationContext
from tests.factories import make_context, make_evidence, make_evidence_batch, make_hypothesis


def _large_context(per_entity: int = 25, entities: int = 4) -> InvestigationContext:
    """A context well past the compaction threshold, spread across entities."""
    evidence: list[Evidence] = []
    for index in range(entities):
        evidence.extend(
            make_evidence_batch(
                per_entity,
                entity=f"cell:BLR-0{index + 1}11",
                source=EvidenceSource.LOG,
                start_minutes=index * 1000,
            )
        )
    return make_context(evidence=evidence)


# --- triggering ---------------------------------------------------------------------


def test_a_small_context_is_left_alone() -> None:
    """Compacting a small context costs fidelity and saves nothing worth having."""
    context = make_context(evidence=make_evidence_batch(10))
    compacted, report = compact_context(context)

    assert compacted is context
    assert not report.did_compact
    assert "no compaction" in report.summary()


def test_a_large_context_is_compacted() -> None:
    context = _large_context()
    compacted, report = compact_context(context)

    assert report.did_compact
    assert report.active_after < report.active_before
    assert len(compacted.evidence) == report.active_after
    assert "compacted" in report.summary()


def test_groups_below_the_minimum_size_are_not_summarised() -> None:
    """Replacing two items with one summary plus two archived records is not a saving."""
    singles = [
        make_evidence(
            key=f"alm-{index}",
            entity=f"cell:BLR-0{index + 1}11",
            source=EvidenceSource.LOG,
            minutes=index,
        )
        for index in range(70)
    ]
    context = make_context(evidence=singles)
    compacted, report = compact_context(context, CompactionPolicy(trigger_at=10, keep_newest=0))

    assert not report.did_compact
    assert len(compacted.evidence) == 70


# --- nothing is lost -------------------------------------------------------------------


def test_compacted_evidence_moves_to_the_archive_rather_than_disappearing() -> None:
    """The central integrity property."""
    context = _large_context()
    compacted, report = compact_context(context)

    assert report.archived > 0
    assert set(report.archived_ids) <= set(compacted.archived_evidence)
    for archived_id in report.archived_ids:
        assert archived_id not in compacted.evidence
        assert compacted.find_evidence(archived_id) is not None
        # The archived record is byte-for-byte what was there before.
        assert compacted.archived_evidence[archived_id] == context.evidence[archived_id]


def test_every_original_record_is_still_reachable_after_compaction() -> None:
    context = _large_context()
    compacted, _ = compact_context(context)

    for original_id in context.evidence:
        assert compacted.find_evidence(original_id) is not None

    # all_evidence() is the original set plus the new summaries.
    assert set(context.evidence) <= set(compacted.all_evidence())


def test_a_summary_names_every_record_it_replaced() -> None:
    """Traceability from a conclusion back to raw records has to survive compaction."""
    context = _large_context()
    compacted, report = compact_context(context)

    summaries = [item for item in compacted.evidence.values() if item.is_summary]
    assert len(summaries) == report.summaries_created

    named: set[str] = set()
    for summary in summaries:
        assert summary.produced_by == COMPACTION_AUTHOR
        assert summary.source is EvidenceSource.DERIVED
        assert summary.compacted_from
        named.update(summary.compacted_from)
        for member_id in summary.compacted_from:
            assert compacted.find_evidence(member_id) is not None

    assert named == set(report.archived_ids)


def test_a_summary_is_no_more_confident_than_its_weakest_member() -> None:
    """A summary has lost the detail that made its strongest member convincing."""
    items = make_evidence_batch(40, entity="cell:BLR-0142", source=EvidenceSource.LOG)
    varied = [
        item.model_copy(update={"confidence": 0.3 if index == 0 else 0.9})
        for index, item in enumerate(items)
    ]
    context = make_context(evidence=varied)
    compacted, report = compact_context(context, CompactionPolicy(trigger_at=10, keep_newest=5))

    assert report.did_compact
    summaries = [item for item in compacted.evidence.values() if item.is_summary]
    assert all(summary.confidence <= 0.3 for summary in summaries)


# --- protected categories -------------------------------------------------------------


def test_evidence_cited_by_a_hypothesis_is_never_compacted() -> None:
    """Evidence carrying a conclusion must stay intact and individually visible."""
    items = make_evidence_batch(40, entity="cell:BLR-0142", source=EvidenceSource.LOG)
    cited = items[0]
    context = make_context(
        evidence=items,
        hypotheses=[make_hypothesis(supporting=(cited.id,))],
    )
    compacted, report = compact_context(context, CompactionPolicy(trigger_at=10, keep_newest=5))

    assert report.did_compact
    assert cited.id in compacted.evidence
    assert cited.id not in report.archived_ids
    assert not compacted.dangling_evidence_references()


def test_configuration_changes_and_topology_facts_are_never_compacted() -> None:
    """One configuration row can explain an entire incident.

    Summarising it as "3 config changes occurred" destroys the finding, so these sources
    are protected regardless of age.
    """
    protected = [
        make_evidence(
            key=f"cfg-{index}",
            source=EvidenceSource.CONFIG_CHANGE,
            entity="site:BLR-014",
            minutes=index,
        )
        for index in range(5)
    ] + [
        make_evidence(
            key=f"topo-{index}",
            source=EvidenceSource.TOPOLOGY,
            entity="site:BLR-014",
            minutes=index,
        )
        for index in range(5)
    ]
    filler = make_evidence_batch(
        40, entity="cell:BLR-0142", source=EvidenceSource.LOG, start_minutes=500
    )
    context = make_context(evidence=[*protected, *filler])

    compacted, report = compact_context(context, CompactionPolicy(trigger_at=10, keep_newest=5))

    assert report.did_compact
    for item in protected:
        assert item.id in compacted.evidence
        assert item.id not in report.archived_ids


def test_the_newest_evidence_is_kept_intact() -> None:
    """The current round is reasoning about recent evidence."""
    items = make_evidence_batch(60, entity="cell:BLR-0142", source=EvidenceSource.LOG)
    context = make_context(evidence=items)
    newest_ids = {item.id for item in sorted(items, key=lambda e: e.observed_at)[-10:]}

    compacted, report = compact_context(context, CompactionPolicy(trigger_at=10, keep_newest=10))

    assert report.did_compact
    for item_id in newest_ids:
        assert item_id in compacted.evidence


def test_a_summary_is_never_compacted_again() -> None:
    """A summary of a summary would bury the chain back to the raw records."""
    context = _large_context()
    once, first_report = compact_context(context)
    assert first_report.did_compact

    twice, second_report = compact_context(once)

    summaries_after_first = {item.id for item in once.evidence.values() if item.is_summary}
    assert summaries_after_first
    for summary_id in summaries_after_first:
        assert summary_id in twice.evidence
    assert not (summaries_after_first & set(second_report.archived_ids))


def test_compaction_is_idempotent_once_nothing_qualifies() -> None:
    context = _large_context()
    once, _ = compact_context(context)
    twice, report = compact_context(once)
    thrice, _ = compact_context(twice)

    assert twice.evidence.keys() == thrice.evidence.keys()


# --- purity and interaction with handoffs ---------------------------------------------


def test_compaction_does_not_mutate_the_input_context() -> None:
    context = _large_context()
    before = context.model_dump(mode="json")

    compact_context(context)

    assert context.model_dump(mode="json") == before


def test_compaction_leaves_the_version_untouched() -> None:
    """Compaction is applied when building a patch, not by rewriting history."""
    context = _large_context()
    compacted, _ = compact_context(context)
    assert compacted.version == context.version


def test_compaction_actually_reduces_what_a_handoff_carries() -> None:
    """The point of compaction is prompt space, so the saving has to be real."""
    context = _large_context()
    request = HandoffRequest(
        agent="kpi_analyst",
        task="review",
        focus_entities=frozenset({"cell:BLR-0111"}),
        token_budget=100_000,
        max_evidence=500,
    )

    before = build_handoff(context, request)
    compacted, report = compact_context(context)
    after = build_handoff(compacted, request)

    assert report.did_compact
    assert after.estimated_tokens < before.estimated_tokens
    assert len(after.evidence) < len(before.evidence)


# --- properties -------------------------------------------------------------------------


@settings(max_examples=25, deadline=None)
@given(
    per_entity=st.integers(min_value=1, max_value=30),
    entities=st.integers(min_value=1, max_value=5),
    keep_newest=st.integers(min_value=0, max_value=20),
)
def test_no_evidence_is_ever_lost(per_entity: int, entities: int, keep_newest: int) -> None:
    """Property: every identifier present before compaction is resolvable after it.

    Asserted across context shapes and policies, because "nothing is lost" is the one
    guarantee a reader of a final report depends on.
    """
    evidence: list[Evidence] = []
    for index in range(entities):
        evidence.extend(
            make_evidence_batch(
                per_entity,
                entity=f"cell:BLR-0{index + 1}11",
                source=EvidenceSource.LOG,
                start_minutes=index * 1000,
            )
        )
    context = make_context(evidence=evidence)

    compacted, _ = compact_context(
        context, CompactionPolicy(trigger_at=1, keep_newest=keep_newest, min_group_size=3)
    )

    for original_id in context.evidence:
        assert compacted.find_evidence(original_id) is not None


@settings(max_examples=25, deadline=None)
@given(count=st.integers(min_value=1, max_value=40))
def test_cited_evidence_always_survives_in_the_active_set(count: int) -> None:
    """Property: a hypothesis can never be left citing archived-away evidence."""
    items = make_evidence_batch(count, entity="cell:BLR-0142", source=EvidenceSource.LOG)
    cited_ids = tuple(item.id for item in items[: max(1, count // 3)])
    context = make_context(
        evidence=items,
        hypotheses=[make_hypothesis(supporting=cited_ids)],
    )

    compacted, _ = compact_context(
        context, CompactionPolicy(trigger_at=1, keep_newest=0, min_group_size=3)
    )

    for cited_id in cited_ids:
        assert cited_id in compacted.evidence
    assert not compacted.dangling_evidence_references()
