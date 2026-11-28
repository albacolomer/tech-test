"""The import service against a real Postgres, with the real feeds and small synthetic
ones. Each test starts from an empty database; the service commits for real."""

from __future__ import annotations

import hashlib
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from catalog_sync import importer
from catalog_sync.cli import app
from catalog_sync.db.models import Alert, FeedImport, FeedRowError, Product, ProductEvent
from catalog_sync.enums import AlertKind, ImportStatus, ProductEventKind, RejectionReason
from catalog_sync.exit_codes import ExitCode
from catalog_sync.importer import ImportResult, import_feed
from test_feed_files import DAY2_QUARANTINED, DAY2_REMOVED, DAY2_ROW_ERRORS

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[1]
DAY1 = (REPO / "data" / "feed_dia1.csv").read_bytes()
DAY2 = (REPO / "data" / "feed_dia2.csv").read_bytes()
HEADER = "product_id,title,price,store_id"
K = ProductEventKind
Factory = sessionmaker[Session]


def run(
    factory: Factory,
    data: bytes,
    *,
    force: bool = False,
    name: str = "feed.csv",
    max_invalid_ratio: float = 0.10,
) -> ImportResult:
    return import_feed(
        factory,
        data,
        file_name=name,
        known_accounts=(1, 2, 3, 4),
        max_invalid_ratio=max_invalid_ratio,
        max_removed_ratio=0.20,
        force=force,
    )


def csv(*rows: str, final_newline: bool = True) -> bytes:
    return ("\n".join([HEADER, *rows]) + ("\n" if final_newline else "")).encode()


def base_rows(n: int = 10, price: str = "10.00") -> list[str]:
    """A01..Ann, all valid."""
    return [f"A{i:02},Pieza A{i:02},{price},1" for i in range(1, n + 1)]


def catalog(factory: Factory) -> dict[str, tuple[Any, ...]]:
    """Every product with every column but the timestamps."""
    with factory() as session:
        return {
            p.product_id: (
                p.title,
                p.price,
                p.accounts,
                p.active,
                p.first_import_id,
                p.last_seen_import_id,
                p.last_changed_import_id,
                p.removed_import_id,
            )
            for p in session.scalars(select(Product))
        }


def product(factory: Factory, product_id: str) -> Product | None:
    with factory() as session:
        return session.get(Product, product_id)


def feed_import(factory: Factory, import_id: int | None) -> FeedImport:
    with factory() as session:
        found = session.get(FeedImport, import_id)
        assert found is not None
        return found


def events(factory: Factory, **filters: Any) -> list[ProductEvent]:
    with factory() as session:
        query = select(ProductEvent).filter_by(**filters).order_by(ProductEvent.id)
        return list(session.scalars(query))


def row_errors(factory: Factory, import_id: int | None) -> list[FeedRowError]:
    with factory() as session:
        query = select(FeedRowError).filter_by(import_id=import_id)
        return list(session.scalars(query.order_by(FeedRowError.line_no)))


def alerts(factory: Factory) -> list[Alert]:
    with factory() as session:
        return list(session.scalars(select(Alert).order_by(Alert.id)))


def table_count(factory: Factory, model: Any) -> int:
    with factory() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def accepted(result: ImportResult) -> importer.ImportCounts:
    assert result.status is ImportStatus.ACCEPTED, result.decision or result.error
    assert result.exit_code is ExitCode.OK
    assert result.counts is not None
    return result.counts


# --------------------------------------------------------------------------- real feeds


