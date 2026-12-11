"""add approval decision to jobs

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-10

Somewhere to park a human's approval decision between the API call that records it and the
worker that resumes the graph with it.

Deliberately not in context_versions: that table is a chain of ContextPatch rows which replay
folds into every later version, and inserting a row that is not a patch would break
reconstruction from that point on.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "investigation_jobs",
        sa.Column("approval_decision", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("investigation_jobs", "approval_decision")
