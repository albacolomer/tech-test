"""Initial schema.

Catalog (imports, row errors, products and their history), observed listings,
account health, sync runs and operations, and alerts.

Revision ID: 0001
Revises:
Create Date: 2026-11-28 11:49:39.181267
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "account_state",
        sa.Column("account_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.Text(), nullable=True),
        sa.Column("last_error_detail", sa.Text(), nullable=True),
        sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("account_id", name=op.f("pk_account_state")),
    )
    op.create_table(
        "feed_imports",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("file_name", sa.Text(), nullable=False),
        sa.Column("file_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "accepted",
                "rejected",
                name="status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("forced", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "rejection_reason",
            sa.Enum(
                "undecodable",
                "header_mismatch",
                "no_rows",
                "truncated",
                "too_many_removed",
                "too_many_invalid",
                name="rejection_reason",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column("rejection_detail", sa.Text(), nullable=True),
        sa.Column("rows_total", sa.Integer(), nullable=True),
        sa.Column("rows_invalid", sa.Integer(), nullable=True),
        sa.Column("products_added", sa.Integer(), nullable=True),
        sa.Column("products_updated", sa.Integer(), nullable=True),
        sa.Column("products_removed", sa.Integer(), nullable=True),
        sa.Column("products_restored", sa.Integer(), nullable=True),
        sa.Column("products_quarantined", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "(status = 'rejected') = (rejection_reason IS NOT NULL)",
            name=op.f("ck_feed_imports_rejection_reason_iff_rejected"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_feed_imports")),
    )
    op.create_index(
        op.f("ix_feed_imports_file_sha256"), "feed_imports", ["file_sha256"], unique=False
    )
    op.create_table(
        "feed_row_errors",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("import_id", sa.BigInteger(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("product_id", sa.Text(), nullable=True),
        sa.Column("errors", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("raw_fields", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.ForeignKeyConstraint(
            ["import_id"],
            ["feed_imports.id"],
            name=op.f("fk_feed_row_errors_import_id_feed_imports"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_feed_row_errors")),
    )
    op.create_index(
        op.f("ix_feed_row_errors_import_id"), "feed_row_errors", ["import_id"], unique=False
    )
    op.create_index(
        op.f("ix_feed_row_errors_product_id"), "feed_row_errors", ["product_id"], unique=False
    )
    op.create_table(
        "products",
        sa.Column("product_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("price", sa.Numeric(precision=7, scale=2), nullable=False),
        sa.Column("accounts", postgresql.ARRAY(sa.Integer()), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("first_import_id", sa.BigInteger(), nullable=False),
        sa.Column("last_seen_import_id", sa.BigInteger(), nullable=False),
        sa.Column("last_changed_import_id", sa.BigInteger(), nullable=False),
        sa.Column("removed_import_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("btrim(title) <> ''", name=op.f("ck_products_title_not_blank")),
        sa.CheckConstraint(
            "product_id <> '' AND product_id = btrim(product_id)",
            name=op.f("ck_products_product_id_trimmed"),
        ),
        sa.CheckConstraint(
            "active = (removed_import_id IS NULL)",
            name=op.f("ck_products_removed_import_iff_inactive"),
        ),
        sa.CheckConstraint(
            "cardinality(accounts) >= 1", name=op.f("ck_products_accounts_not_empty")
        ),
        sa.CheckConstraint("price > 0", name=op.f("ck_products_price_positive")),
        sa.ForeignKeyConstraint(
            ["first_import_id"],
            ["feed_imports.id"],
            name=op.f("fk_products_first_import_id_feed_imports"),
        ),
        sa.ForeignKeyConstraint(
            ["last_changed_import_id"],
            ["feed_imports.id"],
            name=op.f("fk_products_last_changed_import_id_feed_imports"),
        ),
        sa.ForeignKeyConstraint(
            ["last_seen_import_id"],
            ["feed_imports.id"],
            name=op.f("fk_products_last_seen_import_id_feed_imports"),
        ),
        sa.ForeignKeyConstraint(
            ["removed_import_id"],
            ["feed_imports.id"],
            name=op.f("fk_products_removed_import_id_feed_imports"),
        ),
        sa.PrimaryKeyConstraint("product_id", name=op.f("pk_products")),
    )
    op.create_table(
        "sync_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "running",
                "succeeded",
                "partial",
                "failed",
                "interrupted",
                name="status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("catalog_import_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "allow_mass_delete", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column(
            "summary",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(status = 'running') = (finished_at IS NULL)",
            name=op.f("ck_sync_runs_finished_iff_not_running"),
        ),
        sa.ForeignKeyConstraint(
            ["catalog_import_id"],
            ["feed_imports.id"],
            name=op.f("fk_sync_runs_catalog_import_id_feed_imports"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sync_runs")),
    )
    op.create_table(
        "alerts",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "kind",
            sa.Enum(
                "feed_rejected",
                "deletes_blocked",
                "account_unavailable",
                name="kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("import_id", sa.BigInteger(), nullable=True),
        sa.Column("run_id", sa.BigInteger(), nullable=True),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["import_id"], ["feed_imports.id"], name=op.f("fk_alerts_import_id_feed_imports")
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["sync_runs.id"], name=op.f("fk_alerts_run_id_sync_runs")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alerts")),
    )
    op.create_index(
        "ix_alerts_open_kind_account_id",
        "alerts",
        ["kind", "account_id"],
        unique=False,
        postgresql_where=sa.text("resolved_at IS NULL"),
    )
    op.create_table(
        "listings",
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("listing_id", sa.Text(), nullable=False),
        sa.Column("sku", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("price", sa.Numeric(precision=7, scale=2), nullable=False),
        sa.Column("portal_created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("portal_updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_run_id", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(
            ["observed_run_id"],
            ["sync_runs.id"],
            name=op.f("fk_listings_observed_run_id_sync_runs"),
        ),
        sa.PrimaryKeyConstraint("account_id", "listing_id", name=op.f("pk_listings")),
    )
    op.create_index("ix_listings_sku_account_id", "listings", ["sku", "account_id"], unique=False)
    op.create_table(
        "product_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("product_id", sa.Text(), nullable=False),
        sa.Column("import_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "created",
                "updated",
                "removed",
                "restored",
                name="kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("before", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("after", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["import_id"],
            ["feed_imports.id"],
            name=op.f("fk_product_events_import_id_feed_imports"),
        ),
        sa.ForeignKeyConstraint(
            ["product_id"],
            ["products.product_id"],
            name=op.f("fk_product_events_product_id_products"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_product_events")),
    )
    op.create_index(
        "ix_product_events_product_id_id", "product_events", ["product_id", "id"], unique=False
    )
    op.create_table(
        "sync_operations",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("product_id", sa.Text(), nullable=False),
        sa.Column("listing_id", sa.Text(), nullable=True),
        sa.Column(
            "action",
            sa.Enum(
                "create",
                "update",
                "delete",
                name="action",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "reason",
            sa.Enum(
                "missing",
                "outdated",
                "not_in_catalog",
                "account_not_requested",
                "duplicate",
                name="reason",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "in_progress",
                "succeeded",
                "failed",
                "uncertain",
                "blocked",
                "skipped",
                "interrupted",
                name="status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("before", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("after", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "action = 'create' OR listing_id IS NOT NULL",
            name=op.f("ck_sync_operations_listing_id_unless_create"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["sync_runs.id"],
            name=op.f("fk_sync_operations_run_id_sync_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sync_operations")),
    )
    op.create_index(
        "ix_sync_operations_product_id_account_id",
        "sync_operations",
        ["product_id", "account_id", "id"],
        unique=False,
    )
    op.create_index(
        "ix_sync_operations_run_id_status", "sync_operations", ["run_id", "status"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_sync_operations_run_id_status", table_name="sync_operations")
    op.drop_index("ix_sync_operations_product_id_account_id", table_name="sync_operations")
    op.drop_table("sync_operations")
    op.drop_index("ix_product_events_product_id_id", table_name="product_events")
    op.drop_table("product_events")
    op.drop_index("ix_listings_sku_account_id", table_name="listings")
    op.drop_table("listings")
    op.drop_index(
        "ix_alerts_open_kind_account_id",
        table_name="alerts",
        postgresql_where=sa.text("resolved_at IS NULL"),
    )
    op.drop_table("alerts")
    op.drop_table("sync_runs")
    op.drop_table("products")
    op.drop_index(op.f("ix_feed_row_errors_product_id"), table_name="feed_row_errors")
    op.drop_index(op.f("ix_feed_row_errors_import_id"), table_name="feed_row_errors")
    op.drop_table("feed_row_errors")
    op.drop_index(op.f("ix_feed_imports_file_sha256"), table_name="feed_imports")
    op.drop_table("feed_imports")
    op.drop_table("account_state")
