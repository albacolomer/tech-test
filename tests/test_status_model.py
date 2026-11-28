"""The per-account verdict of ``status`` on its own (pure)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from catalog_sync.enums import AlertKind
from catalog_sync.status import AccountView, Verdict, assess_account
from catalog_sync.status.model import AccountHealth, MirrorListing

T0 = datetime(2026, 11, 28, 10, tzinfo=UTC)


def listing(
    listing_id: str, title: str = "Faro", price: str = "10.00", age: int = 0
) -> MirrorListing:
    return MirrorListing(
        account_id=1,
        listing_id=listing_id,
        title=title,
        price=Decimal(price),
        portal_created_at=T0 + timedelta(seconds=age),
        observed_at=T0,
        observed_run_id=1,
    )


def assess(
    *listings: MirrorListing,
    wanted: bool = True,
    health: AccountHealth | None = None,
    alerts: frozenset[AlertKind] = frozenset(),
) -> AccountView:
    return assess_account(
        1,
        wanted=wanted,
        title="Faro",
        price=Decimal("10.00"),
        listings=list(listings),
        last_operation=None,
        health=health,
        open_alerts=alerts,
        last_read_at=T0,
    )


@pytest.mark.parametrize(
    ("listings", "wanted", "verdict"),
    [
        ((listing("L1"),), True, Verdict.IN_SYNC),
        ((listing("L1", price="9.00"),), True, Verdict.OUTDATED),
        ((listing("L1", title="Faro "),), True, Verdict.OUTDATED),
        ((), True, Verdict.MISSING),
        ((listing("L1"),), False, Verdict.TO_REMOVE),
        ((), False, Verdict.REMOVED),
    ],
)
def test_verdicts(listings: tuple[MirrorListing, ...], wanted: bool, verdict: Verdict) -> None:
    view = assess(*listings, wanted=wanted)

    assert view.verdict is verdict
    assert view.settled is (verdict in (Verdict.IN_SYNC, Verdict.REMOVED))


def test_the_oldest_duplicate_counts_and_the_rest_are_pending() -> None:
    # Same creation time: L9 is older than L10 (by number, not as text).
    view = assess(listing("L10"), listing("L9", price="9.00"), listing("L100"))

    assert view.kept is not None and view.kept.listing_id == "L9"
    assert view.verdict is Verdict.OUTDATED
    assert [x.listing_id for x in view.duplicates] == ["L10", "L100"]
    assert not view.settled


def test_unwanted_duplicates_all_go() -> None:
    view = assess(listing("L1"), listing("L2", age=5), wanted=False)

    assert view.verdict is Verdict.TO_REMOVE
    assert view.duplicates == ()


@pytest.mark.parametrize(
    ("code", "alerts", "unavailable", "read_failed"),
    [
        ("token_expired", frozenset(), True, False),
        (None, frozenset({AlertKind.ACCOUNT_UNAVAILABLE}), True, False),
        ("unavailable", frozenset(), False, True),  # 503 while reading
        ("operations_failed", frozenset(), False, False),  # read fine, writes failed
        ("deletes_blocked", frozenset(), False, False),
        (None, frozenset(), False, False),
    ],
)
def test_account_health_flags(
    code: str | None, alerts: frozenset[AlertKind], unavailable: bool, read_failed: bool
) -> None:
    health = AccountHealth(T0, None, code, T0 if code else None)

    view = assess(health=health, alerts=alerts)

    assert (view.unavailable, view.read_failed) == (unavailable, read_failed)
