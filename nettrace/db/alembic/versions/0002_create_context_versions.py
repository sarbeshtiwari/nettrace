"""create context versions table

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-03

The context version history. Version 0 holds the genesis snapshot (parent_version NULL)
and every later row holds one patch, which is what the check constraint enforces.

The composite primary key is the concurrency guarantee: two agents that both read head N
cannot both insert version N+1.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "context_versions",
        sa.Column("investigation_id", sa.String(length=36), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("parent_version", sa.Integer(), nullable=True),
        sa.Column("author_agent", sa.String(length=64), nullable=False),
        sa.Column("patch_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["investigation_id"],
            ["investigations.id"],
            name="fk_context_versions_investigation_id_investigations",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("investigation_id", "version", name="pk_context_versions"),
        sa.CheckConstraint("version >= 0", name="ck_context_versions_version_non_negative"),
        sa.CheckConstraint(
            "(version = 0 AND parent_version IS NULL) "
            "OR (version > 0 AND parent_version = version - 1)",
            name="ck_context_versions_parent_is_previous_version",
        ),
    )
    op.create_index(
        "ix_context_versions_investigation_created",
        "context_versions",
        ["investigation_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_context_versions_investigation_created", table_name="context_versions")
    op.drop_table("context_versions")
