"""Sync planner: what to write in each Piezalia account so it matches the catalog.

A pure function: it compares the desired state (active products) with the listings
just fetched from each account and returns the operations. No API calls, no
database, no clock. Running it again on the result of its own plan gives no writes.

Rules, per account:

- Listings without ``sku`` were published by hand: never touched, never counted.
- Every listing with a ``sku`` is ours ("managed"), whoever created it.
- Several listings with the same ``sku``: the oldest (``created_at``, then the numeric
  part of the id) is kept, the others are deleted as duplicates.
- A product wanted in the account with no listing: CREATE.
- A kept listing whose title or price differs from the product: UPDATE (in place;
  ``sku`` cannot change, so the listing is never recreated).
- A kept listing that matches: no-op.
- A kept listing whose product is not active, or does not want this account: DELETE.

Titles are compared as they would be published: cut to the portal's maximum.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from catalog_sync.enums import OperationAction, OperationReason
from catalog_sync.piezalia.models import Listing

_ACTION_ORDER = {OperationAction.DELETE: 0, OperationAction.UPDATE: 1, OperationAction.CREATE: 2}


@dataclass(frozen=True, slots=True)
class DesiredProduct:
    """An active catalog product, as the planner needs it."""

    product_id: str
    title: str  # as in the catalog; cut when published
    price: Decimal
    accounts: frozenset[int]


@dataclass(frozen=True, slots=True)
class PlannedOperation:
    account_id: int
    action: OperationAction
    reason: OperationReason
    product_id: str  # the listing's sku: it may not be in the catalog
    listing_id: str | None  # None for CREATE
    # What CREATE and UPDATE send. None for DELETE.
    title: str | None = None
    price: Decimal | None = None
    # The listing as it is now. None for CREATE.
    current_title: str | None = None
    current_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Unchanged:
    account_id: int
    product_id: str
    listing_id: str


@dataclass(frozen=True, slots=True)
class AccountPlan:
    account_id: int
    operations: tuple[PlannedOperation, ...]  # deletes, then updates, then creates
    unchanged: tuple[Unchanged, ...]
    managed_listings: int  # listings with a sku now: the base of the deletion cap
    manual_listings: tuple[str, ...]  # listing ids without sku, left alone

    def _count(self, action: OperationAction) -> int:
        return sum(1 for op in self.operations if op.action is action)

    @property
    def creates(self) -> int:
        return self._count(OperationAction.CREATE)

    @property
    def updates(self) -> int:
        return self._count(OperationAction.UPDATE)

    @property
    def deletes(self) -> int:
        return self._count(OperationAction.DELETE)


@dataclass(frozen=True, slots=True)
class Plan:
    accounts: Mapping[int, AccountPlan]  # by account id, ascending
    # Accounts some product wants but whose listings were not given (unavailable).
    unplanned_accounts: frozenset[int]

    @property
    def operations(self) -> tuple[PlannedOperation, ...]:
        return tuple(op for plan in self.accounts.values() for op in plan.operations)


def publish_title(title: str, max_length: int) -> str:
    """The title as sent to the portal: cut to ``max_length``, without trailing spaces
    (a cut can land right after one)."""
    return title if len(title) <= max_length else title[:max_length].rstrip()


def plan_sync(
    desired: Iterable[DesiredProduct],
    listings: Mapping[int, Sequence[Listing]],
    *,
    max_title_length: int,
) -> Plan:
    """Plan every account in ``listings`` (complete fetches only: an account missing
    there is not planned at all, so nothing is deleted on partial knowledge)."""
    products: dict[str, DesiredProduct] = {}
    for product in desired:
        if product.product_id in products:
            raise ValueError(f"product {product.product_id!r} given twice")
        products[product.product_id] = product

    wanted_accounts = {account for p in products.values() for account in p.accounts}
    plans = {
        account_id: _plan_account(account_id, listings[account_id], products, max_title_length)
        for account_id in sorted(listings)
    }
    return Plan(plans, frozenset(wanted_accounts - listings.keys()))


def _plan_account(
    account_id: int,
    listings: Sequence[Listing],
    products: Mapping[str, DesiredProduct],
    max_title_length: int,
) -> AccountPlan:
    by_sku: dict[str, list[Listing]] = defaultdict(list)
    manual: list[str] = []
    for listing in listings:
        if listing.account != account_id:
            raise ValueError(f"listing {listing.listing_id} is not in account {account_id}")
        if listing.sku is None:
            manual.append(listing.listing_id)
        else:
            by_sku[listing.sku].append(listing)

    operations: list[PlannedOperation] = []
    unchanged: list[Unchanged] = []

    def delete(listing: Listing, reason: OperationReason) -> None:
        operations.append(
            PlannedOperation(
                account_id,
                OperationAction.DELETE,
                reason,
                product_id=listing.sku or "",
                listing_id=listing.listing_id,
                current_title=listing.title,
                current_price=listing.price,
            )
        )

    for sku, group in by_sku.items():
        keep, *extras = sorted(group, key=lambda listing: listing.sort_key)
        product = products.get(sku)
        if product is None or account_id not in product.accounts:
            reason = (
                OperationReason.NOT_IN_CATALOG
                if product is None
                else OperationReason.ACCOUNT_NOT_REQUESTED
            )
            for listing in (keep, *extras):  # all go: the reason says why
                delete(listing, reason)
            continue

        for extra in extras:
            delete(extra, OperationReason.DUPLICATE)
        title = publish_title(product.title, max_title_length)
        if keep.title == title and keep.price == product.price:
            unchanged.append(Unchanged(account_id, sku, keep.listing_id))
            continue
        operations.append(
            PlannedOperation(
                account_id,
                OperationAction.UPDATE,
                OperationReason.OUTDATED,
                product_id=sku,
                listing_id=keep.listing_id,
                title=title,
                price=product.price,
                current_title=keep.title,
                current_price=keep.price,
            )
        )

    for product in products.values():
        if account_id in product.accounts and product.product_id not in by_sku:
            operations.append(
                PlannedOperation(
                    account_id,
                    OperationAction.CREATE,
                    OperationReason.MISSING,
                    product_id=product.product_id,
                    listing_id=None,
                    title=publish_title(product.title, max_title_length),
                    price=product.price,
                )
            )

    operations.sort(key=lambda op: (_ACTION_ORDER[op.action], op.product_id, op.listing_id or ""))
    return AccountPlan(
        account_id=account_id,
        operations=tuple(operations),
        unchanged=tuple(sorted(unchanged, key=lambda u: u.product_id)),
        managed_listings=sum(len(group) for group in by_sku.values()),
        manual_listings=tuple(manual),
    )
