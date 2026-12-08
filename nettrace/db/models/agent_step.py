"""A durable record of every agent step.

The step history is not derivable from anything else. A step that failed produces a context
version with no changes, and only the step record distinguishes "the log analyst looked and
found nothing" from "the log analyst could not run". A report that silently omits an
analyst's findings is overclaiming, so the absence has to be recorded somewhere queryable.

It also serves three consumers the context fabric cannot: the Server-Sent Events stream
reads new rows to tell a client what is happening, milestone 4's metrics aggregate latency
and token usage from them, and milestone 5's evaluation reports tokens per investigation
from measured figures rather than estimates.
"""

from __future__ import annotations

from sqlalchemy import ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from nettrace.db.models.base import Base, TimestampTz, utc_now


class AgentStep(Base):
    """One agent execution within one investigation."""

    __tablename__ = "agent_steps"
    __table_args__ = (
        # The event stream polls for steps after a given sequence number; this index is what
        # makes that a seek rather than a scan.
        Index("ix_agent_steps_investigation_seq", "investigation_id", "sequence"),
    )

    investigation_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("investigations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: Monotonic within one investigation. Assigned by the writer rather than by a global
    #: sequence, so the ordering a client sees matches the order steps actually finished.
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)

    agent: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)

    #: Context version the agent read, and the version its patch produced. Equal when the
    #: step applied nothing.
    context_version_in: Mapped[int] = mapped_column(Integer, nullable=False)
    context_version_out: Mapped[int] = mapped_column(Integer, nullable=False)

    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    #: Why the step did not end in ``ok``.
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)

    #: Evidence identifiers the model cited that do not exist, and whether the reply needed
    #: repairing. Both are model-quality signals worth keeping rather than discarding.
    diagnostics: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False, default=dict)

    created_at: Mapped[TimestampTz] = mapped_column(nullable=False, default=utc_now)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def __repr__(self) -> str:
        return f"<AgentStep {self.investigation_id}#{self.sequence} {self.agent} {self.status}>"
