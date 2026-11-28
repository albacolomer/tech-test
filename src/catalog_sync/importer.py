"""``import``: turns a feed file into the desired catalog state.

Every attempt leaves a :class:`~catalog_sync.db.models.FeedImport` row:

- ``accepted``: the catalog now matches the feed, applied in one transaction.
- ``rejected``: a file-level guard tripped; only the attempt, its row errors and an
  alert are written, never a product.
- ``failed``: the transaction failed and was rolled back; the attempt is recorded
  afterwards in a transaction of its own (best effort: the database may be down).

Row-level rules are the parser's; ``--force`` never relaxes them. Products whose rows
are invalid but whose ``product_id`` is readable are *quarantined*: still present in the
feed, so never deactivated, and they keep their last valid data. Absent products are
deactivated, not deleted, and come back when they reappear.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from catalog_sync.db.models import Alert, FeedImport, FeedRowError, Product, ProductEvent
from catalog_sync.enums import AlertKind, ImportStatus, ProductEventKind, RejectionReason
from catalog_sync.exit_codes import ExitCode
from catalog_sync.feed import FeedRow, ParsedFeed, parse_feed
from catalog_sync.feed.result import NON_FORCEABLE

log = logging.getLogger(__name__)

# Serialises imports: each one measures removals against the catalog the previous
# one left. Arbitrary, but unique among the application's advisory locks.
IMPORT_LOCK_KEY = 7_120_001

REMOVED_SAMPLE_SIZE = 20  # removed ids kept in the details of a rejected import


# ------------------------------------------------------------------------ guard decision


@dataclass(frozen=True, slots=True)
class RemovalCheck:
    """The removal guard: active products the feed would deactivate."""

    active: int
    removed: frozenset[str]
    max_ratio: float

    @property
    def ratio(self) -> float:
        return len(self.removed) / self.active if self.active else 0.0

    @property
    def exceeded(self) -> bool:
        return self.ratio > self.max_ratio

    @property
    def message(self) -> str:
        return (
            f"el feed retiraría {len(self.removed)} de {self.active} productos activos "
            f"({self.ratio:.1%}; el máximo es {self.max_ratio:.0%})"
        )


@dataclass(frozen=True, slots=True)
class GuardDecision:
    accepted: bool
    # First tripped guard that stands: the rejection reason. None when accepted.
    reason: RejectionReason | None
    # Guards that tripped but were overridden by --force.
    overridden: tuple[RejectionReason, ...]
    # Message of every guard that tripped, overridden or not.
    messages: tuple[str, ...]


def decide(parsed: ParsedFeed, removal: RemovalCheck | None, *, force: bool) -> GuardDecision:
    """Apply the file-level guards. ``removal`` is None when the file is unusable.

    ``--force`` overrides truncation, the invalid-row ratio and the removal guard, never
    an undecodable file, a wrong header or a feed without rows.
    """
    tripped = [(issue.code, issue.message, issue.forceable) for issue in parsed.file_issues]
    if removal is not None and removal.exceeded:
        tripped.append((RejectionReason.TOO_MANY_REMOVED, removal.message, True))
    messages = tuple(message for _, message, _ in tripped)

    standing = [code for code, _, forceable in tripped if not (force and forceable)]
    if standing:
        # Unforceable problems first: they are why --force would not help.
        unforceable = [code for code, _, forceable in tripped if not forceable]
        return GuardDecision(False, (unforceable or standing)[0], (), messages)
    return GuardDecision(True, None, tuple(code for code, _, _ in tripped), messages)


# ------------------------------------------------------------------------------- result


@dataclass(frozen=True, slots=True)
class ImportCounts:
    added: int = 0
    updated: int = 0
    removed: int = 0
    restored: int = 0
    quarantined: int = 0  # existing products whose rows were invalid: data kept
    unchanged: int = 0
    not_created: tuple[str, ...] = ()  # new products whose rows were invalid
    not_restored: tuple[str, ...] = ()  # inactive products back only with invalid rows


@dataclass(frozen=True, slots=True)
class ImportResult:
    status: ImportStatus
    import_id: int | None  # None only if even the failure could not be recorded
    parsed: ParsedFeed
    decision: GuardDecision | None = None  # None when the import failed
    removal: RemovalCheck | None = None
    counts: ImportCounts | None = None  # only for accepted imports
    error: str | None = None  # only for failed imports

    @property
    def forced(self) -> bool:
        return self.decision is not None and bool(self.decision.overridden)

    @property
    def exit_code(self) -> ExitCode:
        if self.status is ImportStatus.ACCEPTED:
            return ExitCode.OK
        if self.status is ImportStatus.REJECTED:
            return ExitCode.FEED_REJECTED
        return ExitCode.FAILURE


# ------------------------------------------------------------------------------ service


def import_feed(
    session_factory: sessionmaker[Session],
    data: bytes,
    *,
    file_name: str,
    known_accounts: Collection[int],
    max_invalid_ratio: float,
    max_removed_ratio: float,
    force: bool = False,
) -> ImportResult:
    """Parse ``data`` and, if the guards allow it, make the catalog match it."""
    file_sha256 = hashlib.sha256(data).hexdigest()
    parsed = parse_feed(data, known_accounts=known_accounts, max_invalid_ratio=max_invalid_ratio)
    try:
        with session_factory.begin() as session:
            return _run(
                session,
                parsed,
                file_name=file_name,
                file_sha256=file_sha256,
                max_removed_ratio=max_removed_ratio,
                force=force,
            )
    except Exception as exc:  # recorded and reported, never half-applied
        log.exception("import of %s failed; the catalog was not changed", file_name)
        error = f"{type(exc).__name__}: {exc}".strip()
        import_id = _record_failure(session_factory, parsed, file_name, file_sha256, force, error)
        return ImportResult(ImportStatus.FAILED, import_id, parsed, error=error)


def _run(
    session: Session,
    parsed: ParsedFeed,
    *,
    file_name: str,
    file_sha256: str,
    max_removed_ratio: float,
    force: bool,
) -> ImportResult:
    session.execute(select(func.pg_advisory_xact_lock(IMPORT_LOCK_KEY)))
    usable = all(issue.forceable for issue in parsed.file_issues)

    products: dict[str, Product] = {}
    removal = None
    if usable:
        products = {p.product_id: p for p in session.scalars(select(Product))}
        present = parsed.present_ids
        active = [pid for pid, p in products.items() if p.active]
        removed = frozenset(pid for pid in active if pid not in present)
        removal = RemovalCheck(len(active), removed, max_removed_ratio)
    decision = decide(parsed, removal, force=force)

    feed_import = FeedImport(
        file_name=file_name,
        file_sha256=file_sha256,
        status=ImportStatus.ACCEPTED if decision.accepted else ImportStatus.REJECTED,
        forced=bool(decision.overridden),
        rejection_reason=decision.reason,
        rejection_detail=None if decision.accepted else "; ".join(decision.messages),
        rows_total=parsed.data_rows if usable else None,
        rows_invalid=parsed.invalid_rows if usable else None,
        details=_details(parsed, decision, removal, force=force),
    )
    session.add(feed_import)
    session.flush()
    if usable:
        session.add_all(_row_errors(feed_import.id, parsed))

    if decision.reason is not None:
        session.add(_rejection_alert(feed_import, decision.reason, decision.messages))
        log.warning(
            "feed %s rejected (%s): %s", file_name, decision.reason, "; ".join(decision.messages)
        )
        return ImportResult(ImportStatus.REJECTED, feed_import.id, parsed, decision, removal)

    counts = _apply(session, feed_import.id, parsed, products)
    feed_import.products_added = counts.added
    feed_import.products_updated = counts.updated
    feed_import.products_removed = counts.removed
    feed_import.products_restored = counts.restored
    feed_import.products_quarantined = counts.quarantined
    feed_import.details = {
        **feed_import.details,
        "unchanged": counts.unchanged,
        "not_created": list(counts.not_created),
        "not_restored": list(counts.not_restored),
    }
    _resolve_feed_alerts(session, feed_import.id)
    log.info("feed %s accepted as import %d: %s", file_name, feed_import.id, counts)
    return ImportResult(ImportStatus.ACCEPTED, feed_import.id, parsed, decision, removal, counts)


def _apply(
    session: Session, import_id: int, parsed: ParsedFeed, products: dict[str, Product]
) -> ImportCounts:
    """Make the catalog match the feed. Quarantined products are left untouched."""
    added = updated = restored = unchanged = 0
    events: list[ProductEvent] = []

    def event(product_id: str, kind: ProductEventKind, before: Any, after: Any) -> None:
        events.append(
            ProductEvent(
                product_id=product_id, import_id=import_id, kind=kind, before=before, after=after
            )
        )

    for row in parsed.rows:
        product = products.get(row.product_id)
        if product is None:
            session.add(
                Product(
                    product_id=row.product_id,
                    title=row.title,
                    price=row.price,
                    accounts=list(row.accounts),
                    active=True,
                    first_import_id=import_id,
                    last_seen_import_id=import_id,
                    last_changed_import_id=import_id,
                )
            )
            event(row.product_id, ProductEventKind.CREATED, None, _row_snapshot(row))
            added += 1
            continue

        product.last_seen_import_id = import_id
        before = _snapshot(product)
        if product.active and before == _row_snapshot(row):
            unchanged += 1
            continue
        kind = ProductEventKind.UPDATED if product.active else ProductEventKind.RESTORED
        product.title, product.price, product.accounts = row.title, row.price, list(row.accounts)
        product.active, product.removed_import_id = True, None
        product.last_changed_import_id = import_id
        event(row.product_id, kind, before, _row_snapshot(row))
        if kind is ProductEventKind.UPDATED:
            updated += 1
        else:
            restored += 1

    quarantined, not_restored = 0, []
    for product_id in sorted(parsed.quarantined_ids):
        product = products.get(product_id)
        if product is None:
            continue  # reported as not_created below
        product.last_seen_import_id = import_id
        quarantined += 1
        if not product.active:
            not_restored.append(product_id)  # restoring would publish stale data

    removed = 0
    present = parsed.present_ids
    for product_id, product in products.items():
        if product.active and product_id not in present:
            product.active, product.removed_import_id = False, import_id
            product.last_changed_import_id = import_id
            event(product_id, ProductEventKind.REMOVED, _snapshot(product), None)
            removed += 1

    session.flush()  # products first: events reference them
    session.add_all(events)
    session.flush()
    return ImportCounts(
        added=added,
        updated=updated,
        removed=removed,
        restored=restored,
        quarantined=quarantined,
        unchanged=unchanged,
        not_created=tuple(sorted(parsed.quarantined_ids - products.keys())),
        not_restored=tuple(not_restored),
    )


def _resolve_feed_alerts(session: Session, import_id: int) -> None:
    """An accepted import closes the alerts of the feeds rejected before it."""
    session.execute(
        update(Alert)
        .where(Alert.kind == AlertKind.FEED_REJECTED, Alert.resolved_at.is_(None))
        .values(
            resolved_at=func.now(),
            details=Alert.details.op("||")(
                func.jsonb_build_object("resolved_by_import_id", import_id)
            ),
        )
    )


def _record_failure(
    session_factory: sessionmaker[Session],
    parsed: ParsedFeed,
    file_name: str,
    file_sha256: str,
    force: bool,
    error: str,
) -> int | None:
    usable = all(issue.forceable for issue in parsed.file_issues)
    try:
        with session_factory.begin() as session:
            feed_import = FeedImport(
                file_name=file_name,
                file_sha256=file_sha256,
                status=ImportStatus.FAILED,
                rows_total=parsed.data_rows if usable else None,
                rows_invalid=parsed.invalid_rows if usable else None,
                details={"force_requested": force, "error": error},
            )
            session.add(feed_import)
            session.flush()
            return feed_import.id
    except Exception:
        log.exception("could not record the failed import of %s", file_name)
        return None


# ------------------------------------------------------------------------------ helpers


def _snapshot(product: Product) -> dict[str, Any]:
    return _content(product.title, product.price, product.accounts)


def _row_snapshot(row: FeedRow) -> dict[str, Any]:
    return _content(row.title, row.price, row.accounts)


def _content(title: str, price: Decimal, accounts: Sequence[int]) -> dict[str, Any]:
    """What an event records, and what decides whether a product changed."""
    return {"title": title, "price": f"{price:.2f}", "accounts": list(accounts)}


def _row_errors(import_id: int, parsed: ParsedFeed) -> list[FeedRowError]:
    return [
        FeedRowError(
            import_id=import_id,
            line_no=error.line_no,
            product_id=error.product_id,
            errors=[
                {"field": e.field, "code": e.code.value, "message": e.message} for e in error.errors
            ],
            raw_fields=list(error.raw_fields),
        )
        for error in parsed.row_errors
    ]


def _details(
    parsed: ParsedFeed, decision: GuardDecision, removal: RemovalCheck | None, *, force: bool
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "force_requested": force,
        "overridden": [code.value for code in decision.overridden],
        "file_issues": [
            {
                "code": issue.code.value,
                "message": issue.message,
                "line_no": issue.line_no,
                "forceable": issue.forceable,
            }
            for issue in parsed.file_issues
        ],
        "warnings": [
            {
                "code": warning.code.value,
                "message": warning.message,
                "line_nos": list(warning.line_nos),
                "product_id": warning.product_id,
            }
            for warning in parsed.warnings
        ],
        "blank_lines": parsed.blank_lines,
        "valid_products": len(parsed.rows),
    }
    if removal is not None:
        details["removal"] = {
            "active": removal.active,
            "removed": len(removal.removed),
            "ratio": round(removal.ratio, 4),
            "max_ratio": removal.max_ratio,
        }
        if not decision.accepted:
            details["removal"]["sample"] = sorted(removal.removed)[:REMOVED_SAMPLE_SIZE]
    return details


def _rejection_alert(
    feed_import: FeedImport, reason: RejectionReason, messages: Sequence[str]
) -> Alert:
    return Alert(
        kind=AlertKind.FEED_REJECTED,
        import_id=feed_import.id,
        message=(
            f"Feed {feed_import.file_name} rechazado ({reason.value}): "
            f"{'; '.join(messages)}. El catálogo no ha cambiado."
        ),
        details={
            "reason": reason.value,
            "messages": list(messages),
            "forceable": reason not in NON_FORCEABLE,
        },
    )
