"""The PostgreSQL job queue.

Claiming uses ``SELECT ... FOR UPDATE SKIP LOCKED``. The two halves do different work and
both are necessary: ``FOR UPDATE`` locks the row a worker intends to take, and ``SKIP
LOCKED`` lets every other worker step over it instead of queueing behind it. Without
``SKIP LOCKED`` a pool of workers would serialise on the head of the queue, each waiting for
the one in front; with it they fan out across different jobs and the pool actually scales.

A claim is a single statement that locks, filters and updates together. Doing it as a select
followed by an update would leave a window in which two workers both read the same row as
claimable - the lock has to be taken in the same statement that decides the row is eligible.

**Queue depth is bounded.** When the backlog exceeds the limit, creation is refused with a
retry hint rather than accepted. A queue that accepts everything has not removed the limit,
only moved it to the point where latency becomes indistinguishable from an outage.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from nettrace.db.models.job import TERMINAL, InvestigationJob, JobStatus
from nettrace.runtime.leases import lease_deadline

logger = logging.getLogger(__name__)

#: Jobs allowed to be waiting before creation is refused.
DEFAULT_MAX_QUEUE_DEPTH: Final = 100

#: Seconds to tell a rejected client to wait. Roughly how long one investigation takes, so
#: a retry has a reasonable chance of finding room.
RETRY_AFTER_SECONDS: Final = 30


class QueueFullError(RuntimeError):
    """Raised when the backlog is at its limit.

    Carries the retry hint so the API can answer 429 with a ``Retry-After`` rather than
    inventing one at the edge.
    """

    def __init__(self, depth: int, limit: int) -> None:
        super().__init__(f"queue depth {depth} is at the limit of {limit}")
        self.depth = depth
        self.limit = limit
        self.retry_after_seconds = RETRY_AFTER_SECONDS


class JobNotFoundError(LookupError):
    """Raised when a job does not exist."""


@dataclass(frozen=True, slots=True)
class ClaimedJob:
    """A job this worker now holds a lease on."""

    id: str
    investigation_id: str
    attempts: int
    #: True when the previous holder's lease had lapsed, meaning this is a recovery rather
    #: than a first run. The worker resumes from the checkpoint either way, but the
    #: distinction belongs in the logs.
    recovered: bool


async def queue_depth(session: AsyncSession) -> int:
    """How many jobs are waiting to be claimed."""
    result = await session.execute(
        select(func.count())
        .select_from(InvestigationJob)
        .where(InvestigationJob.status == JobStatus.QUEUED)
    )
    return int(result.scalar_one())


async def enqueue(
    session: AsyncSession,
    investigation_id: str,
    *,
    max_depth: int = DEFAULT_MAX_QUEUE_DEPTH,
) -> InvestigationJob:
    """Add an investigation to the queue.

    Raises:
        QueueFullError: If the backlog is at *max_depth*.
    """
    depth = await queue_depth(session)
    if depth >= max_depth:
        raise QueueFullError(depth=depth, limit=max_depth)

    job = InvestigationJob(
        id=str(uuid.uuid4()),
        investigation_id=investigation_id,
        status=JobStatus.QUEUED,
    )
    session.add(job)
    await session.flush()
    return job


async def claim_next(
    session: AsyncSession,
    *,
    worker_id: str,
    now: datetime | None = None,
) -> ClaimedJob | None:
    """Claim the next available job, or return ``None`` when there is nothing to do.

    Eligible jobs are those queued, and those marked running whose lease has lapsed - the
    second case being a job whose worker died. Oldest first, so a job cannot be starved by a
    steady arrival of newer ones.

    The whole claim is one statement. Selecting and then updating would leave a window where
    two workers both saw the same row as claimable, and the lock must be taken by the same
    statement that decides eligibility for the claim to be exclusive.
    """
    moment = now or datetime.now(UTC)
    deadline = lease_deadline(now=moment)

    # Written as SQL because SQLAlchemy's ORM update does not express FOR UPDATE SKIP LOCKED
    # over a subquery, and the behaviour being relied on is precisely that clause.
    claimed = await session.execute(
        text(
            """
            UPDATE investigation_jobs AS j
               SET status = 'running',
                   leased_by = :worker_id,
                   lease_expires_at = :deadline,
                   last_heartbeat_at = :now,
                   attempts = j.attempts + 1,
                   updated_at = :now
             WHERE j.id = (
                   SELECT candidate.id
                     FROM investigation_jobs AS candidate
                    WHERE candidate.status = 'queued'
                       OR (candidate.status = 'running'
                           AND (candidate.lease_expires_at IS NULL
                                OR candidate.lease_expires_at <= :now))
                    ORDER BY candidate.created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
             )
         RETURNING j.id, j.investigation_id, j.attempts
            """
        ),
        {"worker_id": worker_id, "deadline": deadline, "now": moment},
    )
    row = claimed.first()
    if row is None:
        return None

    return ClaimedJob(
        id=row.id,
        investigation_id=row.investigation_id,
        attempts=row.attempts,
        # A first claim has attempts == 1 after the increment; anything higher means this
        # job has been claimed before and is being recovered.
        recovered=row.attempts > 1,
    )


async def heartbeat(
    session: AsyncSession,
    job_id: str,
    *,
    worker_id: str,
    now: datetime | None = None,
) -> bool:
    """Renew the lease on a job this worker holds.

    Returns:
        ``False`` when the lease was not renewed because this worker no longer holds it -
        another worker reclaimed the job after the lease lapsed. The caller must stop
        working: continuing would mean two workers writing one investigation, which is the
        exact condition the lease exists to prevent.
    """
    moment = now or datetime.now(UTC)
    result = await session.execute(
        update(InvestigationJob)
        .where(
            InvestigationJob.id == job_id,
            InvestigationJob.leased_by == worker_id,
            InvestigationJob.status == JobStatus.RUNNING,
        )
        .values(
            lease_expires_at=lease_deadline(now=moment),
            last_heartbeat_at=moment,
            updated_at=moment,
        )
        # RETURNING rather than a row count: whether the renewal matched is the whole answer,
        # and asking the statement to report it is clearer than inspecting cursor metadata.
        .returning(InvestigationJob.id)
    )
    return result.first() is not None


async def finish(
    session: AsyncSession,
    job_id: str,
    *,
    status: JobStatus,
    error: str | None = None,
) -> None:
    """Mark a job finished and release its lease.

    Raises:
        ValueError: If *status* is not terminal or awaiting approval. A job cannot be
            "finished" into a state it can still be claimed from.
    """
    if status not in TERMINAL and status is not JobStatus.AWAITING_APPROVAL:
        raise ValueError(f"{status} is not a finishing status")

    await session.execute(
        update(InvestigationJob)
        .where(InvestigationJob.id == job_id)
        .values(
            status=status,
            leased_by=None,
            lease_expires_at=None,
            error=error,
            updated_at=datetime.now(UTC),
        )
    )


async def get_job(session: AsyncSession, investigation_id: str) -> InvestigationJob:
    """The job for an investigation.

    Raises:
        JobNotFoundError: If the investigation has no job.
    """
    result = await session.execute(
        select(InvestigationJob).where(InvestigationJob.investigation_id == investigation_id)
    )
    job = result.scalar_one_or_none()
    if job is None:
        raise JobNotFoundError(f"no job for investigation {investigation_id}")
    return job


async def request_cancellation(session: AsyncSession, investigation_id: str) -> bool:
    """Ask for an investigation to be cancelled.

    A queued job is cancelled outright. A running one is marked cancelled and its lease
    released, which the worker notices on its next heartbeat and stops - cooperative rather
    than forced, because killing a worker mid-patch would leave the transaction to roll back
    anyway and tell the operator nothing.

    Returns:
        ``False`` when the job has already finished and there is nothing to cancel.
    """
    job = await get_job(session, investigation_id)
    if job.is_terminal:
        return False

    await session.execute(
        update(InvestigationJob)
        .where(InvestigationJob.id == job.id)
        .values(
            status=JobStatus.CANCELLED,
            leased_by=None,
            lease_expires_at=None,
            updated_at=datetime.now(UTC),
        )
    )
    return True


async def requeue(session: AsyncSession, investigation_id: str) -> InvestigationJob:
    """Put a paused or finished investigation back in the queue.

    Used to resume after human approval, and to retry a failure. Attempts are deliberately
    not reset: the history of how many times this investigation has been picked up is worth
    more than a tidy counter.
    """
    job = await get_job(session, investigation_id)
    await session.execute(
        update(InvestigationJob)
        .where(InvestigationJob.id == job.id)
        .values(
            status=JobStatus.QUEUED,
            leased_by=None,
            lease_expires_at=None,
            error=None,
            updated_at=datetime.now(UTC),
        )
    )
    await session.refresh(job)
    return job