def test_day1_initial_import(session_factory: Factory) -> None:
    result = run(session_factory, DAY1, name="feed_dia1.csv")

    counts = accepted(result)
    assert (counts.added, counts.updated, counts.removed, counts.restored) == (600, 0, 0, 0)
    assert (counts.quarantined, counts.unchanged) == (0, 0)
    assert not result.forced

    record = feed_import(session_factory, result.import_id)
    assert (record.file_name, record.file_sha256) == (
        "feed_dia1.csv",
        hashlib.sha256(DAY1).hexdigest(),
    )
    assert (record.status, record.forced, record.rejection_reason) == (
        ImportStatus.ACCEPTED,
        False,
        None,
    )
    assert (record.rows_total, record.rows_invalid) == (600, 0)
    assert (record.products_added, record.products_updated, record.products_removed) == (
        600,
        0,
        0,
    )
    assert (record.products_restored, record.products_quarantined) == (0, 0)
    assert record.details["removal"] == {"active": 0, "removed": 0, "ratio": 0.0, "max_ratio": 0.2}
    assert [w["code"] for w in record.details["warnings"]] == ["title_replacement_character"]

    products = catalog(session_factory)
    assert len(products) == 600
    assert all(p[3] and p[4:] == (result.import_id,) * 3 + (None,) for p in products.values())
    assert products["0044000602"][:3] == (
        "Piloto luz matrícula derecho Renault Clio I",
        Decimal("6.00"),
        [3],
    )
    created = events(session_factory)
    assert len(created) == 600
    assert {e.kind for e in created} == {K.CREATED}
    first = next(e for e in created if e.product_id == "0044000602")
    assert (first.before, first.after) == (
        None,
        {"title": "Piloto luz matrícula derecho Renault Clio I", "price": "6.00", "accounts": [3]},
    )
    assert row_errors(session_factory, result.import_id) == []
    assert alerts(session_factory) == []


def test_day2_incremental_import(session_factory: Factory) -> None:
    day1 = run(session_factory, DAY1)
    before = catalog(session_factory)

    result = run(session_factory, DAY2, name="feed_dia2.csv")

    counts = accepted(result)
    assert (counts.added, counts.updated, counts.removed, counts.restored) == (20, 64, 30, 0)
    assert (counts.quarantined, counts.unchanged) == (28, 478)
    assert (counts.not_created, counts.not_restored) == ((), ())

    record = feed_import(session_factory, result.import_id)
    assert (record.rows_total, record.rows_invalid) == (602, 36)
    assert (record.products_added, record.products_updated, record.products_removed) == (
        20,
        64,
        30,
    )
    assert (record.products_restored, record.products_quarantined) == (0, 28)
    assert record.details["removal"] == {
        "active": 600,
        "removed": 30,
        "ratio": 0.05,
        "max_ratio": 0.2,
    }
    assert record.details["unchanged"] == 478
    assert (record.details["blank_lines"], record.details["valid_products"]) == (2, 562)
    assert len(record.details["warnings"]) == 8

    after = catalog(session_factory)
    assert len(after) == 620  # removed products stay, inactive
    assert sum(p[3] for p in after.values()) == 590
    # Removed: exactly the day-1 products absent from day 2, data kept.
    removed = {pid for pid, p in after.items() if not p[3]}
    assert removed == DAY2_REMOVED
    for product_id in DAY2_REMOVED:
        assert after[product_id][:3] == before[product_id][:3]
        assert after[product_id][6:] == (result.import_id, result.import_id)
    # Ids with surrounding spaces in day 2 matched their existing products.
    assert "OP971D" in after
    assert not any(pid != pid.strip() for pid in after)
    # The 20 new products belong to this import.
    new = {pid for pid, p in after.items() if p[4] == result.import_id}
    assert len(new) == 20
    assert new.isdisjoint(before)

    kinds = Counter(e.kind for e in events(session_factory, import_id=result.import_id))
    assert kinds == {K.CREATED: 20, K.UPDATED: 64, K.REMOVED: 30}
    assert day1.import_id != result.import_id


def test_day2_row_errors_are_persisted(session_factory: Factory) -> None:
    run(session_factory, DAY1)
    result = run(session_factory, DAY2)

    stored = row_errors(session_factory, result.import_id)
    assert [(e.line_no, e.product_id, tuple(x["code"] for x in e.errors)) for e in stored] == [
        (line, product_id, tuple(code.value for code in codes))
        for line, product_id, codes in DAY2_ROW_ERRORS
    ]
    by_line = {e.line_no: e for e in stored}
    gratis = by_line[154]
    assert gratis.raw_fields[2] == "GRATIS"
    assert gratis.errors == [
        {
            "field": "price",
            "code": "price_not_a_number",
            "message": "price 'GRATIS' no es un número con punto decimal",
        }
    ]
    assert len(by_line[106].raw_fields) == 3  # malformed row, id still readable
    assert len(by_line[129].raw_fields) == 5
    assert by_line[465].product_id is None  # unreadable: stored, quarantines nothing


