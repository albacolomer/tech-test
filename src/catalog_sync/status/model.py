"""What ``status`` knows about a product, and the per-account verdict (pure).

The facts come from the database only (see ``collect``): the catalog, the feed rows,
the listings mirror as last read from Piezalia, and the sync bookkeeping.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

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

# Error codes that mean the account itself refuses us (a person must act).
PERMANENT_ACCOUNT_ERRORS = frozenset(
    {"token_expired", "invalid_token", "account_not_found", "no_token"}
)
# Account error codes recorded by the execution phase (the account was read fine).
EXECUTION_ERRORS = frozenset({"operations_failed", "portal_unavailable", "deletes_blocked"})


# ------------------------------------------------------------------------------ facts


@dataclass(frozen=True, slots=True)
class ImportInfo:
    import_id: int
    received_at: datetime
    status: ImportStatus
    file_name: str
    rejection_reason: RejectionReason | None = None


@dataclass(frozen=True, slots=True)
class ProductInfo:
    title: str
    price: Decimal
    accounts: tuple[int, ...]
    active: bool
    first_import_id: int
    last_seen_import_id: int
    last_changed_import_id: int
    removed_import_id: int | None


@dataclass(frozen=True, slots=True)
class RowErrorInfo:
    import_id: int
    line_no: int
    messages: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EventInfo:
    import_id: int
    created_at: datetime
    kind: ProductEventKind
    before: dict[str, Any] | None
    after: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class MirrorListing:
    account_id: int
    listing_id: str
    title: str
    price: Decimal
    portal_created_at: datetime
    observed_at: datetime
    observed_run_id: int | None

    @property
    def age_key(self) -> tuple[datetime, int, str]:
        """Oldest first, as the planner keeps duplicates: created_at, then id number."""
        digits = "".join(ch for ch in self.listing_id if ch.isdigit())
        return (self.portal_created_at, int(digits) if digits else 0, self.listing_id)


@dataclass(frozen=True, slots=True)
class OperationInfo:
    run_id: int
    action: OperationAction
    reason: OperationReason
    status: OperationStatus
    outcome: OperationOutcome | None
    listing_id: str | None
    error_code: str | None
    error_detail: str | None
    at: datetime  # finished, or created if never finished


@dataclass(frozen=True, slots=True)
class AccountHealth:
    last_attempt_at: datetime | None
    last_success_at: datetime | None
    last_error_code: str | None
    last_error_at: datetime | None


@dataclass(frozen=True, slots=True)
class SyncInfo:
    run_id: int
    status: SyncRunStatus
    started_at: datetime
    finished_at: datetime | None
    catalog_import_id: int | None


# ---------------------------------------------------------------------------- verdict


class Verdict(StrEnum):
    IN_SYNC = "in_sync"  # wanted, published, title and price as in the catalog
    OUTDATED = "outdated"  # wanted, published, but title or price differ
    MISSING = "missing"  # wanted, not published
    TO_REMOVE = "to_remove"  # not wanted, still published
    REMOVED = "removed"  # not wanted, not published


@dataclass(frozen=True, slots=True)
class AccountView:
    account_id: int
    wanted: bool
    verdict: Verdict
    kept: MirrorListing | None  # the listing that counts (the oldest)
    duplicates: tuple[MirrorListing, ...]  # extra listings with the same sku
    last_operation: OperationInfo | None
    health: AccountHealth | None
    open_alerts: frozenset[AlertKind]
    last_read_at: datetime | None  # latest observation of any listing in the account

    @property
    def unavailable(self) -> bool:
        code = self.health.last_error_code if self.health else None
        return AlertKind.ACCOUNT_UNAVAILABLE in self.open_alerts or (
            code in PERMANENT_ACCOUNT_ERRORS
        )

    @property
    def read_failed(self) -> bool:
        """The last sync could not read the account (a transient failure)."""
        code = self.health.last_error_code if self.health else None
        return (
            code is not None
            and code not in PERMANENT_ACCOUNT_ERRORS
            and code not in EXECUTION_ERRORS
        )

    @property
    def settled(self) -> bool:
        """Nothing left to do for this product in this account."""
        return self.verdict in (Verdict.IN_SYNC, Verdict.REMOVED) and not self.duplicates


def assess_account(
    account_id: int,
    *,
    wanted: bool,
    title: str | None,  # as published (already cut); None if not in the catalog
    price: Decimal | None,
    listings: list[MirrorListing],
    last_operation: OperationInfo | None,
    health: AccountHealth | None,
    open_alerts: frozenset[AlertKind],
    last_read_at: datetime | None,
) -> AccountView:
    ordered = sorted(listings, key=lambda listing: listing.age_key)
    kept, duplicates = (ordered[0], tuple(ordered[1:])) if ordered else (None, ())
    if not wanted:
        verdict = Verdict.TO_REMOVE if kept is not None else Verdict.REMOVED
        duplicates = ()  # all of them go; no listing is "kept"
    elif kept is None:
        verdict = Verdict.MISSING
    elif kept.title == title and kept.price == price:
        verdict = Verdict.IN_SYNC
    else:
        verdict = Verdict.OUTDATED
    return AccountView(
        account_id=account_id,
        wanted=wanted,
        verdict=verdict,
        kept=kept,
        duplicates=duplicates,
        last_operation=last_operation,
        health=health,
        open_alerts=open_alerts,
        last_read_at=last_read_at,
    )


# ----------------------------------------------------------------------------- status


@dataclass(frozen=True, slots=True)
class ProductStatus:
    product_id: str
    product: ProductInfo | None
    published_title: str | None  # the catalog title as sent to Piezalia
    max_title_length: int
    imports: dict[int, ImportInfo]  # the imports referenced here, by id
    latest_accepted_import_id: int | None
    latest_import_id: int | None  # any status: a later rejected feed shows here
    # Invalid rows of this product in the most recent import that had any.
    row_errors: tuple[RowErrorInfo, ...]
    events: tuple[EventInfo, ...]  # most recent first
    older_events: int  # events not included
    accounts: tuple[AccountView, ...]
    last_sync: SyncInfo | None  # latest finished (or running) sync
    suggestions: tuple[str, ...]  # similar ids, when this one is unknown

    @property
    def known(self) -> bool:
        return bool(
            self.product is not None
            or self.row_errors
            or any(view.kept or view.last_operation for view in self.accounts)
        )

    @property
    def quarantined(self) -> bool:
        """In the catalog, but its rows in the current feed are invalid."""
        return (
            self.product is not None
            and bool(self.row_errors)
            and self.row_errors[0].import_id == self.latest_accepted_import_id
        )

    @property
    def catalog_newer_than_last_sync(self) -> bool:
        if self.product is None or self.last_sync is None:
            return False
        synced = self.last_sync.catalog_import_id or 0
        changed = max(self.product.last_changed_import_id, self.product.removed_import_id or 0)
        return changed > synced
