"""create investigations table

Revision ID: 0001
Revises:
Create Date: 2026-10-26

The first migration. Creates the root entity every later table references, plus the unique
constraint that makes investigation creation idempotent under concurrent duplicate
requests.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "investigations",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("incident_path", sa.Text(), nullable=False),
        sa.Column("trigger_alarm_id", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_investigations"),
        sa.UniqueConstraint("idempotency_key", name="uq_investigations_idempotency_key"),
    )
    # Supports the worker's "oldest queued investigation" scan, added in milestone 3.
    op.create_index(
        "ix_investigations_status_created_at",
        "investigations",
        ["status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_investigations_status_created_at", table_name="investigations")
    op.drop_table("investigations")