def test_day2_quarantined_products_keep_their_day1_data(session_factory: Factory) -> None:
    day1 = run(session_factory, DAY1)
    before = catalog(session_factory)

    day2 = run(session_factory, DAY2)

    after = catalog(session_factory)
    # Invalid prices, accounts and titles, conflicting duplicates (54174, 55883...) and
    # malformed rows with readable ids (74640, 2836652695): present, so active, with the
    # day-1 data untouched. Only last_seen moves.
    assert {"54174", "74640", "2836652695"} <= DAY2_QUARANTINED
    for product_id in DAY2_QUARANTINED:
        title, price, accounts, active, first, seen, changed, removed = after[product_id]
        assert (title, price, accounts) == before[product_id][:3]
        assert (active, first, changed, removed) == (True, day1.import_id, day1.import_id, None)
        assert seen == day2.import_id
        assert events(session_factory, product_id=product_id, import_id=day2.import_id) == []


def test_history_across_imports_and_restore(session_factory: Factory) -> None:
    first = run(session_factory, DAY1)
    second = run(session_factory, DAY2)
    day2_new = {pid for pid, p in catalog(session_factory).items() if p[4] == second.import_id}

    third = run(session_factory, DAY1)

    counts = accepted(third)
    # The 30 removed come back, day 2's 20 new go, the 64 changes are undone.
    assert (counts.added, counts.updated, counts.removed, counts.restored) == (0, 64, 20, 30)
    assert (counts.quarantined, counts.unchanged) == (0, 600 - 64 - 30)
    products = catalog(session_factory)
    assert {pid for pid, p in products.items() if not p[3]} == day2_new
    seen_and_changed = (third.import_id, third.import_id)
    assert products["108042E"][3:] == (True, first.import_id, *seen_and_changed, None)

    restored = events(session_factory, product_id="108042E")
    assert [(e.kind, e.import_id) for e in restored] == [
        (K.CREATED, first.import_id),
        (K.REMOVED, second.import_id),
        (K.RESTORED, third.import_id),
    ]
    assert restored[1].before == restored[0].after
    assert restored[1].after is None
    assert restored[2].before == restored[2].after == restored[0].after

    updated = events(session_factory, product_id="065032")
    assert [e.kind for e in updated] == [K.CREATED, K.UPDATED, K.UPDATED]
    assert updated[1].before == updated[0].after
    assert updated[2].after == updated[0].after != updated[1].after


@pytest.mark.parametrize("data", [DAY1, DAY2], ids=["day1", "day2"])
def test_repeated_import_is_idempotent(session_factory: Factory, data: bytes) -> None:
    if data is DAY2:
        run(session_factory, DAY1)
    first = run(session_factory, data)
    before = catalog(session_factory)
    event_count = table_count(session_factory, ProductEvent)

    again = run(session_factory, data)

    counts = accepted(again)
    assert (counts.added, counts.updated, counts.removed, counts.restored) == (0, 0, 0, 0)
    assert counts.unchanged == len(first.parsed.rows)
    assert counts.quarantined == len(first.parsed.quarantined_ids)
    assert table_count(session_factory, ProductEvent) == event_count
    after = catalog(session_factory)
    # Same data; only "last seen" points to the new import.
    assert {pid: p[:5] + p[6:] for pid, p in after.items()} == {
        pid: p[:5] + p[6:] for pid, p in before.items()
    }
    assert {p[5] for p in after.values() if p[3]} == {again.import_id}
    # Every attempt keeps its own row errors.
    assert len(row_errors(session_factory, again.import_id)) == first.parsed.invalid_rows


# -------------------------------------------------------------------------- row level


