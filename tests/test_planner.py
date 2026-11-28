"""The sync planner: each rule on small cases, then the real feeds against the
simulator's seeded listings. Expected numbers for the real data were worked out with
a separate script (set differences over the parsed feeds and the seed config), not
with the planner."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from catalog_sync.enums import OperationAction, OperationReason
from catalog_sync.feed import ParsedFeed, parse_feed
from catalog_sync.piezalia import Listing
from catalog_sync.planner import (
    DesiredProduct,
    Plan,
    PlannedOperation,
    plan_sync,
    publish_title,
)

A = OperationAction
R = OperationReason
T0 = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
REPO = Path(__file__).resolve().parents[1]


def listing(
    listing_id: str,
    sku: str | None,
    title: str = "Faro",
    price: str = "10.00",
    *,
    account: int = 1,
    age: int = 0,  # seconds after T0
) -> Listing:
    created = T0 + timedelta(seconds=age)
    return Listing(
        listing_id=listing_id,
        account=account,
        sku=sku,
        title=title,
        price=Decimal(price),
        created_at=created,
        updated_at=created,
    )


def product(
    product_id: str, title: str = "Faro", price: str = "10.00", accounts: Iterable[int] = (1,)
) -> DesiredProduct:
    return DesiredProduct(product_id, title, Decimal(price), frozenset(accounts))


def plan(desired: Iterable[DesiredProduct], listings: Mapping[int, Sequence[Listing]]) -> Plan:
    return plan_sync(desired, listings, max_title_length=80)


def ops(result: Plan) -> list[tuple[int, A, R, str, str | None]]:
    return [
        (op.account_id, op.action, op.reason, op.product_id, op.listing_id)
        for op in result.operations
    ]


# --------------------------------------------------------------------------- the rules


def test_creates_what_is_missing() -> None:
    result = plan([product("P1", "Faro", "12.50", accounts=(1, 2))], {1: [], 2: []})

    assert ops(result) == [
        (1, A.CREATE, R.MISSING, "P1", None),
        (2, A.CREATE, R.MISSING, "P1", None),
    ]
    create = result.operations[0]
    assert (create.title, create.price, create.current_title, create.current_price) == (
        "Faro",
        Decimal("12.50"),
        None,
        None,
    )


@pytest.mark.parametrize(
    ("title", "price"), [("Faro nuevo", "10.00"), ("Faro", "11.00"), ("Faro nuevo", "11.00")]
)
def test_updates_in_place_when_title_or_price_differ(title: str, price: str) -> None:
    result = plan([product("P1", title, price)], {1: [listing("L7", "P1")]})

    [update] = result.operations
    assert (update.action, update.reason, update.listing_id) == (A.UPDATE, R.OUTDATED, "L7")
    assert (update.title, update.price) == (title, Decimal(price))
    assert (update.current_title, update.current_price) == ("Faro", Decimal("10.00"))


def test_matching_listing_is_a_no_op() -> None:
    # Prices compare as numbers: the portal's "20.00" is the catalog's 20.
    result = plan([product("P1", price="20")], {1: [listing("L7", "P1", price="20.00")]})

    assert result.operations == ()
    [unchanged] = result.accounts[1].unchanged
    assert (unchanged.product_id, unchanged.listing_id) == ("P1", "L7")


def test_titles_are_compared_exactly() -> None:
    # The old integration published untrimmed titles; the catalog trims them.
    result = plan([product("P1", "Faro")], {1: [listing("L7", "P1", "Faro ")]})

    assert ops(result) == [(1, A.UPDATE, R.OUTDATED, "P1", "L7")]


def test_deletes_listings_not_in_the_catalog_or_not_for_this_account() -> None:
    desired = [product("P1", accounts=(2,))]
    listings = {
        1: [listing("L1", "P1"), listing("L2", "GONE")],
        2: [listing("L3", "P1", account=2)],
    }

    result = plan(desired, listings)

    assert ops(result) == [
        (1, A.DELETE, R.NOT_IN_CATALOG, "GONE", "L2"),
        (1, A.DELETE, R.ACCOUNT_NOT_REQUESTED, "P1", "L1"),
    ]
    delete = result.operations[0]
    assert (delete.title, delete.price, delete.current_title) == (None, None, "Faro")


def test_manual_listings_are_never_touched() -> None:
    manual = [listing("L1", None, "Faro"), listing("L2", None, "Lote de tornillos")]

    # Not deleted (no sku), not adopted (even with a product's exact title), not counted.
    result = plan([product("P1", "Faro")], {1: [*manual, listing("L3", "OLD")]})

    assert ops(result) == [
        (1, A.DELETE, R.NOT_IN_CATALOG, "OLD", "L3"),
        (1, A.CREATE, R.MISSING, "P1", None),
    ]
    account = result.accounts[1]
    assert account.manual_listings == ("L1", "L2")
    assert account.managed_listings == 1


def test_duplicates_keep_the_oldest_and_delete_the_rest() -> None:
    listings = [
        listing("L5", "P1", price="11.00", age=20),
        listing("L3", "P1", price="12.00", age=10),  # oldest: kept, and updated
        listing("L9", "P1", price="10.00", age=30),  # matches, but is a duplicate
    ]

    result = plan([product("P1", price="10.00")], {1: listings})

    assert ops(result) == [
        (1, A.DELETE, R.DUPLICATE, "P1", "L5"),
        (1, A.DELETE, R.DUPLICATE, "P1", "L9"),
        (1, A.UPDATE, R.OUTDATED, "P1", "L3"),
    ]
    assert result.accounts[1].managed_listings == 3  # duplicates count as managed


def test_duplicates_created_together_keep_the_lowest_numeric_id() -> None:
    # Same created_at: "L9" is older than "L10" (as text it would sort after it).
    listings = [listing("L10", "P1"), listing("L9", "P1"), listing("L100", "P1")]

    result = plan([product("P1")], {1: listings})

    assert ops(result) == [
        (1, A.DELETE, R.DUPLICATE, "P1", "L10"),
        (1, A.DELETE, R.DUPLICATE, "P1", "L100"),
    ]
    assert [u.listing_id for u in result.accounts[1].unchanged] == ["L9"]


def test_duplicates_of_an_unwanted_sku_all_go_with_the_real_reason() -> None:
    listings = [listing("L1", "GONE"), listing("L2", "GONE", age=5)]

    result = plan([], {1: listings})

    assert ops(result) == [
        (1, A.DELETE, R.NOT_IN_CATALOG, "GONE", "L1"),
        (1, A.DELETE, R.NOT_IN_CATALOG, "GONE", "L2"),
    ]


def test_accounts_without_listings_are_not_planned() -> None:
    # Account 4 could not be read (expired token): no plan for it at all, so nothing
    # is decided on partial knowledge. An account read as empty is planned normally.
    result = plan([product("P1", accounts=(2, 4))], {2: []})

    assert list(result.accounts) == [2]
    assert result.unplanned_accounts == frozenset({4})
    assert ops(result) == [(2, A.CREATE, R.MISSING, "P1", None)]


def test_operations_are_ordered_deletes_updates_creates_per_account() -> None:
    desired = [product("B", accounts=(1, 2)), product("A", price="9.00", accounts=(1, 2))]
    listings = {
        2: [listing("L3", "Z", account=2), listing("L4", "A", account=2)],
        1: [listing("L1", "A"), listing("L2", "Y")],
    }

    result = plan(desired, listings)

    assert ops(result) == [
        (1, A.DELETE, R.NOT_IN_CATALOG, "Y", "L2"),
        (1, A.UPDATE, R.OUTDATED, "A", "L1"),
        (1, A.CREATE, R.MISSING, "B", None),
        (2, A.DELETE, R.NOT_IN_CATALOG, "Z", "L3"),
        (2, A.UPDATE, R.OUTDATED, "A", "L4"),
        (2, A.CREATE, R.MISSING, "B", None),
    ]
    assert [(p.creates, p.updates, p.deletes) for p in result.accounts.values()] == [
        (1, 1, 1),
        (1, 1, 1),
    ]


LONG = "MANDO ELEVALUNAS TRASERO IZQUIERDO MERCEDES-BENZ CLA-KLASSE COUPE (C117) 1.6 CDI GASOLINA"


def test_long_titles_are_cut_before_comparing() -> None:
    cut = publish_title(LONG, 80)
    assert len(LONG) > 80 and cut == LONG[:80]

    created = plan([product("P1", LONG)], {1: []}).operations[0]
    unchanged = plan([product("P1", LONG)], {1: [listing("L1", "P1", cut)]})

    assert created.title == cut
    assert unchanged.operations == ()  # not "updated" on every run


@pytest.mark.parametrize(
    ("title", "expected"),
    [("abc", "abc"), ("abcde", "abcde"), ("abcdef", "abcde"), ("abcd ef", "abcd")],
)
def test_publish_title(title: str, expected: str) -> None:
    assert publish_title(title, 5) == expected


def test_inconsistent_input_is_refused() -> None:
    with pytest.raises(ValueError, match="given twice"):
        plan([product("P1"), product("P1")], {1: []})
    with pytest.raises(ValueError, match="not in account 1"):
        plan([], {1: [listing("L1", "P1", account=2)]})


def test_the_inputs_are_not_modified() -> None:
    desired = [product("P1", price="11.00")]
    listings = {1: [listing("L1", "P1"), listing("L2", "P1", age=1)]}
    before = (list(desired), {k: list(v) for k, v in listings.items()})

    first = plan(desired, listings)

    assert (desired, listings) == before
    assert plan(desired, listings) == first  # deterministic


# --------------------------------------------------------------------------- real data


def parse(name: str) -> ParsedFeed:
    data = (REPO / "data" / name).read_bytes()
    return parse_feed(data, known_accounts=(1, 2, 3, 4), max_invalid_ratio=0.10)


def desired_from(rows: Mapping[str, tuple[str, Decimal, tuple[int, ...]]]) -> list[DesiredProduct]:
    return [DesiredProduct(pid, t, p, frozenset(a)) for pid, (t, p, a) in rows.items()]


def catalog(feed: ParsedFeed) -> dict[str, tuple[str, Decimal, tuple[int, ...]]]:
    return {r.product_id: (r.title, r.price, r.accounts) for r in feed.rows}


def seeded_listings() -> dict[int, list[Listing]]:
    """The simulator's boot listings, numbered L1, L2... in config order, as it does."""
    config = json.loads((REPO / "portal-sim" / "config" / "default.json").read_text("utf-8"))
    listings: dict[int, list[Listing]] = {account: [] for account in (1, 2, 3, 4)}
    for number, seed in enumerate(config["seed_listings"], start=1):
        account = int(seed["account"])
        listings[account].append(
            listing(f"L{number}", seed["sku"], seed["title"], seed["price"], account=account)
        )
    return listings


