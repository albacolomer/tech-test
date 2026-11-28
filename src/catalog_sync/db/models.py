"""ORM models.

- Desired state, written by ``import``: :class:`FeedImport`, :class:`FeedRowError`,
  :class:`Product` (current catalog) and :class:`ProductEvent` (its history).
- Actual state as last observed by ``sync``: :class:`Listing` (mirror of Piezalia)
  and :class:`AccountState` (health of each account).
- Sync bookkeeping: :class:`SyncRun` and :class:`SyncOperation`.
- :class:`Alert`: guard trips and account problems that need a person.

Everything ``status`` shows comes from these tables, never from logs.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Enum,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from catalog_sync.db.base import Base
from catalog_sync.enums import (
    AlertKind,
    ImportStatus,
    OperationAction,
    OperationOutcome,
    OperationReason,
    OperationStatus,
    ProductEventKind,
    RejectionReason,
    SyncRunStatus,
)


def _enum(enum_class: type[StrEnum], name: str) -> Enum:
    """Text column restricted by a CHECK constraint to the enum's values."""
    return Enum(
        enum_class,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda members: [member.value for member in members],
        validate_strings=True,
    )


def _id() -> Mapped[int]:
    return mapped_column(BigInteger, Identity(), primary_key=True)


def _created_at() -> Mapped[datetime]:
    return mapped_column(server_default=func.now())


# --------------------------------------------------------------------------- desired state


class FeedImport(Base):
    """One ``import`` run, accepted or rejected."""

    __tablename__ = "feed_imports"

    id: Mapped[int] = _id()
    file_name: Mapped[str] = mapped_column(Text)
    file_sha256: Mapped[str] = mapped_column(String(64), index=True)
    received_at: Mapped[datetime] = _created_at()
    status: Mapped[ImportStatus] = mapped_column(_enum(ImportStatus, "status"))
    forced: Mapped[bool] = mapped_column(server_default=false())
    rejection_reason: Mapped[RejectionReason | None] = mapped_column(
        _enum(RejectionReason, "rejection_reason")
    )
    rejection_detail: Mapped[str | None] = mapped_column(Text)
    # Counters; null when the file could not be parsed far enough to count.
    rows_total: Mapped[int | None]  # data rows, blank lines excluded
    rows_invalid: Mapped[int | None]
    products_added: Mapped[int | None]
    products_updated: Mapped[int | None]
    products_removed: Mapped[int | None]
    products_restored: Mapped[int | None]
    products_quarantined: Mapped[int | None]  # present, kept their last good data
    # What the counters cannot hold: guards evaluated and overridden, file issues,
    # warnings, invalid new products not created, the error of a failed import...
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))

    __table_args__ = (
        CheckConstraint(
            "(status = 'rejected') = (rejection_reason IS NOT NULL)",
            name="rejection_reason_iff_rejected",
        ),
    )


class FeedRowError(Base):
    """An invalid feed row. ``product_id`` is set when it was readable."""

    __tablename__ = "feed_row_errors"

    id: Mapped[int] = _id()
    import_id: Mapped[int] = mapped_column(
        ForeignKey("feed_imports.id", ondelete="CASCADE"), index=True
    )
    line_no: Mapped[int]
    product_id: Mapped[str | None] = mapped_column(Text, index=True)
    # [{"field": "price", "code": "invalid_format", "message": "..."}]
    errors: Mapped[list[dict[str, Any]]]
    raw_fields: Mapped[list[str]]


class Product(Base):
    """Current desired state of a product. Removed products stay, inactive, for history."""

    __tablename__ = "products"

    product_id: Mapped[str] = mapped_column(Text, primary_key=True)
    # As in the feed (trimmed). Truncation to the portal's limit happens when publishing.
    title: Mapped[str] = mapped_column(Text)
    price: Mapped[Decimal]
    # Accounts where it must be published: sorted, no duplicates.
    accounts: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    active: Mapped[bool]
    first_import_id: Mapped[int] = mapped_column(ForeignKey("feed_imports.id"))
    last_seen_import_id: Mapped[int] = mapped_column(ForeignKey("feed_imports.id"))
    last_changed_import_id: Mapped[int] = mapped_column(ForeignKey("feed_imports.id"))
    removed_import_id: Mapped[int | None] = mapped_column(ForeignKey("feed_imports.id"))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint(
            "product_id <> '' AND product_id = btrim(product_id)", name="product_id_trimmed"
        ),
        CheckConstraint("btrim(title) <> ''", name="title_not_blank"),
        CheckConstraint("price > 0", name="price_positive"),
        CheckConstraint("cardinality(accounts) >= 1", name="accounts_not_empty"),
        CheckConstraint("active = (removed_import_id IS NULL)", name="removed_import_iff_inactive"),
    )