def test_new_product_with_an_invalid_row_is_not_created(session_factory: Factory) -> None:
    run(session_factory, csv(*base_rows()))

    result = run(session_factory, csv(*base_rows(), "NEW1,Pieza nueva,GRATIS,1"))

    counts = accepted(result)
    assert (counts.added, counts.quarantined, counts.not_created) == (0, 0, ("NEW1",))
    assert product(session_factory, "NEW1") is None
    assert feed_import(session_factory, result.import_id).details["not_created"] == ["NEW1"]
    [error] = row_errors(session_factory, result.import_id)
    assert (error.line_no, error.product_id) == (12, "NEW1")


def test_conflicting_duplicates_never_overwrite_or_create(session_factory: Factory) -> None:
    initial = run(session_factory, csv(*base_rows()))
    rows = [
        *base_rows()[1:],
        "A01,Pieza A01,11.00,1",  # existing product, two different versions
        "A01,Pieza A01,12.00,1",
        "NEW2,Pieza nueva,5.00,1",  # new product, valid once, invalid once
        "NEW2,Pieza nueva,GRATIS,1",
        "NEW3,Pieza igual,5.00,1|2",  # identical duplicate: merged, created once
        "NEW3,Pieza igual,5,2|1",
    ]

    result = run(session_factory, csv(*rows), max_invalid_ratio=0.5)

    counts = accepted(result)
    assert (counts.added, counts.quarantined, counts.not_created) == (1, 1, ("NEW2",))
    a01 = product(session_factory, "A01")
    assert a01 is not None
    assert (str(a01.price), a01.active, a01.last_changed_import_id) == (
        "10.00",
        True,
        initial.import_id,
    )
    assert product(session_factory, "NEW2") is None
    new3 = product(session_factory, "NEW3")
    assert new3 is not None and new3.accounts == [1, 2]
    assert [(e.line_no, e.product_id) for e in row_errors(session_factory, result.import_id)] == [
        (11, "A01"),
        (12, "A01"),
        (13, "NEW2"),
        (14, "NEW2"),
    ]


def test_quarantined_products_count_as_present_for_the_removal_guard(
    session_factory: Factory,
) -> None:
    run(session_factory, csv(*base_rows()))
    before = catalog(session_factory)
    # 4 of 10 products only have invalid rows (40%): none of them is removed.
    rows = [*base_rows()[:6], *(f"A{i:02},Pieza A{i:02},N/D,1" for i in range(7, 11))]

    result = run(session_factory, csv(*rows), max_invalid_ratio=0.5)

    counts = accepted(result)
    assert (counts.removed, counts.quarantined, counts.unchanged) == (0, 4, 6)
    assert result.removal is not None and result.removal.removed == frozenset()
    after = catalog(session_factory)
    assert {pid: p[:4] for pid, p in after.items()} == {pid: p[:4] for pid, p in before.items()}


def test_absent_products_are_deactivated_not_deleted(session_factory: Factory) -> None:
    first = run(session_factory, csv(*base_rows()))

    result = run(session_factory, csv(*base_rows()[2:]))  # 2 of 10: exactly the 20% limit

    counts = accepted(result)
    assert counts.removed == 2
    for product_id in ("A01", "A02"):
        removed = product(session_factory, product_id)
        assert removed is not None
        assert (removed.active, removed.removed_import_id, removed.title) == (
            False,
            result.import_id,
            f"Pieza {product_id}",
        )
        [_, event] = events(session_factory, product_id=product_id)
        assert (event.kind, event.before, event.after) == (
            K.REMOVED,
            {"title": f"Pieza {product_id}", "price": "10.00", "accounts": [1]},
            None,
        )
    assert first.import_id is not None


