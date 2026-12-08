"""The job queue against real PostgreSQL.

Every behaviour here is PostgreSQL behaviour. ``FOR UPDATE SKIP LOCKED``, lease expiry
measured against the server's clock, a unique index refusing a duplicate enqueue - none of it
is exercised by a substitute, so a suite that passed against SQLite would prove nothing about
the guarantee the worker pool depends on.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from nettrace.db.models import Investigation, InvestigationJob, JobStatus
from nettrace.runtime.leases import (
    HEARTBEAT_INTERVAL,
    LEASE_DURATION,
    MISSED_HEARTBEATS_BEFORE_EXPIRY,
    is_expired,
    lease_deadline,
)
from nettrace.runtime.queue import (
    JobNotFoundError,
    QueueFullError,
    claim_next,
    enqueue,
    finish,
    get_job,
    heartbeat,
    queue_depth,
    request_cancellation,
    requeue,
)

pytestmark = pytest.mark.requires_db


async def _investigation(session: AsyncSession, suffix: str = "") -> Investigation:
    row = Investigation(
        id=str(uuid.uuid4()),
        idempotency_key=f"queue-{uuid.uuid4()}{suffix}",
        incident_path="nettrace/simulator/data/incidents/bad_config_push-42",
        trigger_alarm_id="alm-820b12557cbb",
    )
    session.add(row)
    await session.flush()
    return row


# --- lease policy ------------------------------------------------------------------


def test_a_lease_outlives_several_heartbeats() -> None:
    """The two intervals are not independent.

    If a lease lapsed after one missed heartbeat, an ordinary scheduling delay would look
    like a death and two workers would run the same investigation - the one thing the lease
    exists to prevent.
    """
    assert LEASE_DURATION > HEARTBEAT_INTERVAL
    assert MISSED_HEARTBEATS_BEFORE_EXPIRY >= 3


def test_expiry_is_computed_against_the_lease_duration() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    assert lease_deadline(now=now) == now + LEASE_DURATION
    assert not is_expired(now + timedelta(seconds=1), now=now)
    assert is_expired(now - timedelta(seconds=1), now=now)


def test_a_missing_lease_counts_as_expired() -> None:
    """A job running with no lease is one whose worker died before recording it.

    Treating that as still-owned would strand the investigation forever.
    """
    assert is_expired(None)


# --- enqueue -----------------------------------------------------------------------


async def test_enqueueing_puts_a_job_in_the_queue(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    job = await enqueue(db_session, investigation.id)

    assert job.status is JobStatus.QUEUED
    assert job.attempts == 0
    assert job.leased_by is None
    assert await queue_depth(db_session) == 1


async def test_one_investigation_cannot_have_two_jobs(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """Two jobs would mean two workers legitimately racing to write one context."""
    await enqueue(db_session, investigation.id)
    with pytest.raises(IntegrityError):
        await enqueue(db_session, investigation.id)
        await db_session.flush()


async def test_a_full_queue_refuses_with_a_retry_hint(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """A queue that accepts everything has moved its limit, not removed it."""
    await enqueue(db_session, investigation.id, max_depth=5)

    with pytest.raises(QueueFullError) as raised:
        other = await _investigation(db_session, "-overflow")
        await enqueue(db_session, other.id, max_depth=1)

    assert raised.value.depth == 1
    assert raised.value.limit == 1
    assert raised.value.retry_after_seconds > 0


async def test_depth_counts_only_waiting_jobs(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """Running work is not backlog."""
    await enqueue(db_session, investigation.id)
    assert await queue_depth(db_session) == 1

    await claim_next(db_session, worker_id="worker-1")
    assert await queue_depth(db_session) == 0


# --- claiming ----------------------------------------------------------------------


async def test_claiming_takes_a_lease_and_counts_the_attempt(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    await enqueue(db_session, investigation.id)

    claimed = await claim_next(db_session, worker_id="worker-1")

    assert claimed is not None
    assert claimed.investigation_id == investigation.id
    assert claimed.attempts == 1
    assert not claimed.recovered

    job = await get_job(db_session, investigation.id)
    assert job.status is JobStatus.RUNNING
    assert job.leased_by == "worker-1"
    assert job.lease_expires_at is not None
    assert job.last_heartbeat_at is not None


async def test_an_empty_queue_yields_nothing(db_session: AsyncSession) -> None:
    assert await claim_next(db_session, worker_id="worker-1") is None


async def test_a_claimed_job_is_not_claimed_again_while_its_lease_holds(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    await enqueue(db_session, investigation.id)
    assert await claim_next(db_session, worker_id="worker-1") is not None
    assert await claim_next(db_session, worker_id="worker-2") is None


async def test_jobs_are_claimed_oldest_first(db_session: AsyncSession) -> None:
    """Otherwise a steady arrival of new work starves whatever is already waiting."""
    first = await _investigation(db_session, "-first")
    second = await _investigation(db_session, "-second")

    await enqueue(db_session, first.id)
    await db_session.flush()
    await enqueue(db_session, second.id)
    await db_session.flush()

    claimed = await claim_next(db_session, worker_id="worker-1")
    assert claimed is not None
    assert claimed.investigation_id == first.id


async def test_two_workers_claiming_at_once_get_different_jobs(
    db_engine: AsyncEngine,
) -> None:
    """The point of SKIP LOCKED.

    Run on separate connections because that is the only way the clause does anything: two
    claims inside one transaction cannot contend. Without SKIP LOCKED the second worker would
    block on the first's lock instead of stepping over it to the next job.
    """
    created: list[str] = []
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        for index in range(2):
            row = Investigation(
                id=str(uuid.uuid4()),
                idempotency_key=f"skip-locked-{uuid.uuid4()}-{index}",
                incident_path="nettrace/simulator/data/incidents/bad_config_push-42",
                trigger_alarm_id="alm-820b12557cbb",
            )
            setup.add(row)
            created.append(row.id)
        await setup.flush()
        for investigation_id in created:
            await enqueue(setup, investigation_id)
        await setup.commit()

    async def claim(worker_id: str) -> str | None:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            job = await claim_next(session, worker_id=worker_id)
            await session.commit()
            return job.investigation_id if job else None

    try:
        first, second = await asyncio.gather(claim("worker-1"), claim("worker-2"))
        assert first is not None
        assert second is not None
        assert first != second, "two workers must never hold the same job"
        assert {first, second} == set(created)
    finally:
        async with AsyncSession(db_engine) as cleanup:
            for investigation_id in created:
                row = await cleanup.get(Investigation, investigation_id)
                if row is not None:
                    await cleanup.delete(row)
            await cleanup.commit()


# --- heartbeats and recovery ---------------------------------------------------------


async def test_a_heartbeat_extends_the_lease(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    await enqueue(db_session, investigation.id)
    await claim_next(db_session, worker_id="worker-1")
    before = (await get_job(db_session, investigation.id)).lease_expires_at

    later = datetime.now(UTC) + timedelta(seconds=10)
    assert await heartbeat(
        db_session,
        (await get_job(db_session, investigation.id)).id,
        worker_id="worker-1",
        now=later,
    )

    await db_session.refresh(await get_job(db_session, investigation.id))
    after = (await get_job(db_session, investigation.id)).lease_expires_at
    assert before is not None
    assert after is not None
    assert after > before


async def test_a_heartbeat_from_the_wrong_worker_is_refused(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """A worker that lost its lease must find out and stop.

    Continuing would mean two workers writing one investigation.
    """
    await enqueue(db_session, investigation.id)
    await claim_next(db_session, worker_id="worker-1")
    job = await get_job(db_session, investigation.id)

    assert not await heartbeat(db_session, job.id, worker_id="worker-2")


async def test_an_expired_lease_lets_another_worker_recover_the_job(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """The crash-recovery path, which is the whole reason leases expire."""
    await enqueue(db_session, investigation.id)
    first = await claim_next(db_session, worker_id="worker-1")
    assert first is not None

    # Simulate the worker dying: the lease lapses and nothing renews it.
    await db_session.execute(
        update(InvestigationJob)
        .where(InvestigationJob.id == first.id)
        .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )

    recovered = await claim_next(db_session, worker_id="worker-2")

    assert recovered is not None
    assert recovered.id == first.id
    assert recovered.investigation_id == investigation.id
    assert recovered.attempts == 2
    assert recovered.recovered, "a second claim is a recovery, and should say so"

    job = await get_job(db_session, investigation.id)
    assert job.leased_by == "worker-2"


async def test_a_running_job_with_no_lease_is_recoverable(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """A worker that died between claiming and recording its lease must not strand the job."""
    await enqueue(db_session, investigation.id)
    first = await claim_next(db_session, worker_id="worker-1")
    assert first is not None

    await db_session.execute(
        update(InvestigationJob)
        .where(InvestigationJob.id == first.id)
        .values(lease_expires_at=None)
    )

    assert await claim_next(db_session, worker_id="worker-2") is not None


# --- finishing, cancelling, requeueing --------------------------------------------------


async def test_finishing_releases_the_lease(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    await enqueue(db_session, investigation.id)
    claimed = await claim_next(db_session, worker_id="worker-1")
    assert claimed is not None

    await finish(db_session, claimed.id, status=JobStatus.COMPLETED)

    job = await get_job(db_session, investigation.id)
    assert job.status is JobStatus.COMPLETED
    assert job.leased_by is None
    assert job.lease_expires_at is None
    assert job.is_terminal
    # A finished job is never claimed again, whatever its lease looked like.
    assert await claim_next(db_session, worker_id="worker-2") is None


async def test_a_failure_records_why(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    await enqueue(db_session, investigation.id)
    claimed = await claim_next(db_session, worker_id="worker-1")
    assert claimed is not None

    await finish(db_session, claimed.id, status=JobStatus.FAILED, error="provider unreachable")

    job = await get_job(db_session, investigation.id)
    assert job.status is JobStatus.FAILED
    assert job.error == "provider unreachable"


async def test_finishing_into_a_claimable_status_is_rejected(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """A job cannot be "finished" into a state it can still be claimed from."""
    await enqueue(db_session, investigation.id)
    claimed = await claim_next(db_session, worker_id="worker-1")
    assert claimed is not None

    with pytest.raises(ValueError, match="not a finishing status"):
        await finish(db_session, claimed.id, status=JobStatus.QUEUED)


async def test_awaiting_approval_is_a_valid_pause(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """Paused on the interrupt is not running, not finished, and not recoverable.

    There is nothing to recover - only something to wait for - so it must not be reclaimed.
    """
    await enqueue(db_session, investigation.id)
    claimed = await claim_next(db_session, worker_id="worker-1")
    assert claimed is not None

    await finish(db_session, claimed.id, status=JobStatus.AWAITING_APPROVAL)

    job = await get_job(db_session, investigation.id)
    assert job.status is JobStatus.AWAITING_APPROVAL
    assert not job.is_terminal
    assert await claim_next(db_session, worker_id="worker-2") is None


async def test_cancelling_a_running_job_releases_it(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    await enqueue(db_session, investigation.id)
    await claim_next(db_session, worker_id="worker-1")

    assert await request_cancellation(db_session, investigation.id)

    job = await get_job(db_session, investigation.id)
    assert job.status is JobStatus.CANCELLED
    assert job.leased_by is None


async def test_cancelling_a_finished_job_changes_nothing(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    await enqueue(db_session, investigation.id)
    claimed = await claim_next(db_session, worker_id="worker-1")
    assert claimed is not None
    await finish(db_session, claimed.id, status=JobStatus.COMPLETED)

    assert not await request_cancellation(db_session, investigation.id)
    assert (await get_job(db_session, investigation.id)).status is JobStatus.COMPLETED


async def test_requeueing_makes_a_paused_job_claimable_again(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """How an approved investigation resumes."""
    await enqueue(db_session, investigation.id)
    claimed = await claim_next(db_session, worker_id="worker-1")
    assert claimed is not None
    await finish(db_session, claimed.id, status=JobStatus.AWAITING_APPROVAL)

    await requeue(db_session, investigation.id)

    job = await get_job(db_session, investigation.id)
    assert job.status is JobStatus.QUEUED
    # Attempts are not reset: how often this investigation has been picked up is worth more
    # than a tidy counter.
    assert job.attempts == 1
    assert await claim_next(db_session, worker_id="worker-2") is not None


async def test_asking_about_an_unknown_investigation_raises(db_session: AsyncSession) -> None:
    with pytest.raises(JobNotFoundError):
        await get_job(db_session, "inv-does-not-exist")


async def test_the_claim_query_ignores_other_investigations_jobs(
    db_session: AsyncSession, investigation: Investigation
) -> None:
    """A cancelled job must not be handed to a worker."""
    await enqueue(db_session, investigation.id)
    await request_cancellation(db_session, investigation.id)

    assert await claim_next(db_session, worker_id="worker-1") is None
    rows = await db_session.execute(
        select(InvestigationJob.status).where(InvestigationJob.investigation_id == investigation.id)
    )
    assert rows.scalar_one() == JobStatus.CANCELLED
