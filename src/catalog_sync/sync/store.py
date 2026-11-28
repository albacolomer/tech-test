"""Database side of a sync: catalog snapshot, run and operation bookkeeping, the
listings mirror, account health and alerts. Every function works inside a
transaction the caller owns; none of them talks to Piezalia."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from catalog_sync.db.models import AccountState, Alert, FeedImport, Listing, Product, SyncRun
from catalog_sync.db.models import SyncOperation as OperationRow
from catalog_sync.enums import (
    AlertKind,
    ImportStatus,
    OperationAction,
    OperationOutcome,
    OperationStatus,
    SyncRunStatus,
)
from catalog_sync.piezalia import Listing as PortalListing
from catalog_sync.piezalia import PiezaliaError, WriteOutcome, WriteResult
from catalog_sync.planner import DesiredProduct, PlannedOperation

_OUTCOMES = {
    WriteOutcome.APPLIED: OperationOutcome.APPLIED,
    WriteOutcome.RECOVERED: OperationOutcome.RECOVERED,
    WriteOutcome.ALREADY_DELETED: OperationOutcome.ALREADY_DELETED,
}
_UNFINISHED = (OperationStatus.PENDING, OperationStatus.IN_PROGRESS)
_MIRROR_KEY = ("account_id", "listing_id")


# --------------------------------------------------------------------------- catalog


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    import_id: int  # latest accepted import: the catalog version planned against
    products: tuple[DesiredProduct, ...]  # active products only


def read_catalog(engine: Engine) -> CatalogSnapshot | None:
    """The desired state, read in one REPEATABLE READ transaction so the version and
    the products agree even if an import commits meanwhile. None: nothing imported."""
    connection = engine.connect().execution_options(isolation_level="REPEATABLE READ")
    with connection, connection.begin():
        import_id = connection.scalar(
            select(func.max(FeedImport.id)).where(FeedImport.status == ImportStatus.ACCEPTED)
        )
        if import_id is None:
            return None
        rows = connection.execute(
            select(Product.product_id, Product.title, Product.price, Product.accounts)
            .where(Product.active)
            .order_by(Product.product_id)
        ).all()
    products = tuple(
        DesiredProduct(row.product_id, row.title, row.price, frozenset(row.accounts))
        for row in rows
    )
    return CatalogSnapshot(import_id, products)


# ------------------------------------------------------------------------------ runs


def interrupt_dead_runs(session: Session) -> list[int]:
    """Runs left ``running`` by a process that died (the caller holds the sync lock,
    so none is alive). Their unfinished operations are closed, never replayed."""
    run_ids = list(
        session.scalars(select(SyncRun.id).where(SyncRun.status == SyncRunStatus.RUNNING))
    )
    if run_ids:
        session.execute(
            update(OperationRow)
            .where(OperationRow.run_id.in_(run_ids), OperationRow.status.in_(_UNFINISHED))
            .values(status=OperationStatus.INTERRUPTED, finished_at=func.now())
        )
        session.execute(
            update(SyncRun)
            .where(SyncRun.id.in_(run_ids))
            .values(
                status=SyncRunStatus.INTERRUPTED,
                finished_at=func.now(),
                error_detail="el proceso terminó sin cerrar la sincronización",
            )
        )
    return run_ids


def start_run(session: Session, *, allow_mass_delete: bool) -> int:
    run = SyncRun(status=SyncRunStatus.RUNNING, allow_mass_delete=allow_mass_delete)
    session.add(run)
    session.flush()
    return run.id


def set_run_catalog(session: Session, run_id: int, import_id: int) -> None:
    session.execute(update(SyncRun).where(SyncRun.id == run_id).values(catalog_import_id=import_id))


def finish_run(
    session: Session,
    run_id: int,
    status: SyncRunStatus,
    summary: dict[str, Any],
    error_detail: str | None = None,
) -> None:
    session.execute(
        update(SyncRun)
        .where(SyncRun.id == run_id)
        .values(status=status, finished_at=func.now(), summary=summary, error_detail=error_detail)
    )


def interrupt_run_operations(session: Session, run_id: int) -> None:
    """Close what a failing run leaves unfinished."""
    session.execute(
        update(OperationRow)
        .where(OperationRow.run_id == run_id, OperationRow.status.in_(_UNFINISHED))
        .values(status=OperationStatus.INTERRUPTED, finished_at=func.now())
    )


# ------------------------------------------------------------------------ operations


def add_operations(
    session: Session, run_id: int, operations: Sequence[PlannedOperation], *, block_deletes: bool
) -> list[int]:
    """Persist a plan before executing it. Deletes held by the cap start ``blocked``."""
    rows = [
        OperationRow(
            run_id=run_id,
            account_id=op.account_id,
            product_id=op.product_id,
            listing_id=op.listing_id,
            action=op.action,
            reason=op.reason,
            status=(
                OperationStatus.BLOCKED
                if block_deletes and op.action is OperationAction.DELETE
                else OperationStatus.PENDING
            ),
            finished_at=(
                func.now() if block_deletes and op.action is OperationAction.DELETE else None
            ),
            before=_content(op.current_title, op.current_price),
            after=_content(op.title, op.price),
        )
        for op in operations
    ]
    session.add_all(rows)
    session.flush()
    return [row.id for row in rows]


def mark_in_progress(session: Session, operation_id: int) -> None:
    """Committed before the request: a crash leaves it visibly unfinished."""
    session.execute(
        update(OperationRow)
        .where(OperationRow.id == operation_id)
        .values(status=OperationStatus.IN_PROGRESS)
    )


def record_success(
    session: Session, operation_id: int, op: PlannedOperation, result: WriteResult, run_id: int
) -> None:
    """Close the operation and apply its confirmed effect to the mirror, together."""
    listing_id = result.listing.listing_id if result.listing is not None else op.listing_id
    session.execute(
        update(OperationRow)
        .where(OperationRow.id == operation_id)
        .values(
            status=OperationStatus.SUCCEEDED,
            outcome=_OUTCOMES[result.outcome],
            listing_id=listing_id,
            attempts=result.attempts,
            finished_at=func.now(),
        )
    )
    if op.action is OperationAction.DELETE:
        assert op.listing_id is not None
        forget_listing(session, op.account_id, op.listing_id)
    elif result.listing is not None:
        mirror_listing(session, result.listing, run_id)


def record_failure(
    session: Session, operation_id: int, status: OperationStatus, error: PiezaliaError
) -> None:
    session.execute(
        update(OperationRow)
        .where(OperationRow.id == operation_id)
        .values(
            status=status,
            attempts=error.attempts,
            error_code=error.code or type(error).__name__,
            error_detail=str(error)[:2000],
            finished_at=func.now(),
        )
    )


def skip_pending(
    session: Session, run_id: int, account_id: int, code: str, detail: str
) -> list[OperationAction]:
    """The account cannot continue: its operations not yet attempted are skipped."""
    actions = session.scalars(
        update(OperationRow)
        .where(
            OperationRow.run_id == run_id,
            OperationRow.account_id == account_id,
            OperationRow.status == OperationStatus.PENDING,
        )
        .values(
            status=OperationStatus.SKIPPED,
            error_code=code,
            error_detail=detail,
            finished_at=func.now(),
        )
        .returning(OperationRow.action)
    )
    return list(actions)


# ---------------------------------------------------------------------------- mirror


def replace_mirror(
    session: Session, account_id: int, listings: Sequence[PortalListing], run_id: int
) -> None:
    """After a complete fetch: the account's mirror becomes exactly what was read."""
    session.execute(delete(Listing).where(Listing.account_id == account_id))
    for listing in listings:
        mirror_listing(session, listing, run_id)