def test_restored_product_takes_the_new_data(session_factory: Factory) -> None:
    run(session_factory, csv(*base_rows()))
    removal = run(session_factory, csv(*base_rows()[1:]))

    result = run(session_factory, csv(*base_rows()[1:], "A01,Pieza A01 nueva,12.50,1|3"))

    counts = accepted(result)
    assert (counts.restored, counts.updated, counts.unchanged) == (1, 0, 9)
    a01 = product(session_factory, "A01")
    assert a01 is not None
    assert (a01.active, a01.removed_import_id, a01.title, str(a01.price), a01.accounts) == (
        True,
        None,
        "Pieza A01 nueva",
        "12.50",
        [1, 3],
    )
    *_, event = events(session_factory, product_id="A01")
    assert (event.kind, event.import_id) == (K.RESTORED, result.import_id)
    assert event.before == {"title": "Pieza A01", "price": "10.00", "accounts": [1]}
    assert event.after == {"title": "Pieza A01 nueva", "price": "12.50", "accounts": [1, 3]}
    assert removal.import_id is not None


def test_inactive_product_back_with_an_invalid_row_is_not_restored(
    session_factory: Factory,
) -> None:
    run(session_factory, csv(*base_rows()))
    removal = run(session_factory, csv(*base_rows()[1:]))

    result = run(session_factory, csv(*base_rows()[1:], "A01,Pieza A01,GRATIS,1"))

    counts = accepted(result)
    assert (counts.restored, counts.quarantined, counts.not_restored) == (0, 1, ("A01",))
    a01 = product(session_factory, "A01")
    assert a01 is not None
    assert (a01.active, a01.removed_import_id, a01.last_seen_import_id) == (
        False,
        removal.import_id,
        result.import_id,
    )


# ------------------------------------------------------------------------------ guards


def assert_rejected(
    factory: Factory, result: ImportResult, reason: RejectionReason, before: dict[str, Any]
) -> FeedImport:
    assert result.status is ImportStatus.REJECTED
    assert result.exit_code is ExitCode.FEED_REJECTED
    assert catalog(factory) == before  # not even last_seen moved
    assert events(factory, import_id=result.import_id) == []
    record = feed_import(factory, result.import_id)
    assert (record.status, record.rejection_reason, record.forced) == (
        ImportStatus.REJECTED,
        reason,
        False,
    )
    assert record.products_added is None and record.products_removed is None
    [alert] = [a for a in alerts(factory) if a.import_id == result.import_id]
    assert (alert.kind, alert.resolved_at, alert.details["reason"]) == (
        AlertKind.FEED_REJECTED,
        None,
        reason.value,
    )
    return record


def test_removal_guard_rejects_and_force_overrides(session_factory: Factory) -> None:
    run(session_factory, csv(*base_rows()))
    before = catalog(session_factory)
    data = csv(*base_rows()[3:])  # 3 of 10 active products: 30%

    rejected = run(session_factory, data)

    record = assert_rejected(session_factory, rejected, RejectionReason.TOO_MANY_REMOVED, before)
    assert record.rejection_detail == (
        "el feed retiraría 3 de 10 productos activos (30.0%; el máximo es 20%)"
    )
    assert (record.rows_total, record.rows_invalid) == (7, 0)
    assert record.details["removal"] == {
        "active": 10,
        "removed": 3,
        "ratio": 0.3,
        "max_ratio": 0.2,
        "sample": ["A01", "A02", "A03"],
    }

    forced = run(session_factory, data, force=True)

    counts = accepted(forced)
    assert forced.forced
    assert counts.removed == 3
    record = feed_import(session_factory, forced.import_id)
    assert (record.forced, record.details["overridden"]) == (True, ["too_many_removed"])
    assert record.details["force_requested"] is True
    [alert] = alerts(session_factory)
    assert alert.resolved_at is not None
    assert alert.details["resolved_by_import_id"] == forced.import_id


def test_removal_guard_is_measured_on_currently_active_products(
    session_factory: Factory,
) -> None:
    run(session_factory, csv(*base_rows()))
    accepted(run(session_factory, csv(*base_rows()[2:])))  # 8 active, 2 inactive
    before = catalog(session_factory)

    # 2 more go: 2 of 8 active (25%), although only 2 of the 10 known products.
    # Repeated identical rows do not dilute it either: it counts products, not rows.
    rows = base_rows()[4:]
    result = run(session_factory, csv(*rows, *rows))

    assert_rejected(session_factory, result, RejectionReason.TOO_MANY_REMOVED, before)
    assert result.removal is not None
    assert (result.removal.active, len(result.removal.removed)) == (8, 2)


