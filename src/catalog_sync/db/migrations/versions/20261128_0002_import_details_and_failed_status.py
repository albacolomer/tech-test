"""Import details and failed status.

``feed_imports.details`` holds what the counters cannot (guards evaluated and
overridden, file issues, warnings...). ``status`` gains ``failed``: an import whose
transaction failed is still recorded, in a transaction of its own.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-28 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATUS_CONSTRAINT = "status"  # becomes ck_feed_imports_status by naming convention


def upgrade() -> None:
    op.add_column(
        "feed_imports",
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.drop_constraint(op.f("ck_feed_imports_status"), "feed_imports", type_="check")
    op.create_check_constraint(
        _STATUS_CONSTRAINT, "feed_imports", "status IN ('accepted', 'rejected', 'failed')"
    )


def downgrade() -> None:
    # Failed attempts changed nothing else, so dropping them loses only their record.
    op.execute("DELETE FROM feed_imports WHERE status = 'failed'")
    op.drop_constraint(op.f("ck_feed_imports_status"), "feed_imports", type_="check")
    op.create_check_constraint(
        _STATUS_CONSTRAINT, "feed_imports", "status IN ('accepted', 'rejected')"
    )
    op.drop_column("feed_imports", "details")
