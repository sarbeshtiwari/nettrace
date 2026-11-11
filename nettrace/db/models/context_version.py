"""Stored context versions.

The version history *is* the context. Only two things are persisted: the genesis snapshot
at version 0 and one patch per version after it. The head is recomputed by folding them,
which means there is exactly one source of truth and no possibility of a cached context
drifting from the patches that are supposed to produce it.

Version 0 is a snapshot rather than a patch because replay needs somewhere to start, and a
"genesis patch" would need fields no other patch has. Everything from version 1 onwards is
a pure delta.
"""

from __future__ import annotations

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from nettrace.db.models.base import Base, TimestampTz, utc_now


class ContextVersion(Base):
    """One version of one investigation's context."""

    __tablename__ = "context_versions"
    __table_args__ = (
        # The real guarantee behind optimistic concurrency. Two agents that both read head
        # N and both try to write N+1 cannot both succeed, whatever the application layer
        # believes about who got there first.
        CheckConstraint("version >= 0", name="version_non_negative"),
        CheckConstraint(
            "(version = 0 AND parent_version IS NULL) "
            "OR (version > 0 AND parent_version = version - 1)",
            name="parent_is_previous_version",
        ),
        Index("ix_context_versions_investigation_created", "investigation_id", "created_at"),
    )

    investigation_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("investigations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    version: Mapped[int] = mapped_column(Integer, primary_key=True)

    #: ``NULL`` at version 0, which is what identifies the genesis snapshot.
    parent_version: Mapped[int | None] = mapped_column(Integer, nullable=True)

    author_agent: Mapped[str] = mapped_column(String(64), nullable=False)

    #: The genesis context at version 0; the serialized ``ContextPatch`` thereafter. JSONB
    #: rather than text so a version history can be queried in SQL during debugging without
    #: round-tripping through the application.
    patch_json: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)

    created_at: Mapped[TimestampTz] = mapped_column(nullable=False, default=utc_now)

    @property
    def is_genesis(self) -> bool:
        """Whether this row is the initial snapshot rather than a delta."""
        return self.parent_version is None

    def __repr__(self) -> str:
        return f"<ContextVersion {self.investigation_id}@{self.version} by {self.author_agent}>"
