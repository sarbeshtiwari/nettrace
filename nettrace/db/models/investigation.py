"""The investigation record.

Deliberately minimal for milestone 1. It exists now because Alembic needs a real schema to
migrate to in order to prove migrations work, and because every table added in later
milestones — context versions, the job queue, agent steps — hangs off this one.

The idempotency key carries a unique constraint rather than being checked in application
code. Two concurrent requests with the same key must produce one investigation, and the
only place that can be guaranteed under concurrency is the database.
"""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy import Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from nettrace.db.models.base import Base, TimestampTz, enum_column, utc_now


class InvestigationStatus(StrEnum):
    """Lifecycle of an investigation."""

    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Investigation(Base):
    """One investigation of one incident."""

    __tablename__ = "investigations"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_investigations_idempotency_key"),
        Index("ix_investigations_status_created_at", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)

    #: Supplied by the client on creation. Unique, so a retried request returns the
    #: original investigation rather than starting a second one.
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)

    #: Incident directory this investigation reads its evidence from.
    incident_path: Mapped[str] = mapped_column(Text, nullable=False)

    #: The alarm the investigation started from.
    trigger_alarm_id: Mapped[str] = mapped_column(String(64), nullable=False)

    status: Mapped[InvestigationStatus] = mapped_column(
        enum_column(InvestigationStatus),
        nullable=False,
        default=InvestigationStatus.QUEUED,
    )

    created_at: Mapped[TimestampTz] = mapped_column(nullable=False, default=utc_now)
    updated_at: Mapped[TimestampTz] = mapped_column(
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )

    def __repr__(self) -> str:
        return f"<Investigation {self.id} {self.status}>"
