"""Schema tests against a real Postgres: migrations and database-level invariants."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from alembic import command
from sqlalchemy import Engine, inspect, select, text
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session

from catalog_sync.db.base import Base
from catalog_sync.db.migrate import alembic_config
from catalog_sync.db.models import (
    Alert,
    FeedImport,
    FeedRowError,
    Listing,
    Product,
    ProductEvent,
    SyncOperation,
    SyncRun,
)
from catalog_sync.enums import (
    AlertKind,
    ImportStatus,
    OperationAction,
    OperationReason,
    OperationStatus,
    ProductEventKind,
    RejectionReason,
    SyncRunStatus,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)


def add_import(session: Session) -> FeedImport:
    feed_import = FeedImport(
        file_name="feed_dia1.csv", file_sha256="0" * 64, status=ImportStatus.ACCEPTED
    )
    session.add(feed_import)
    session.flush()
    return feed_import


def make_product(import_id: int, **overrides: Any) -> Product:
    values: dict[str, Any] = {
        "product_id": "0044000602",
        "title": "Piloto luz matrícula derecho Renault Clio I",
        "price": Decimal("6.00"),
        "accounts": [3],
        "active": True,
        "first_import_id": import_id,
        "last_seen_import_id": import_id,
        "last_changed_import_id": import_id,
    }
    values.update(overrides)
    return Product(**values)


def add_run(session: Session) -> SyncRun:
    run = SyncRun(status=SyncRunStatus.RUNNING)
    session.add(run)
    session.flush()
    return run


# ------------------------------------------------------------------------- migrations


def test_migrations_match_the_models(migrated_engine: Engine, empty_database_url: str) -> None:
    # Raises if autogenerate would produce anything: models and migrations agree.
    command.check(alembic_config(empty_database_url))


def test_downgrade_and_upgrade_round_trip(migrated_engine: Engine, empty_database_url: str) -> None:
    config = alembic_config(empty_database_url)
    expected = set(Base.metadata.tables)

    command.downgrade(config, "base")
    assert set(inspect(migrated_engine).get_table_names()) == {"alembic_version"}

    command.upgrade(config, "head")
    assert set(inspect(migrated_engine).get_table_names()) == expected | {"alembic_version"}


# ------------------------------------------------------------------------- round trip


def test_values_round_trip_with_their_types(db_session: Session) -> None:
    feed_import = add_import(db_session)
    db_session.add(make_product(feed_import.id, accounts=[1, 3], price=Decimal("99999.99")))
    db_session.add(
        FeedRowError(
            import_id=feed_import.id,
            line_no=154,
            product_id="5636619217",
            errors=[{"field": "price", "code": "invalid_format", "message": "'GRATIS'"}],
            raw_fields=["5636619217", "RETROVISOR IZQUIERDO HONDA CR-V II (RD_)", "GRATIS", "4"],
        )
    )
    db_session.flush()
    db_session.add(
        ProductEvent(
            product_id="0044000602",
            import_id=feed_import.id,
            kind=ProductEventKind.CREATED,
            after={"title": "Piloto", "price": "6.00", "accounts": [3]},
        )
    )
    run = add_run(db_session)
    db_session.add_all(
        [
            Listing(
                account_id=3,
                listing_id="L17",
                sku=None,
                title="LOTE DE TORNILLERIA VARIADA 3 (ANUNCIO MANUAL)",
                price=Decimal("9.95"),
                portal_created_at=NOW,
                portal_updated_at=NOW,
                observed_at=NOW,
                observed_run_id=run.id,
            ),
            SyncOperation(
                run_id=run.id,
                account_id=3,
                product_id="0044000602",
                action=OperationAction.CREATE,
                reason=OperationReason.MISSING,
                status=OperationStatus.PENDING,
                after={"title": "Piloto", "price": "6.00"},
            ),
            Alert(kind=AlertKind.ACCOUNT_UNAVAILABLE, account_id=4, message="token caducado"),
        ]
    )
    db_session.commit()
    db_session.expire_all()

    product = db_session.get_one(Product, "0044000602")
    assert product.price == Decimal("99999.99")
    assert product.accounts == [1, 3]
    assert product.created_at.tzinfo is not None
    row_error = db_session.scalars(select(FeedRowError)).one()
    assert row_error.errors[0]["code"] == "invalid_format"
    listing = db_session.get_one(Listing, (3, "L17"))
    assert listing.sku is None
    assert listing.price == Decimal("9.95")
    operation = db_session.scalars(select(SyncOperation)).one()
    assert operation.status is OperationStatus.PENDING
    assert operation.attempts == 0
    alert = db_session.scalars(select(Alert)).one()
    assert alert.details == {}
    assert alert.resolved_at is None
    assert db_session.get_one(SyncRun, run.id).summary == {}


def test_price_above_the_portal_maximum_does_not_fit(db_session: Session) -> None:
    feed_import = add_import(db_session)
    db_session.add(make_product(feed_import.id, price=Decimal("100000.00")))

    with pytest.raises(DataError, match="numeric field overflow"):
        db_session.flush()


# ------------------------------------------------------------------------- invariants

Factory = Callable[[Session, int], object]

INVALID_ROWS: dict[str, Factory] = {
    "price zero": lambda s, i: make_product(i, price=Decimal("0.00")),
    "no accounts": lambda s, i: make_product(i, accounts=[]),
    "untrimmed product_id": lambda s, i: make_product(i, product_id="  OP971D "),
    "empty product_id": lambda s, i: make_product(i, product_id=""),
    "blank title": lambda s, i: make_product(i, title="   "),
    "inactive without removal import": lambda s, i: make_product(i, active=False),
    "active with removal import": lambda s, i: make_product(i, removed_import_id=i),
    "rejected import without reason": lambda s, i: FeedImport(
        file_name="f.csv", file_sha256="1" * 64, status=ImportStatus.REJECTED
    ),
    "accepted import with reason": lambda s, i: FeedImport(
        file_name="f.csv",
        file_sha256="1" * 64,
        status=ImportStatus.ACCEPTED,
        rejection_reason=RejectionReason.TRUNCATED,
    ),
    "running sync with finish time": lambda s, i: SyncRun(
        status=SyncRunStatus.RUNNING, finished_at=NOW
    ),
    "finished sync without finish time": lambda s, i: SyncRun(status=SyncRunStatus.SUCCEEDED),
    "update without listing_id": lambda s, i: SyncOperation(
        run_id=add_run(s).id,
        account_id=1,
        product_id="0044000602",
        action=OperationAction.UPDATE,
        reason=OperationReason.OUTDATED,
        status=OperationStatus.PENDING,
    ),
}


@pytest.mark.parametrize("factory", INVALID_ROWS.values(), ids=INVALID_ROWS.keys())
def test_database_rejects_invalid_rows(db_session: Session, factory: Factory) -> None:
    feed_import = add_import(db_session)
    db_session.add(factory(db_session, feed_import.id))

    with pytest.raises(IntegrityError, match="violates check constraint"):
        db_session.flush()


def test_enum_columns_reject_unknown_values(db_session: Session) -> None:
    # Raw SQL bypasses SQLAlchemy's own validation: the CHECK constraint is the guard.
    with pytest.raises(IntegrityError, match="ck_feed_imports_status"):
        db_session.execute(
            text(
                "INSERT INTO feed_imports (file_name, file_sha256, status) "
                "VALUES ('f.csv', :sha, 'bogus')"
            ),
            {"sha": "2" * 64},
        )
