"""create investigation jobs and agent steps

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-08

The job queue and the durable step history.

The unique index on investigation_id is the guarantee that one investigation has one job:
without it a duplicate enqueue would let two workers each legitimately claim a job for the
same investigation and race to write its context.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "investigation_jobs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("investigation_id", sa.String(length=36), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("leased_by", sa.String(length=64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["investigation_id"],
            ["investigations.id"],
            name="fk_investigation_jobs_investigation_id_investigations",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_investigation_jobs"),
        sa.CheckConstraint("attempts >= 0", name="ck_investigation_jobs_attempts_non_negative"),
    )
    op.create_index(
        "uq_investigation_jobs_investigation",
        "investigation_jobs",
        ["investigation_id"],
        unique=True,
    )
    op.create_index(
        "ix_investigation_jobs_claimable",
        "investigation_jobs",
        ["status", "lease_expires_at", "created_at"],
    )

    op.create_table(
        "agent_steps",
        sa.Column("investigation_id", sa.String(length=36), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("agent", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("context_version_in", sa.Integer(), nullable=False),
        sa.Column("context_version_out", sa.Integer(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("diagnostics", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["investigation_id"],
            ["investigations.id"],
            name="fk_agent_steps_investigation_id_investigations",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("investigation_id", "sequence", name="pk_agent_steps"),
    )
    op.create_index(
        "ix_agent_steps_investigation_seq", "agent_steps", ["investigation_id", "sequence"]
    )


def downgrade() -> None:
    op.drop_index("ix_agent_steps_investigation_seq", table_name="agent_steps")
    op.drop_table("agent_steps")
    op.drop_index("ix_investigation_jobs_claimable", table_name="investigation_jobs")
    op.drop_index("uq_investigation_jobs_investigation", table_name="investigation_jobs")
    op.drop_table("investigation_jobs")