def test_invalid_ratio_guard_rejects_and_force_keeps_row_validation(
    session_factory: Factory,
) -> None:
    initial = run(session_factory, csv(*base_rows()))
    before = catalog(session_factory)
    rows = [*base_rows()[1:], "A01,Pieza A01,GRATIS,1", "NEW1,Pieza nueva,abc,1"]  # 2 of 11

    rejected = run(session_factory, csv(*rows))

    record = assert_rejected(session_factory, rejected, RejectionReason.TOO_MANY_INVALID, before)
    assert record.rejection_detail == "2 de 11 filas son inválidas (18.2%; el máximo es 10%)"
    assert (record.rows_total, record.rows_invalid) == (11, 2)
    # The row errors of a rejected feed are kept: they explain the rejection.
    assert len(row_errors(session_factory, rejected.import_id)) == 2

    forced = run(session_factory, csv(*rows), force=True)

    counts = accepted(forced)
    assert feed_import(session_factory, forced.import_id).details["overridden"] == [
        "too_many_invalid"
    ]
    # --force accepts the file, not its invalid rows.
    assert (counts.quarantined, counts.not_created, counts.unchanged) == (1, ("NEW1",), 9)
    a01 = product(session_factory, "A01")
    assert a01 is not None
    assert (str(a01.price), a01.last_changed_import_id) == ("10.00", initial.import_id)
    assert product(session_factory, "NEW1") is None


def test_truncated_feed_is_rejected_unless_forced(session_factory: Factory) -> None:
    run(session_factory, csv(*base_rows()))
    before = catalog(session_factory)
    data = csv(*base_rows(), "NEW1,Pieza nueva,5.00,1", final_newline=False)

    rejected = run(session_factory, data)

    assert_rejected(session_factory, rejected, RejectionReason.TRUNCATED, before)
    forced = run(session_factory, data, force=True)
    assert accepted(forced).added == 1
    assert feed_import(session_factory, forced.import_id).details["overridden"] == ["truncated"]


STRUCTURAL = {
    "undecodable": (b"product_id,title,price,store_id\nA01,Pieza \xe9,1.00,1\n", "undecodable"),
    "nul byte": (b"product_id,title,price,store_id\nA01,Pieza\x00,1.00,1\n", "undecodable"),
    "header": (b"id,title,price,store_id\nA01,Pieza,1.00,1\n", "header_mismatch"),
    "empty": (b"", "no_rows"),
    "header only": (b"product_id,title,price,store_id\n", "no_rows"),
}


@pytest.mark.parametrize(("data", "reason"), STRUCTURAL.values(), ids=STRUCTURAL.keys())
@pytest.mark.parametrize("force", [False, True], ids=["plain", "forced"])
def test_structural_file_errors_cannot_be_forced(
    session_factory: Factory, data: bytes, reason: str, force: bool
) -> None:
    run(session_factory, csv(*base_rows()))
    before = catalog(session_factory)

    result = run(session_factory, data, force=force)

    record = assert_rejected(session_factory, result, RejectionReason(reason), before)
    assert (record.rows_total, record.rows_invalid) == (None, None)
    assert record.details["force_requested"] is force
    assert record.details["overridden"] == []
    assert row_errors(session_factory, result.import_id) == []
    [alert] = [a for a in alerts(session_factory) if a.import_id == result.import_id]
    assert alert.details["forceable"] is False


# -------------------------------------------------------------------- alerts, atomicity


def test_rejection_alerts_stay_open_until_an_import_is_accepted(
    session_factory: Factory,
) -> None:
    run(session_factory, csv(*base_rows()))
    run(session_factory, b"")
    run(session_factory, csv(*base_rows()[5:]))
    assert [(a.kind, a.resolved_at) for a in alerts(session_factory)] == [
        (AlertKind.FEED_REJECTED, None),
        (AlertKind.FEED_REJECTED, None),
    ]
    first = alerts(session_factory)[0]
    assert first.message.startswith("Feed feed.csv rechazado (no_rows): el fichero está vacío.")

    result = run(session_factory, csv(*base_rows()))

    accepted(result)
    resolved = alerts(session_factory)
    assert all(a.resolved_at is not None for a in resolved)
    assert {a.details["resolved_by_import_id"] for a in resolved} == {result.import_id}
    assert resolved[0].details["reason"] == "no_rows"  # earlier details are kept