def apply(plan_: Plan, listings: Mapping[int, Sequence[Listing]]) -> dict[int, list[Listing]]:
    """What the portal would hold after executing every operation."""
    result = {account: list(items) for account, items in listings.items()}
    for n, op in enumerate(plan_.operations):
        items = result[op.account_id]
        if op.action is A.DELETE:
            items[:] = [x for x in items if x.listing_id != op.listing_id]
            continue
        assert op.title is not None and op.price is not None
        if op.action is A.UPDATE:
            items[:] = [
                x.model_copy(update={"title": op.title, "price": op.price})
                if x.listing_id == op.listing_id
                else x
                for x in items
            ]
        else:
            items.append(
                listing(f"N{n}", op.product_id, op.title, str(op.price), account=op.account_id)
            )
    return result


def counts(result: Plan) -> dict[int, tuple[int, int, int, int, int, int]]:
    """Per account: managed, creates, updates, no-ops, not-in-catalog and account deletes."""

    return {
        account: (
            p.managed_listings,
            p.creates,
            p.updates,
            len(p.unchanged),
            sum(1 for op in p.operations if op.reason is R.NOT_IN_CATALOG),
            sum(1 for op in p.operations if op.reason is R.ACCOUNT_NOT_REQUESTED),
        )
        for account, p in result.accounts.items()
    }


