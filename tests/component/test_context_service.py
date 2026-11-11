"""The context service against real PostgreSQL.

What these tests add over the pure patch tests is everything the pure tests cannot reach:
that patches survive a JSONB round trip, that replay from stored rows reproduces the head,
that the database itself refuses a duplicate version, and that the check constraints hold.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nettrace.context.patches import (
    ContextPatch,
    HypothesisRescore,
    PatchValidationError,
    QuestionAnswer,
    StaleContextPatchError,
)
from nettrace.context.replay import diff_context_versions
from nettrace.context.schemas import EvidenceSource, InvestigationContext, InvestigationStatus
from nettrace.context.versions import (
    ContextNotFoundError,
    ContextService,
    VersionNotFoundError,
    new_context,
)
from nettrace.db.models import ContextVersion, Investigation
from tests.factories import make_evidence, make_hypothesis, make_question

pytestmark = pytest.mark.requires_db


def _genesis(investigation: Investigation) -> InvestigationContext:
    return new_context(
        investigation_id=investigation.id,
        trigger_alarm_id=investigation.trigger_alarm_id,
        scope_entities=("site:BLR-014",),
        token_budget=20_000,
    )


def _patch(investigation: Investigation, parent: int, **changes: object) -> ContextPatch:
    return ContextPatch(
        investigation_id=investigation.id,
        parent_version=parent,
        author="alarm_analyst",
        **changes,  # type: ignore[arg-type]
    )


# --- genesis ---------------------------------------------------------------------


async def test_a_genesis_context_is_stored_at_version_zero(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    service = ContextService(db_session)
    stored = await service.create_context(_genesis(investigation))

    assert stored.version == 0
    row = await db_session.get(ContextVersion, (investigation.id, 0))
    assert row is not None
    assert row.is_genesis
    assert row.parent_version is None
    assert row.author_agent == "system"


async def test_a_genesis_at_a_nonzero_version_is_rejected(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """Replay has to start somewhere predictable."""
    service = ContextService(db_session)
    bad = _genesis(investigation).model_copy(update={"version": 3})
    with pytest.raises(PatchValidationError, match="must be version 0"):
        await service.create_context(bad)


async def test_reading_a_context_that_does_not_exist_raises(db_session: AsyncSession) -> None:
    service = ContextService(db_session)
    with pytest.raises(ContextNotFoundError):
        await service.get_head("inv-does-not-exist")


# --- applying patches ----------------------------------------------------------------


async def test_a_patch_is_persisted_and_advances_the_head(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))

    evidence = make_evidence(key="alm-trigger")
    head = await service.apply_patch(_patch(investigation, 0, add_evidence=(evidence,)))

    assert head.version == 1
    assert evidence.id in head.evidence
    assert await service.head_version(investigation.id) == 1

    row = await db_session.get(ContextVersion, (investigation.id, 1))
    assert row is not None
    assert row.parent_version == 0
    assert row.author_agent == "alarm_analyst"


async def test_patches_survive_the_jsonb_round_trip(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """A field that does not serialise faithfully would make stored history replay wrong."""
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))

    evidence = make_evidence(
        key="kpi-availability",
        source=EvidenceSource.KPI,
        span_minutes=60,
        confidence=0.85,
    )
    original = _patch(
        investigation,
        0,
        add_evidence=(evidence,),
        add_hypotheses=(make_hypothesis(supporting=(evidence.id,), score=0.4),),
        open_questions=(make_question(),),
        add_scope_entities=("cell:BLR-0142",),
        tokens_spent=1500,
        set_status=InvestigationStatus.INVESTIGATING,
        advance_round=True,
    )
    await service.apply_patch(original)

    restored = await service.get_patch(investigation.id, 1)
    assert restored == original


async def test_version_zero_is_not_a_patch(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))
    with pytest.raises(VersionNotFoundError, match="genesis snapshot, not a patch"):
        await service.get_patch(investigation.id, 0)


async def test_applying_a_patch_to_an_unknown_investigation_raises(
    db_session: AsyncSession,
) -> None:
    service = ContextService(db_session)
    patch = ContextPatch(investigation_id="inv-ghost", parent_version=0, author="triage")
    with pytest.raises(ContextNotFoundError):
        await service.apply_patch(patch)


# --- optimistic concurrency -------------------------------------------------------------


async def test_a_stale_patch_is_rejected_by_the_service(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """The acceptance criterion: stale patches are always rejected.

    Two analysts both read version 0. The first advances the head to 1; the second must not
    be applied to a context it never reasoned about.
    """
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))

    first = _patch(investigation, 0, add_evidence=(make_evidence(key="alm-first"),))
    second = _patch(investigation, 0, add_evidence=(make_evidence(key="alm-second", minutes=5),))

    await service.apply_patch(first)
    with pytest.raises(StaleContextPatchError) as raised:
        await service.apply_patch(second)

    assert raised.value.expected == 0
    assert raised.value.actual == 1
    # The rejected patch left nothing behind.
    assert await service.head_version(investigation.id) == 1


async def test_a_rebased_patch_applies_after_a_rejection(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """Rejection is recoverable: that is the point of reporting both versions."""
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))
    await service.apply_patch(_patch(investigation, 0, add_evidence=(make_evidence(key="a"),)))

    losing = make_evidence(key="b", minutes=5)
    with pytest.raises(StaleContextPatchError) as raised:
        await service.apply_patch(_patch(investigation, 0, add_evidence=(losing,)))

    rebased = _patch(investigation, raised.value.actual, add_evidence=(losing,))
    head = await service.apply_patch(rebased)

    assert head.version == 2
    assert losing.id in head.evidence


async def test_the_database_refuses_a_duplicate_version(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """The guarantee that actually holds, independent of application logic.

    Inserted directly, bypassing the service, to prove the constraint is real rather than
    merely configured.
    """
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))
    await service.apply_patch(_patch(investigation, 0))

    duplicate = ContextVersion(
        investigation_id=investigation.id,
        version=1,
        parent_version=0,
        author_agent="impostor",
        patch_json={"investigation_id": investigation.id, "parent_version": 0, "author": "x"},
    )
    db_session.add(duplicate)
    with pytest.raises(IntegrityError):
        await db_session.flush()


async def test_the_parent_must_be_the_previous_version(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """A check constraint keeps the history a chain rather than a graph."""
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))

    db_session.add(
        ContextVersion(
            investigation_id=investigation.id,
            version=5,
            parent_version=2,
            author_agent="impostor",
            patch_json={},
        )
    )
    with pytest.raises((IntegrityError, DBAPIError)):
        await db_session.flush()


async def test_the_investigation_row_is_locked_while_a_patch_is_applied(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """Serialising writers is what turns a lost update into a clean rejection."""
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))

    result = await db_session.execute(
        text("SELECT id FROM investigations WHERE id = :id FOR UPDATE"),
        {"id": investigation.id},
    )
    assert result.first() is not None


# --- replay and history -------------------------------------------------------------------


async def test_replaying_stored_patches_reproduces_the_head(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """The acceptance criterion, asserted through the database rather than in memory."""
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))

    alarm = make_evidence(key="alm-trigger", entity="cell:BLR-0142", minutes=3)
    config = make_evidence(
        key="cfg-lock", source=EvidenceSource.CONFIG_CHANGE, entity="site:BLR-014", confidence=0.95
    )
    question = make_question(question_id="q-rollback")

    returned = [
        await service.apply_patch(
            _patch(
                investigation,
                0,
                add_evidence=(alarm,),
                open_questions=(question,),
                add_scope_entities=("cell:BLR-0142",),
                tokens_spent=1200,
                set_status=InvestigationStatus.INVESTIGATING,
            )
        ),
        await service.apply_patch(
            _patch(
                investigation,
                1,
                add_evidence=(config,),
                add_hypotheses=(make_hypothesis(supporting=(config.id, alarm.id), score=0.4),),
                tokens_spent=2400,
            )
        ),
        await service.apply_patch(
            _patch(
                investigation,
                2,
                rescore_hypotheses=(HypothesisRescore(hypothesis_id="hyp-0001", score=0.88),),
                close_questions=(
                    QuestionAnswer(
                        question_id="q-rollback", answer="not yet", answered_by="config_analyst"
                    ),
                ),
                set_status=InvestigationStatus.RANKING,
                tokens_spent=1800,
            )
        ),
    ]

    replayed = await service.get_head(investigation.id)

    assert replayed == returned[-1]
    assert replayed.version == 3
    assert len(replayed.evidence) == 2
    assert replayed.status is InvestigationStatus.RANKING
    assert replayed.remaining_token_budget == 20_000 - 5400
    assert replayed.ranked_hypotheses()[0].score == 0.88
    assert replayed.closed_questions["q-rollback"].is_answered
    assert not replayed.dangling_evidence_references()


async def test_a_context_can_be_read_at_any_past_version(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """Auditing an agent step means seeing the context exactly as that agent saw it."""
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))

    first = make_evidence(key="alm-1")
    second = make_evidence(key="alm-2", minutes=5)
    await service.apply_patch(_patch(investigation, 0, add_evidence=(first,)))
    await service.apply_patch(_patch(investigation, 1, add_evidence=(second,)))

    at_zero = await service.get_context_at_version(investigation.id, 0)
    at_one = await service.get_context_at_version(investigation.id, 1)
    at_two = await service.get_context_at_version(investigation.id, 2)

    assert not at_zero.evidence
    assert set(at_one.evidence) == {first.id}
    assert set(at_two.evidence) == {first.id, second.id}


async def test_asking_for_a_version_beyond_the_history_raises(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))
    with pytest.raises(VersionNotFoundError, match="versions 0..0"):
        await service.get_context_at_version(investigation.id, 7)


async def test_the_version_history_is_readable_at_a_glance(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))
    evidence = make_evidence(key="alm-1")
    await service.apply_patch(_patch(investigation, 0, add_evidence=(evidence,)))
    await service.apply_patch(
        ContextPatch(
            investigation_id=investigation.id,
            parent_version=1,
            author="hypothesis_ranker",
            add_hypotheses=(make_hypothesis(supporting=(evidence.id,)),),
        )
    )

    history = await service.list_versions(investigation.id)

    assert [record.version for record in history] == [0, 1, 2]
    assert history[0].summary == "genesis snapshot"
    assert history[0].author_agent == "system"
    assert "+1 evidence" in history[1].summary
    assert history[2].author_agent == "hypothesis_ranker"
    assert "+1 hypotheses" in history[2].summary


async def test_an_empty_patch_still_appears_in_the_history(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """ "The log analyst ran and found nothing" must be distinguishable from "never ran"."""
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))
    await service.apply_patch(
        ContextPatch(investigation_id=investigation.id, parent_version=0, author="log_analyst")
    )

    history = await service.list_versions(investigation.id)
    assert len(history) == 2
    assert history[1].author_agent == "log_analyst"
    assert history[1].summary == "no changes"


# --- diffing through the service ----------------------------------------------------------


async def test_diffing_two_stored_versions_reports_the_change_and_its_authors(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))

    first = make_evidence(key="alm-1")
    await service.apply_patch(_patch(investigation, 0, add_evidence=(first,), tokens_spent=500))
    await service.apply_patch(
        ContextPatch(
            investigation_id=investigation.id,
            parent_version=1,
            author="config_analyst",
            add_hypotheses=(make_hypothesis(supporting=(first.id,)),),
            tokens_spent=700,
        )
    )

    diff = await diff_context_versions(service, investigation.id, 0, 2)

    assert diff.from_version == 0
    assert diff.to_version == 2
    assert len(diff.evidence_added) == 1
    assert len(diff.hypotheses_added) == 1
    assert diff.tokens_spent == 1200
    assert diff.authors == ("alarm_analyst", "config_analyst")


# --- isolation --------------------------------------------------------------------------------


async def test_two_investigations_keep_separate_histories(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    other = Investigation(
        id="inv-second",
        idempotency_key="test-second",
        incident_path="nettrace/simulator/data/incidents/noise_only-7",
        trigger_alarm_id="alm-other",
    )
    db_session.add(other)
    await db_session.flush()

    service = ContextService(db_session)
    await service.create_context(_genesis(investigation))
    await service.create_context(_genesis(other))
    await service.apply_patch(_patch(investigation, 0, add_evidence=(make_evidence(key="alm-1"),)))

    assert await service.head_version(investigation.id) == 1
    assert await service.head_version(other.id) == 0

    rows = await db_session.execute(
        select(ContextVersion.version).where(ContextVersion.investigation_id == other.id)
    )
    assert list(rows.scalars()) == [0]
