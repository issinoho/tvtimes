"""tmdb enrichment confirmed

Revision ID: d8e3b6a1f4c2
Revises: c4f1a8e2d6b3
Create Date: 2026-12-09 00:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8e3b6a1f4c2"
down_revision: str | None = "c4f1a8e2d6b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("tmdb_enrichment", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("confirmed", sa.Boolean(), nullable=False, server_default=sa.false())
        )
    # Rows looked up with a year were chosen by it, and the export has trusted
    # them so far. Yearless rows stay unconfirmed: a yearless film with a
    # description now has a key of its own (services.tmdb.cache_key), looked
    # up afresh by client.match.
    op.execute(
        "UPDATE tmdb_enrichment SET confirmed = true WHERE negative = false AND query_year <> ''"
    )


def downgrade() -> None:
    with op.batch_alter_table("tmdb_enrichment", schema=None) as batch_op:
        batch_op.drop_column("confirmed")
