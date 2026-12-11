"""The investigation job queue.

A table rather than a message broker. PostgreSQL is already a hard dependency for the
context fabric, and ``SELECT ... FOR UPDATE SKIP LOCKED`` gives exactly-once claiming
without a second piece of infrastructure to run, monitor and keep consistent with the
database. The job and the work it produces then commit against the same server, so a job
marked complete and the context version it produced cannot disagree.

**The lease is what makes crash recovery possible.** A worker does not own a job outright;
it holds a lease that expires. If the process dies, the lease lapses and another worker
claims the job and resumes it from the last checkpoint. That is why the claim query filters
on lease expiry rather than only on status: a job stuck in ``running`` with a dead owner is
precisely the case that must be recoverable.
"""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from nettrace.db.models.base import Base, TimestampTz, enum_column, utc_now


class JobStatus(StrEnum):
    """Lifecycle of a queued investigation."""

    QUEUED = "queued"
    RUNNING = "running"
    #: Paused on the human-approval interrupt. Not running, not finished, and not eligible
    #: for reclaim - there is nothing to recover, only something to wait for.
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


#: Statuses a worker may claim from. ``RUNNING`` is included deliberately: a job whose lease
#: has expired is one whose owner died, and leaving it alone would strand the investigation.
CLAIMABLE: frozenset[JobStatus] = frozenset({JobStatus.QUEUED, JobStatus.RUNNING})

#: Statuses that will never run again.
TERMINAL: frozenset[JobStatus] = frozenset(
    {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED}
)


class InvestigationJob(Base):
    """One unit of work for a worker."""

    __tablename__ = "investigation_jobs"
    __table_args__ = (
        # One job per investigation. Without this, a duplicate enqueue would have two
        # workers legitimately claiming two jobs for the same investigation and racing to
        # write its context.
        Index("uq_investigation_jobs_investigation", "investigation_id", unique=True),
        # The claim query orders by priority then age; this index is what keeps it from
        # scanning the table as the queue grows.
        Index("ix_investigation_jobs_claimable", "status", "lease_expires_at", "created_at"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    investigation_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("investigations.id", ondelete="CASCADE"),
        nullable=False,
    )

    status: Mapped[JobStatus] = mapped_column(
        enum_column(JobStatus), nullable=False, default=JobStatus.QUEUED
    )

    #: How many times a worker has claimed this job. Incremented on claim, not on completion,
    #: so a job that crashes the worker repeatedly is visible rather than invisible.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    #: Identifier of the worker currently holding the lease.
    leased_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: When the lease lapses. Past this, another worker may claim the job.
    lease_expires_at: Mapped[TimestampTz | None] = mapped_column(nullable=True)
    #: Last heartbeat. Kept separately from the expiry so a stuck-but-alive worker can be
    #: told apart from a dead one when debugging.
    last_heartbeat_at: Mapped[TimestampTz | None] = mapped_column(nullable=True)

    #: Why the job failed, when it did.
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    #: A human's decision on the proposed remediation, waiting for the worker to resume the
    #: graph with it.
    #:
    #: It lives here rather than in the context version history because the history is a
    #: chain of ContextPatch rows that replay must be able to fold - inserting a row that is
    #: not a patch would break reconstruction of every later version. The decision is also
    #: runtime state rather than investigation state: it exists only between the approval
    #: call and the resume that consumes it.
    approval_decision: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)

    created_at: Mapped[TimestampTz] = mapped_column(nullable=False, default=utc_now)
    updated_at: Mapped[TimestampTz] = mapped_column(
        nullable=False, default=utc_now, onupdate=utc_now
    )

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL

    def __repr__(self) -> str:
        return f"<InvestigationJob {self.id} {self.status} attempts={self.attempts}>"