def test_database_failure_rolls_everything_back(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    run(session_factory, csv(*base_rows()))
    run(session_factory, b"")  # an open alert the failed import must not resolve
    before = catalog(session_factory)
    event_count = table_count(session_factory, ProductEvent)

    def failing_step(session: Session, import_id: int) -> None:
        # A real database error, after products, events and row errors were flushed.
        session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(importer, "_resolve_feed_alerts", failing_step)
    rows = [*base_rows()[1:], "A02,Pieza A02,99.00,1", "NEW1,Pieza nueva,5.00,1", "X,,1.00,1"]
    result = run(session_factory, csv(*rows), max_invalid_ratio=0.5)

    assert result.status is ImportStatus.FAILED
    assert result.exit_code is ExitCode.FAILURE
    assert result.error is not None and "division by zero" in result.error
    assert catalog(session_factory) == before
    assert table_count(session_factory, ProductEvent) == event_count
    assert row_errors(session_factory, result.import_id) == []
    record = feed_import(session_factory, result.import_id)
    assert (record.status, record.rejection_reason) == (ImportStatus.FAILED, None)
    assert "division by zero" in record.details["error"]
    assert [a.resolved_at for a in alerts(session_factory)] == [None]
    with session_factory() as session:
        statuses = session.scalars(select(FeedImport.status).order_by(FeedImport.id)).all()
    assert statuses == [ImportStatus.ACCEPTED, ImportStatus.REJECTED, ImportStatus.FAILED]


# --------------------------------------------------------------------------------- CLI


@pytest.fixture
def cli_env(
    session_factory: Factory, empty_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> Factory:
    monkeypatch.setenv("CATALOG_SYNC_DATABASE_URL", empty_database_url)
    monkeypatch.setenv("CATALOG_SYNC_ACCOUNTS_FILE", str(REPO / "accounts.csv"))
    return session_factory


def test_cli_import_reports_and_exits_with_the_result(cli_env: Factory, tmp_path: Path) -> None:
    runner = CliRunner()

    day1 = runner.invoke(app, ["import", str(REPO / "data" / "feed_dia1.csv")])
    assert day1.exit_code == ExitCode.OK, day1.output
    assert "Importación #1 de feed_dia1.csv aceptada." in day1.output
    assert "600 nuevos, 0 actualizados, 0 retirados, 0 restaurados, 0 sin cambios" in day1.output

    day2 = runner.invoke(app, ["import", str(REPO / "data" / "feed_dia2.csv")])
    assert day2.exit_code == ExitCode.OK, day2.output
    assert "20 nuevos, 64 actualizados, 30 retirados, 0 restaurados, 478 sin cambios" in (
        day2.output
    )
    assert "En cuarentena: 28" in day2.output
    assert "Filas inválidas (36):" in day2.output
    assert "línea 154 [5636619217]: price 'GRATIS' no es un número" in day2.output
    assert "línea 465 [sin product_id legible]" in day2.output

    empty = tmp_path / "vacio.csv"
    empty.write_bytes(b"product_id,title,price,store_id\n")
    rejected = runner.invoke(app, ["import", str(empty), "--force"])
    assert rejected.exit_code == ExitCode.FEED_REJECTED, rejected.output
    assert "RECHAZADA" in rejected.output
    assert "--force" not in rejected.output  # forcing would not help

    truncated = tmp_path / "truncado.csv"
    truncated.write_bytes(DAY1.rstrip(b"\n"))
    rejected = runner.invoke(app, ["import", str(truncated)])
    assert rejected.exit_code == ExitCode.FEED_REJECTED, rejected.output
    assert "repite la importación con --force" in rejected.output
