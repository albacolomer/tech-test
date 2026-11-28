"""Reads everything ``status`` shows, from the database only, in one consistent
read-only snapshot. Piezalia is not called: what it shows is the listings mirror as
last read (and confirmed) by ``sync``, with the time of that reading."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import datetime

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from catalog_sync.db.models import (
    AccountState,
    Alert,
    FeedImport,
    FeedRowError,
    Listing,
    Product,
    ProductEvent,
    SyncOperation,
    SyncRun,
)
from catalog_sync.enums import AlertKind, ImportStatus
from catalog_sync.planner import publish_title
from catalog_sync.status.model import (
    AccountHealth,
    EventInfo,
    ImportInfo,
    MirrorListing,
    OperationInfo,
    ProductInfo,
    ProductStatus,
    RowErrorInfo,
    SyncInfo,
    assess_account,
)

MAX_EVENTS = 10
MAX_SUGGESTIONS = 5


def collect_status(engine: Engine, product_id: str, *, max_title_length: int) -> ProductStatus:
    connection = engine.connect().execution_options(isolation_level="REPEATABLE READ")
    with connection, Session(bind=connection) as session, session.begin():
        session.execute(select(func.set_config("transaction_read_only", "on", True)))
        return _collect(session, product_id, max_title_length)


def _collect(session: Session, product_id: str, max_title_length: int) -> ProductStatus:
    row = session.get(Product, product_id)
    product = (
        None
        if row is None
        else ProductInfo(
            title=row.title,
            price=row.price,
            accounts=tuple(row.accounts),
            active=row.active,
            first_import_id=row.first_import_id,
            last_seen_import_id=row.last_seen_import_id,
            last_changed_import_id=row.last_changed_import_id,
            removed_import_id=row.removed_import_id,
        )
    )
    latest_accepted = session.scalar(
        select(func.max(FeedImport.id)).where(FeedImport.status == ImportStatus.ACCEPTED)
    )
    latest_import = session.scalar(select(func.max(FeedImport.id)))

    row_errors = _row_errors(session, product_id)
    events, older = _events(session, product_id)
    mirror = _mirror(session, product_id)
    operations = _last_operations(session, product_id)

    wanted = set(product.accounts) if product is not None and product.active else set()
    account_ids = sorted(wanted | set(mirror) | set(operations))
    health = _health(session, account_ids)
    alerts = _open_alerts(session, account_ids)
    last_read = _last_read(session, account_ids)
    published = publish_title(product.title, max_title_length) if product else None
    views = tuple(
        assess_account(
            account_id,
            wanted=account_id in wanted,
            title=published,
            price=product.price if product else None,
            listings=mirror.get(account_id, []),
            last_operation=operations.get(account_id),
            health=health.get(account_id),
            open_alerts=alerts.get(account_id, frozenset()),
            last_read_at=last_read.get(account_id),
        )
        for account_id in account_ids
    )

    referenced = {latest_accepted, latest_import}
    referenced |= {e.import_id for e in events} | {e.import_id for e in row_errors}
    if product is not None:
        referenced |= {product.first_import_id, product.last_changed_import_id}
        referenced |= {product.last_seen_import_id, product.removed_import_id}
    last_sync = _last_sync(session)
    if last_sync is not None:
        referenced.add(last_sync.catalog_import_id)

    status = ProductStatus(
        product_id=product_id,
        product=product,
        published_title=published,
        max_title_length=max_title_length,
        imports=_imports(session, {i for i in referenced if i is not None}),
        latest_accepted_import_id=latest_accepted,
        latest_import_id=latest_import,
        row_errors=row_errors,
        events=events,
        older_events=older,
        accounts=views,
        last_sync=last_sync,
        suggestions=(),
    )
    if not status.known:
        return replace(status, suggestions=_suggestions(session, product_id))
    return status


def _row_errors(session: Session, product_id: str) -> tuple[RowErrorInfo, ...]:
    latest = session.scalar(
        select(func.max(FeedRowError.import_id)).where(FeedRowError.product_id == product_id)
    )
    if latest is None:
        return ()
    rows = session.scalars(
        select(FeedRowError)
        .where(FeedRowError.product_id == product_id, FeedRowError.import_id == latest)
        .order_by(FeedRowError.line_no)
    )
    return tuple(
        RowErrorInfo(r.import_id, r.line_no, tuple(e["message"] for e in r.errors)) for r in rows
    )


def _events(session: Session, product_id: str) -> tuple[tuple[EventInfo, ...], int]:
    total = session.scalar(
        select(func.count()).select_from(ProductEvent).where(ProductEvent.product_id == product_id)
    )
    rows = session.scalars(
        select(ProductEvent)
        .where(ProductEvent.product_id == product_id)
        .order_by(ProductEvent.id.desc())
        .limit(MAX_EVENTS)
    )
    events = tuple(EventInfo(e.import_id, e.created_at, e.kind, e.before, e.after) for e in rows)
    return events, (total or 0) - len(events)


def _mirror(session: Session, product_id: str) -> dict[int, list[MirrorListing]]:
    result: dict[int, list[MirrorListing]] = defaultdict(list)
    for r in session.scalars(select(Listing).where(Listing.sku == product_id)):
        result[r.account_id].append(
            MirrorListing(
                account_id=r.account_id,
                listing_id=r.listing_id,
                title=r.title,
                price=r.price,
                portal_created_at=r.portal_created_at,
                observed_at=r.observed_at,
                observed_run_id=r.observed_run_id,
            )
        )
    return dict(result)


def _last_operations(session: Session, product_id: str) -> dict[int, OperationInfo]:
    """The most recent operation for this product in each account."""
    latest = (
        select(func.max(SyncOperation.id))
        .where(SyncOperation.product_id == product_id)
        .group_by(SyncOperation.account_id)
    )
    rows = session.scalars(select(SyncOperation).where(SyncOperation.id.in_(latest)))
    return {
        op.account_id: OperationInfo(
            run_id=op.run_id,
            action=op.action,
            reason=op.reason,
            status=op.status,
            outcome=op.outcome,
            listing_id=op.listing_id,
            error_code=op.error_code,
            error_detail=op.error_detail,
            at=op.finished_at or op.created_at,
        )
        for op in rows
    }


def _health(session: Session, account_ids: list[int]) -> dict[int, AccountHealth]:
    rows = session.scalars(select(AccountState).where(AccountState.account_id.in_(account_ids)))
    return {
        r.account_id: AccountHealth(
            r.last_attempt_at, r.last_success_at, r.last_error_code, r.last_error_at
        )
        for r in rows
    }


def _open_alerts(session: Session, account_ids: list[int]) -> dict[int, frozenset[AlertKind]]:
    found: dict[int, set[AlertKind]] = defaultdict(set)
    query = select(Alert.account_id, Alert.kind).where(
        Alert.account_id.in_(account_ids), Alert.resolved_at.is_(None)
    )
    for account_id, kind in session.execute(query):
        found[account_id].add(kind)
    return {account_id: frozenset(kinds) for account_id, kinds in found.items()}


def _last_read(session: Session, account_ids: list[int]) -> dict[int, datetime]:
    query = (
        select(Listing.account_id, func.max(Listing.observed_at))
        .where(Listing.account_id.in_(account_ids))
        .group_by(Listing.account_id)
    )
    return dict(session.execute(query).tuples().all())


def _last_sync(session: Session) -> SyncInfo | None:
    run = session.scalar(select(SyncRun).order_by(SyncRun.id.desc()).limit(1))
    if run is None:
        return None
    return SyncInfo(run.id, run.status, run.started_at, run.finished_at, run.catalog_import_id)


def _imports(session: Session, import_ids: set[int]) -> dict[int, ImportInfo]:
    rows = session.scalars(select(FeedImport).where(FeedImport.id.in_(import_ids)))
    return {
        r.id: ImportInfo(r.id, r.received_at, r.status, r.file_name, r.rejection_reason)
        for r in rows
    }


def _suggestions(session: Session, product_id: str) -> tuple[str, ...]:
    """Ids that differ only in case or surrounding spaces (ids are case-sensitive)."""
    wanted = product_id.strip().lower()
    candidates = set(
        session.scalars(select(Product.product_id).where(func.lower(Product.product_id) == wanted))
    )
    candidates |= set(
        session.scalars(
            select(Listing.sku).where(func.lower(func.btrim(Listing.sku)) == wanted).distinct()
        )
    )
    candidates.discard(product_id)
    return tuple(sorted(c for c in candidates if c)[:MAX_SUGGESTIONS])
