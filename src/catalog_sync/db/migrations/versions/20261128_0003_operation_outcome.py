"""Operation outcome.

``sync_operations.outcome`` says how a succeeded operation succeeded: applied,
recovered (a POST whose response was lost, found afterwards) or already deleted.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-28 20:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "sync_operations",
        sa.Column(
            "outcome",
            sa.Enum(
                "applied",
                "recovered",
                "already_deleted",
                name="outcome",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_sync_operations_outcome"), "sync_operations", type_="check")
    op.drop_column("sync_operations", "outcome")