def mirror_listing(session: Session, listing: PortalListing, run_id: int) -> None:
    values = {
        "account_id": listing.account,
        "listing_id": listing.listing_id,
        "sku": listing.sku,
        "title": listing.title,
        "price": listing.price,
        "portal_created_at": listing.created_at,
        "portal_updated_at": listing.updated_at,
        "observed_at": func.now(),
        "observed_run_id": run_id,
    }
    statement = insert(Listing).values(**values)
    session.execute(
        statement.on_conflict_do_update(
            index_elements=[Listing.account_id, Listing.listing_id],
            set_={k: statement.excluded[k] for k in values if k not in _MIRROR_KEY},
        )
    )


def forget_listing(session: Session, account_id: int, listing_id: str) -> None:
    session.execute(
        delete(Listing).where(Listing.account_id == account_id, Listing.listing_id == listing_id)
    )


# ------------------------------------------------------------------ health and alerts


def set_account_state(
    session: Session, account_id: int, *, error_code: str | None, error_detail: str | None
) -> None:
    """``error_code`` None: the account was fully synced."""
    values: dict[str, Any] = {"account_id": account_id, "last_attempt_at": func.now()}
    if error_code is None:
        values |= {"last_success_at": func.now(), "last_error_code": None}
        values |= {"last_error_detail": None, "last_error_at": None}
    else:
        values |= {"last_error_code": error_code, "last_error_detail": error_detail}
        values |= {"last_error_at": func.now()}
    statement = insert(AccountState).values(**values)
    session.execute(
        statement.on_conflict_do_update(
            index_elements=[AccountState.account_id],
            set_={**{k: statement.excluded[k] for k in values if k != "account_id"}},
        )
    )


def open_alert(
    session: Session,
    kind: AlertKind,
    account_id: int,
    run_id: int,
    message: str,
    details: dict[str, Any],
) -> None:
    """One open alert per kind and account: a repeat refreshes it instead of piling up."""
    alert = session.scalar(
        select(Alert).where(
            Alert.kind == kind, Alert.account_id == account_id, Alert.resolved_at.is_(None)
        )
    )
    if alert is None:
        session.add(
            Alert(kind=kind, account_id=account_id, run_id=run_id, message=message, details=details)
        )
        return
    first_run_id = alert.details.get("first_run_id", alert.run_id)
    alert.run_id, alert.message = run_id, message
    alert.details = {**details, "first_run_id": first_run_id}


def resolve_alerts(session: Session, kind: AlertKind, account_id: int, run_id: int) -> None:
    session.execute(
        update(Alert)
        .where(Alert.kind == kind, Alert.account_id == account_id, Alert.resolved_at.is_(None))
        .values(
            resolved_at=func.now(),
            details=Alert.details.op("||")(func.jsonb_build_object("resolved_by_run_id", run_id)),
        )
    )


def _content(title: str | None, price: Any) -> dict[str, Any] | None:
    if title is None or price is None:
        return None
    return {"title": title, "price": f"{price:.2f}"}
