"""``sync``: makes every Piezalia account match the catalog.

1. Take the sync advisory lock; if another sync holds it, do nothing (exit 0).
2. Close runs a dead process left ``running``. Their operations are never replayed:
   recovery is this run's fresh fetch and plan.
3. Read the catalog (active products and its version) in one consistent snapshot.
4. Fetch every account completely. Any failure (expired token, a page that keeps
   failing) skips that account: no plan is made on partial data.
5. Plan (pure), apply the per-account deletion cap, and persist the whole plan.
6. Execute per account, deletes, then updates, then creates. Each result and its
   confirmed effect on the listings mirror are committed together. An account that
   becomes unavailable stops; the others carry on.
7. After ambiguous writes, re-read that account so the mirror shows what is there.
8. Record account health, open or resolve alerts, and close the run.

``--dry-run`` does steps 3-5 without the lock and writes nothing anywhere.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from catalog_sync.db.session import create_session_factory
from catalog_sync.enums import AlertKind, OperationAction, OperationStatus, SyncRunStatus
from catalog_sync.exit_codes import ExitCode
from catalog_sync.piezalia import (
    AccountUnavailableError,
    AmbiguousWriteError,
    Listing,
    ListingNotFoundError,
    PiezaliaClient,
    PiezaliaError,
    RetriesExhaustedError,
    WriteOutcome,
    WriteResult,
)
from catalog_sync.planner import AccountPlan, DesiredProduct, PlannedOperation, plan_sync
from catalog_sync.sync import store
from catalog_sync.sync.guard import DeleteGuard, check_deletes

log = logging.getLogger(__name__)

# Distinct from the import lock: an import may run during a sync (the sync planned
# against a snapshot, and the next sync picks the new catalog up).
SYNC_LOCK_KEY = 7_120_002
# Writes of one account in a row that the portal did not answer (retries exhausted,
# or outcome left ambiguous): the portal is down for that account, so the rest of its
# operations are skipped instead of each one waiting through its own retries.
MAX_CONSECUTIVE_TRANSIENT_FAILURES = 3


@dataclass
class _UnansweredStreak:
    """Per-account count of consecutive unanswered writes. A new one starts for each
    account. Only a successful write resets it; a rejection that is an answer (422,
    404) leaves it as it is. Permanent errors (401) do not use it: they stop the
    account at once."""

    limit: int = MAX_CONSECUTIVE_TRANSIENT_FAILURES
    count: int = 0

    def succeeded(self) -> None:
        self.count = 0

    def unanswered(self) -> bool:
        """Count one more; True when the account must stop."""
        self.count += 1
        return self.count >= self.limit


@dataclass(frozen=True, slots=True)
class SyncOptions:
    dry_run: bool = False
    allow_mass_delete: bool = False
    max_title_length: int = 80
    delete_free_allowance: int = 10
    delete_max_ratio: float = 0.50


class AccountOutcome(StrEnum):
    SYNCED = "synced"  # fetched, and every allowed operation done (or, dry run: planned)
    INCOMPLETE = "incomplete"  # fetched, but some operations failed, uncertain or skipped
    UNAVAILABLE = "unavailable"  # token expired/invalid, unknown account: needs a person
    FETCH_FAILED = "fetch_failed"  # listings could not be read completely: not planned


@dataclass
class AccountReport:
    account_id: int
    outcome: AccountOutcome = AccountOutcome.SYNCED
    error_code: str | None = None
    error_detail: str | None = None
    plan: AccountPlan | None = None
    guard: DeleteGuard | None = None
    # Final status of each operation, by action.
    results: Counter[tuple[OperationAction, OperationStatus]] = field(default_factory=Counter)
    recovered: int = 0  # creates found after a lost response
    already_deleted: int = 0

    @property
    def deletes_blocked(self) -> bool:
        return self.guard is not None and self.guard.blocked

    def count(self, action: OperationAction, status: OperationStatus) -> int:
        return self.results[(action, status)]

    def summary(self) -> dict[str, Any]:
        data: dict[str, Any] = {"outcome": self.outcome.value, "error_code": self.error_code}
        if self.plan is not None:
            data |= {
                "managed": self.plan.managed_listings,
                "manual": len(self.plan.manual_listings),
                "unchanged": len(self.plan.unchanged),
                "planned": {
                    "create": self.plan.creates,
                    "update": self.plan.updates,
                    "delete": self.plan.deletes,
                },
                "results": {
                    f"{action.value}:{status.value}": n
                    for (action, status), n in sorted(self.results.items())
                },
                "recovered": self.recovered,
                "already_deleted": self.already_deleted,
            }
        if self.guard is not None and self.guard.exceeded:
            data["delete_guard"] = {
                "deletes": self.guard.deletes,
                "managed": self.guard.managed,
                "blocked": self.guard.blocked,
                "overridden": self.guard.allow_mass_delete,
            }
        return data


@dataclass(frozen=True)
class SyncResult:
    dry_run: bool
    locked_out: bool = False  # another sync was running: nothing done
    run_id: int | None = None
    status: SyncRunStatus | None = None
    catalog_import_id: int | None = None
    accounts: tuple[AccountReport, ...] = ()
    # Accounts some product wants that are not in accounts.csv.
    unplanned_accounts: frozenset[int] = frozenset()
    interrupted_runs: tuple[int, ...] = ()
    error: str | None = None  # the run could not be carried out

    @property
    def deletes_blocked(self) -> bool:
        return any(report.deletes_blocked for report in self.accounts)

    @property
    def complete(self) -> bool:
        return not self.unplanned_accounts and all(
            report.outcome is AccountOutcome.SYNCED for report in self.accounts
        )

    @property
    def exit_code(self) -> ExitCode:
        # The most actionable problem wins: a failure, then blocked deletions (a person
        # must decide), then incomplete accounts (the next run retries them).
        if self.locked_out:
            return ExitCode.OK
        if self.error is not None:
            return ExitCode.FAILURE
        if self.deletes_blocked:
            return ExitCode.DELETES_BLOCKED
        if not self.complete:
            return ExitCode.SYNC_INCOMPLETE
        return ExitCode.OK


def run_sync(
    engine: Engine, client: PiezaliaClient, account_ids: Sequence[int], options: SyncOptions
) -> SyncResult:
    """Sync (or with ``options.dry_run``, plan) every account in ``account_ids``."""
    if options.dry_run:
        return _Sync(engine, client, account_ids, options).dry_run()
    with sync_lock(engine) as acquired:
        if not acquired:
            log.info("another sync is running; nothing to do")
            return SyncResult(dry_run=False, locked_out=True)
        return _Sync(engine, client, account_ids, options).run()


@contextmanager
def sync_lock(engine: Engine) -> Iterator[bool]:
    """Session-level advisory lock on a connection of its own, held for the whole run.
    Released explicitly; if the process dies, Postgres drops it with the connection."""
    connection = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        acquired = bool(connection.scalar(select(func.pg_try_advisory_lock(SYNC_LOCK_KEY))))
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    connection.scalar(select(func.pg_advisory_unlock(SYNC_LOCK_KEY)))
                except Exception:
                    connection.invalidate()  # closing the connection releases the lock
                    raise
    finally:
        connection.close()


class _Sync:
    def __init__(
        self,
        engine: Engine,
        client: PiezaliaClient,
        account_ids: Sequence[int],
        options: SyncOptions,
    ) -> None:
        self.engine = engine
        self.sessions: sessionmaker[Session] = create_session_factory(engine)
        self.client = client
        self.account_ids = sorted(set(account_ids))
        self.options = options

    # --------------------------------------------------------------------- entry points

    def dry_run(self) -> SyncResult:
        snapshot = store.read_catalog(self.engine)
        if snapshot is None:
            return SyncResult(dry_run=True, error=_NO_CATALOG)
        fetched, reports = self._fetch(run_id=None)
        unplanned = self._plan(snapshot.products, fetched, reports)
        return SyncResult(
            dry_run=True,
            catalog_import_id=snapshot.import_id,
            accounts=tuple(reports.values()),
            unplanned_accounts=unplanned,
        )

    def run(self) -> SyncResult:
        with self.sessions.begin() as session:
            interrupted = store.interrupt_dead_runs(session)
            run_id = store.start_run(session, allow_mass_delete=self.options.allow_mass_delete)
        if interrupted:
            log.warning("runs %s had been interrupted; starting afresh", interrupted)
        try:
            return self._run(run_id, tuple(interrupted))
        except Exception as exc:
            log.exception("sync run %d failed", run_id)
            error = f"{type(exc).__name__}: {exc}"
            with self.sessions.begin() as session:
                store.interrupt_run_operations(session, run_id)
                store.finish_run(session, run_id, SyncRunStatus.FAILED, {}, error[:2000])
            return SyncResult(
                dry_run=False,
                run_id=run_id,
                status=SyncRunStatus.FAILED,
                interrupted_runs=tuple(interrupted),
                error=error,
            )

    # ------------------------------------------------------------------------- the run

    def _run(self, run_id: int, interrupted: tuple[int, ...]) -> SyncResult:
        snapshot = store.read_catalog(self.engine)
        if snapshot is None:
            with self.sessions.begin() as session:
                store.finish_run(session, run_id, SyncRunStatus.FAILED, {}, _NO_CATALOG)
            return SyncResult(
                dry_run=False,
                run_id=run_id,
                status=SyncRunStatus.FAILED,
                interrupted_runs=interrupted,
                error=_NO_CATALOG,
            )
        with self.sessions.begin() as session:
            store.set_run_catalog(session, run_id, snapshot.import_id)

        fetched, reports = self._fetch(run_id)
        unplanned = self._plan(snapshot.products, fetched, reports)
        operation_ids = self._persist_plan(run_id, reports)
        for account_id, listings in fetched.items():
            known = frozenset(listing.listing_id for listing in listings)
            self._execute(run_id, reports[account_id], operation_ids[account_id], known)
        self._record_health(run_id, reports)

        result = SyncResult(
            dry_run=False,
            run_id=run_id,
            catalog_import_id=snapshot.import_id,
            accounts=tuple(reports.values()),
            unplanned_accounts=unplanned,
            interrupted_runs=interrupted,
        )
        status = (
            SyncRunStatus.SUCCEEDED
            if result.complete and not result.deletes_blocked
            else SyncRunStatus.PARTIAL
        )
        summary = {
            "catalog_import_id": snapshot.import_id,
            "accounts": {str(r.account_id): r.summary() for r in reports.values()},
            "unplanned_accounts": sorted(unplanned),
            "interrupted_runs": list(interrupted),
        }
        with self.sessions.begin() as session:
            store.finish_run(session, run_id, status, summary)
        log.info("sync run %d finished: %s", run_id, status)
        return replace(result, status=status)

    def _fetch(
        self, run_id: int | None
    ) -> tuple[dict[int, list[Listing]], dict[int, AccountReport]]:
        """Read every account completely. ``run_id`` None (dry run): no mirror writes."""
        fetched: dict[int, list[Listing]] = {}
        reports: dict[int, AccountReport] = {}
        for account_id in self.account_ids:
            report = reports[account_id] = AccountReport(account_id)
            try:
                listings = self.client.list_listings(account_id)
            except AccountUnavailableError as exc:
                self._fail_account(report, AccountOutcome.UNAVAILABLE, exc)
                continue
            except PiezaliaError as exc:
                self._fail_account(report, AccountOutcome.FETCH_FAILED, exc)
                continue
            fetched[account_id] = listings
            log.info("account %d: %d listings fetched", account_id, len(listings))
            if run_id is not None:
                with self.sessions.begin() as session:
                    store.replace_mirror(session, account_id, listings, run_id)
        return fetched, reports

    def _plan(
        self,
        products: Sequence[DesiredProduct],
        fetched: dict[int, list[Listing]],
        reports: dict[int, AccountReport],
    ) -> frozenset[int]:
        plan = plan_sync(products, fetched, max_title_length=self.options.max_title_length)
        for account_id, account_plan in plan.accounts.items():
            report = reports[account_id]
            report.plan = account_plan
            report.guard = check_deletes(
                account_plan.deletes,
                account_plan.managed_listings,
                free_allowance=self.options.delete_free_allowance,
                max_ratio=self.options.delete_max_ratio,
                allow_mass_delete=self.options.allow_mass_delete,
            )
            if report.deletes_blocked:
                for _ in range(account_plan.deletes):
                    report.results[(OperationAction.DELETE, OperationStatus.BLOCKED)] += 1
        # Accounts that are configured but were not fetched are reported per account.
        return frozenset(plan.unplanned_accounts - set(self.account_ids))

    def _persist_plan(self, run_id: int, reports: dict[int, AccountReport]) -> dict[int, list[int]]:
        operation_ids: dict[int, list[int]] = {}
        with self.sessions.begin() as session:
            for report in reports.values():
                if report.plan is None:
                    continue
                operation_ids[report.account_id] = store.add_operations(
                    session, run_id, report.plan.operations, block_deletes=report.deletes_blocked
                )
                if report.deletes_blocked:
                    assert report.guard is not None
                    store.open_alert(
                        session,
                        AlertKind.DELETES_BLOCKED,
                        report.account_id,
                        run_id,
                        f"Cuenta {report.account_id}: retiradas bloqueadas, "
                        f"{report.guard.message}. Revisa el catálogo o repite con "
                        "--allow-mass-delete.",
                        {"deletes": report.guard.deletes, "managed": report.guard.managed},
                    )
                else:
                    store.resolve_alerts(
                        session, AlertKind.DELETES_BLOCKED, report.account_id, run_id
                    )
        return operation_ids

    def _execute(
        self, run_id: int, report: AccountReport, operation_ids: list[int], known: frozenset[str]
    ) -> None:
        assert report.plan is not None
        account_id = report.account_id
        streak = _UnansweredStreak()
        for op, operation_id in zip(report.plan.operations, operation_ids, strict=True):
            if op.action is OperationAction.DELETE and report.deletes_blocked:
                continue
            with self.sessions.begin() as session:
                store.mark_in_progress(session, operation_id)
            try:
                result = self._write(op, known)
            except AccountUnavailableError as exc:
                self._finish_failed(report, op, operation_id, OperationStatus.FAILED, exc)
                self._fail_account(report, AccountOutcome.UNAVAILABLE, exc)
                self._skip_rest(run_id, report, exc.code or "account_unavailable", str(exc))
                return
            except (AmbiguousWriteError, RetriesExhaustedError) as exc:
                status = (
                    OperationStatus.UNCERTAIN
                    if isinstance(exc, AmbiguousWriteError)
                    else OperationStatus.FAILED
                )
                self._finish_failed(report, op, operation_id, status, exc)
                if streak.unanswered():
                    detail = f"{streak.count} escrituras seguidas sin respuesta: {exc}"
                    self._skip_rest(run_id, report, "portal_unavailable", detail)
                    break
            except ListingNotFoundError as exc:  # PUT: gone meanwhile; next run re-plans
                self._finish_failed(report, op, operation_id, OperationStatus.FAILED, exc)
                with self.sessions.begin() as session:
                    store.forget_listing(session, account_id, op.listing_id or "")
            except PiezaliaError as exc:  # 422, or an answer the API does not describe
                # A write answered 2xx with a body we cannot read may have been applied.
                status = OperationStatus.UNCERTAIN if exc.status is None else OperationStatus.FAILED
                self._finish_failed(report, op, operation_id, status, exc)
            else:
                with self.sessions.begin() as session:
                    store.record_success(session, operation_id, op, result, run_id)
                report.results[(op.action, OperationStatus.SUCCEEDED)] += 1
                report.recovered += result.outcome is WriteOutcome.RECOVERED
                report.already_deleted += result.outcome is WriteOutcome.ALREADY_DELETED
                streak.succeeded()

        if any(status is OperationStatus.UNCERTAIN for _, status in report.results):
            self._refresh_mirror(run_id, account_id)

    def _write(self, op: PlannedOperation, known: frozenset[str]) -> WriteResult:
        if op.action is OperationAction.DELETE:
            assert op.listing_id is not None
            return self.client.delete_listing(op.account_id, op.listing_id)
        assert op.title is not None and op.price is not None
        if op.action is OperationAction.UPDATE:
            assert op.listing_id is not None
            return self.client.update_listing(
                op.account_id, op.listing_id, title=op.title, price=op.price
            )
        return self.client.create_listing(
            op.account_id,
            sku=op.product_id,
            title=op.title,
            price=op.price,
            known_listing_ids=known,
        )

    def _refresh_mirror(self, run_id: int, account_id: int) -> None:
        """Some write's outcome is unknown: read what is really there for the mirror.
        The operations stay ``uncertain``; the next run plans from the portal anyway."""
        try:
            listings = self.client.list_listings(account_id)
        except PiezaliaError:
            log.warning("account %d: could not re-read it after uncertain writes", account_id)
            return
        with self.sessions.begin() as session:
            store.replace_mirror(session, account_id, listings, run_id)

    def _record_health(self, run_id: int, reports: dict[int, AccountReport]) -> None:
        with self.sessions.begin() as session:
            for report in reports.values():
                if report.outcome is AccountOutcome.SYNCED and report.deletes_blocked:
                    report.error_code = "deletes_blocked"
                    assert report.guard is not None
                    report.error_detail = report.guard.message
                store.set_account_state(
                    session,
                    report.account_id,
                    error_code=report.error_code,
                    error_detail=report.error_detail,
                )
                if report.outcome is AccountOutcome.UNAVAILABLE:
                    store.open_alert(
                        session,
                        AlertKind.ACCOUNT_UNAVAILABLE,
                        report.account_id,
                        run_id,
                        f"Cuenta {report.account_id} no disponible ({report.error_code}): "
                        "no se ha sincronizado. Renueva el token en el portal o revisa "
                        "accounts.csv.",
                        {"error_code": report.error_code, "detail": report.error_detail},
                    )
                elif report.outcome is not AccountOutcome.FETCH_FAILED:
                    # Its listings were read with its token: the account works again.
                    store.resolve_alerts(
                        session, AlertKind.ACCOUNT_UNAVAILABLE, report.account_id, run_id
                    )

    # ------------------------------------------------------------------------ helpers

    def _fail_account(
        self, report: AccountReport, outcome: AccountOutcome, error: PiezaliaError
    ) -> None:
        report.outcome = outcome
        report.error_code = error.code or type(error).__name__
        report.error_detail = str(error)
        log.warning("account %d %s: %s", report.account_id, outcome.value, error)

    def _finish_failed(
        self,
        report: AccountReport,
        op: PlannedOperation,
        operation_id: int,
        status: OperationStatus,
        error: PiezaliaError,
    ) -> None:
        with self.sessions.begin() as session:
            store.record_failure(session, operation_id, status, error)
        report.results[(op.action, status)] += 1
        if report.outcome is AccountOutcome.SYNCED:
            report.outcome = AccountOutcome.INCOMPLETE
            report.error_code = "operations_failed"
        report.error_detail = f"última: {error}"
        log.warning("account %d: %s %s: %s", op.account_id, op.action, status, error)

    def _skip_rest(self, run_id: int, report: AccountReport, code: str, detail: str) -> None:
        with self.sessions.begin() as session:
            skipped = store.skip_pending(session, run_id, report.account_id, code, detail)
        for action in skipped:
            report.results[(action, OperationStatus.SKIPPED)] += 1
        if report.outcome is not AccountOutcome.UNAVAILABLE:
            report.outcome, report.error_code = AccountOutcome.INCOMPLETE, code
            report.error_detail = detail


_NO_CATALOG = "no hay ningún catálogo importado: ejecuta antes `import`"