def test_first_sync_of_day1_against_the_seeded_portal() -> None:
    seeds = seeded_listings()

    result = plan(desired_from(catalog(parse("feed_dia1.csv"))), seeds)

    assert counts(result) == {
        1: (38, 105, 11, 21, 6, 0),
        2: (66, 157, 21, 35, 10, 0),
        3: (84, 205, 42, 37, 5, 0),
        4: (42, 85, 13, 20, 9, 0),
    }
    assert len(result.operations) == 552 + 87 + 30
    # The 5 manual listings are listed as ignored and appear in no operation.
    manual = {x.listing_id for items in seeds.values() for x in items if x.sku is None}
    assert {m for p in result.accounts.values() for m in p.manual_listings} == manual
    assert manual.isdisjoint({op.listing_id for op in result.operations})
    # The simulator's special scenarios are on the plan's path.
    creates = {(op.account_id, op.product_id) for op in result.operations if op.action is A.CREATE}
    assert {(1, "5110541"), (2, "P2000417")} <= creates


def test_executing_the_plan_converges_and_day2_plans_the_differences() -> None:
    day1, day2 = parse("feed_dia1.csv"), parse("feed_dia2.csv")
    desired1 = desired_from(catalog(day1))
    after_day1 = apply(plan(desired1, seeded_listings()), seeded_listings())

    assert plan(desired1, after_day1).operations == ()  # a second sync writes nothing

    # The catalog after importing day 2: its valid rows, plus the quarantined
    # products with their day-1 data.
    rows = catalog(day2)
    rows.update({pid: catalog(day1)[pid] for pid in day2.quarantined_ids})
    result = plan(desired_from(rows), after_day1)

    assert counts(result) == {
        1: (137, 10, 9, 122, 6, 0),
        2: (213, 9, 21, 178, 14, 0),
        3: (284, 13, 25, 246, 11, 2),
        4: (118, 8, 9, 99, 5, 5),
    }
    assert plan(desired_from(rows), apply(result, after_day1)).operations == ()
    # Nothing quarantined is touched.
    assert day2.quarantined_ids.isdisjoint({op.product_id for op in result.operations})


def test_planned_writes_are_valid_for_the_portal() -> None:
    result = plan(desired_from(catalog(parse("feed_dia2.csv"))), seeded_listings())

    writes: list[PlannedOperation] = [op for op in result.operations if op.action is not A.DELETE]
    assert writes
    for op in writes:
        assert op.title and op.title == op.title.strip() and len(op.title) <= 80
        assert op.price is not None and Decimal("0") < op.price <= Decimal("99999.99")
        assert op.price == op.price.quantize(Decimal("0.01"))