class ProductEvent(Base):
    """A change to a product made by an import. ``before``/``after``: title, price, accounts."""

    __tablename__ = "product_events"

    id: Mapped[int] = _id()
    product_id: Mapped[str] = mapped_column(ForeignKey("products.product_id"))
    import_id: Mapped[int] = mapped_column(ForeignKey("feed_imports.id"))
    kind: Mapped[ProductEventKind] = mapped_column(_enum(ProductEventKind, "kind"))
    before: Mapped[dict[str, Any] | None]
    after: Mapped[dict[str, Any] | None]
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (Index("ix_product_events_product_id_id", "product_id", "id"),)


# ------------------------------------------------------------------- actual state (observed)


class Listing(Base):
    """A Piezalia listing as last observed (or written) by ``sync``, manual ones included."""

    __tablename__ = "listings"

    account_id: Mapped[int] = mapped_column(primary_key=True)
    listing_id: Mapped[str] = mapped_column(Text, primary_key=True)
    sku: Mapped[str | None] = mapped_column(Text)  # null: published by hand, not ours
    title: Mapped[str] = mapped_column(Text)
    price: Mapped[Decimal]
    portal_created_at: Mapped[datetime]
    portal_updated_at: Mapped[datetime]
    observed_at: Mapped[datetime]
    observed_run_id: Mapped[int | None] = mapped_column(ForeignKey("sync_runs.id"))

    __table_args__ = (Index("ix_listings_sku_account_id", "sku", "account_id"),)


class AccountState(Base):
    """Health of a Piezalia account, as of the last sync that tried it."""

    __tablename__ = "account_state"

    account_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    last_attempt_at: Mapped[datetime | None]
    last_success_at: Mapped[datetime | None]  # complete fetch and every operation done
    last_error_code: Mapped[str | None] = mapped_column(Text)  # e.g. token_expired
    last_error_detail: Mapped[str | None] = mapped_column(Text)
    last_error_at: Mapped[datetime | None]
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


# ----------------------------------------------------------------------- sync bookkeeping


class SyncRun(Base):
    __tablename__ = "sync_runs"

    id: Mapped[int] = _id()
    started_at: Mapped[datetime] = _created_at()
    finished_at: Mapped[datetime | None]
    status: Mapped[SyncRunStatus] = mapped_column(_enum(SyncRunStatus, "status"))
    # Catalog version the plan was built from (latest accepted import at the time).
    catalog_import_id: Mapped[int | None] = mapped_column(ForeignKey("feed_imports.id"))
    allow_mass_delete: Mapped[bool] = mapped_column(server_default=false())
    error_detail: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))

    __table_args__ = (
        CheckConstraint(
            "(status = 'running') = (finished_at IS NULL)", name="finished_iff_not_running"
        ),
    )


class SyncOperation(Base):
    """One planned write. ``product_id`` is the listing's sku (it may not be in the catalog)."""

    __tablename__ = "sync_operations"

    id: Mapped[int] = _id()
    run_id: Mapped[int] = mapped_column(ForeignKey("sync_runs.id", ondelete="CASCADE"))
    account_id: Mapped[int]
    product_id: Mapped[str] = mapped_column(Text)
    listing_id: Mapped[str | None] = mapped_column(Text)  # set on create once known
    action: Mapped[OperationAction] = mapped_column(_enum(OperationAction, "action"))
    reason: Mapped[OperationReason] = mapped_column(_enum(OperationReason, "reason"))
    status: Mapped[OperationStatus] = mapped_column(_enum(OperationStatus, "status"))
    outcome: Mapped[OperationOutcome | None] = mapped_column(  # set when succeeded
        _enum(OperationOutcome, "outcome")
    )
    # Listing content (title, price) before and after the write, when it applies.
    before: Mapped[dict[str, Any] | None]
    after: Mapped[dict[str, Any] | None]
    attempts: Mapped[int] = mapped_column(server_default=text("0"))
    error_code: Mapped[str | None] = mapped_column(Text)
    error_detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    finished_at: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint(
            "action = 'create' OR listing_id IS NOT NULL", name="listing_id_unless_create"
        ),
        Index("ix_sync_operations_run_id_status", "run_id", "status"),
        Index("ix_sync_operations_product_id_account_id", "product_id", "account_id", "id"),
    )


# ------------------------------------------------------------------------------- alerts


class Alert(Base):
    """Something that needs a person. Open while ``resolved_at`` is null."""

    __tablename__ = "alerts"

    id: Mapped[int] = _id()
    created_at: Mapped[datetime] = _created_at()
    kind: Mapped[AlertKind] = mapped_column(_enum(AlertKind, "kind"))
    account_id: Mapped[int | None]
    import_id: Mapped[int | None] = mapped_column(ForeignKey("feed_imports.id"))
    run_id: Mapped[int | None] = mapped_column(ForeignKey("sync_runs.id"))
    message: Mapped[str] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    resolved_at: Mapped[datetime | None]

    __table_args__ = (
        Index(
            "ix_alerts_open_kind_account_id",
            "kind",
            "account_id",
            postgresql_where=text("resolved_at IS NULL"),
        ),
    )
