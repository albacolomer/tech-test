"""``sync`` end to end: real Postgres, real simulator, real client.

Every test starts from an empty database and a freshly reset simulator. Retries do
not really wait (the simulator's failures are counter-based): sleeps are recorded.
Expected counts for the real feeds are the ones worked out independently for the
planner (test_planner.py).
"""

from __future__ import annotations

import json
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from catalog_sync.accounts import load_accounts
from catalog_sync.cli import app
from catalog_sync.db.models import AccountState, Alert, Listing, SyncOperation, SyncRun
from catalog_sync.enums import (
    AlertKind,
    OperationAction,
    OperationOutcome,
    OperationReason,
    OperationStatus,
    SyncRunStatus,
)
from catalog_sync.exit_codes import ExitCode
from catalog_sync.importer import import_feed
from catalog_sync.piezalia import PiezaliaClient, RetryPolicy
from catalog_sync.sync import AccountOutcome, SyncOptions, SyncResult, run_sync, sync_lock
from conftest import DEFAULT_CONFIG, PORTAL_URL, REPO_ROOT, Simulator

pytestmark = pytest.mark.integration

Factory = sessionmaker[Session]
A, S = OperationAction, OperationStatus
ACCOUNTS = load_accounts(REPO_ROOT / "accounts.csv")
DAY1 = (REPO_ROOT / "data" / "feed_dia1.csv").read_bytes()
FAST = RetryPolicy(jitter=False, backoff_base_seconds=0.01)
ACTIONS = (A.CREATE, A.UPDATE, A.DELETE)
ALL_ACTIVE = {key: {**value, "expired": False} for key, value in DEFAULT_CONFIG["accounts"].items()}


# ---------------------------------------------------------------------------- helpers


@pytest.fixture
def env(sim: Simulator, session_factory: Factory, clean_engine: Engine) -> Iterator[Env]:
    environment = Env(sim, session_factory, clean_engine)
    yield environment
    environment.close()


class Env:
    """Database, simulator and a client factory, with shortcuts."""

    def __init__(self, sim: Simulator, factory: Factory, engine: Engine) -> None:
        self.sim, self.factory, self.engine = sim, factory, engine
        self.sleeps: list[float] = []
        self._clients: list[PiezaliaClient] = []

    def close(self) -> None:
        for client in self._clients:
            client.close()

    def client(self, transport: httpx.BaseTransport | None = None) -> PiezaliaClient:
        client = PiezaliaClient(
            PORTAL_URL, ACCOUNTS, retry=FAST, transport=transport, sleep=self.sleeps.append
        )
        self._clients.append(client)
        return client

    def sync(self, transport: httpx.BaseTransport | None = None, **options: Any) -> SyncResult:
        return run_sync(self.engine, self.client(transport), [1, 2, 3, 4], SyncOptions(**options))

    def import_csv(self, *rows: str) -> None:
        data = ("product_id,title,price,store_id\n" + "".join(f"{r}\n" for r in rows)).encode()
        self.import_bytes(data)

    def import_bytes(self, data: bytes) -> None:
        result = import_feed(
            self.factory,
            data,
            file_name="feed.csv",
            known_accounts=(1, 2, 3, 4),
            max_invalid_ratio=0.10,
            max_removed_ratio=0.20,
            force=True,
        )
        assert result.exit_code is ExitCode.OK, result.decision

    def operations(self, run_id: int | None = None) -> list[SyncOperation]:
        with self.factory() as session:
            query = select(SyncOperation).order_by(SyncOperation.id)
            if run_id is not None:
                query = query.where(SyncOperation.run_id == run_id)
            return list(session.scalars(query))

    def run(self, run_id: int | None) -> SyncRun:
        with self.factory() as session:
            found = session.get(SyncRun, run_id)
            assert found is not None
            return found

    def count(self, model: Any) -> int:
        with self.factory() as session:
            return session.scalar(select(func.count()).select_from(model)) or 0

    def alerts(self, kind: AlertKind) -> list[Alert]:
        with self.factory() as session:
            return list(session.scalars(select(Alert).where(Alert.kind == kind)))

    def account_state(self, account_id: int) -> AccountState:
        with self.factory() as session:
            found = session.get(AccountState, account_id)
            assert found is not None
            return found

    def mirror(self, account_id: int) -> list[tuple[str, str | None, str, str]]:
        with self.factory() as session:
            rows = session.scalars(select(Listing).where(Listing.account_id == account_id))
            return sorted((r.listing_id, r.sku, r.title, f"{r.price:.2f}") for r in rows)

    def portal(self, account_id: int) -> list[tuple[str, str | None, str, str]]:
        return sorted(
            (x["listing_id"], x["sku"], x["title"], x["price"])
            for x in self.sim.listings(account_id)
        )

    def assert_mirror_matches(self, *accounts: int) -> None:
        for account in accounts:
            assert self.mirror(account) == self.portal(account), f"account {account}"

    def writes(self) -> list[tuple[str, str, int]]:
        return [call for call in self.sim.calls() if call[0] != "GET"]

    def renew(self, account: int) -> None:
        self.sim.admin.post(f"/_admin/accounts/{account}/renew").raise_for_status()


def by_account(result: SyncResult) -> dict[int, Any]:
    return {report.account_id: report for report in result.accounts}


def done(result: SyncResult) -> dict[int, tuple[int, int, int]]:
    """Succeeded creates, updates and deletes per synced account."""
    return {
        r.account_id: tuple(r.count(action, S.SUCCEEDED) for action in ACTIONS)
        for r in result.accounts
        if r.plan is not None
    }


def skus(env: Env, account: int) -> Counter[str | None]:
    return Counter(x["sku"] for x in env.sim.listings(account))


class Wrap(httpx.BaseTransport):
    """Real HTTP to the simulator, with a hook that may answer (or raise) instead."""

    def __init__(self, hook: Callable[[httpx.Request], httpx.Response | None]) -> None:
        self.inner = httpx.HTTPTransport()
        self.hook = hook

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        answer = self.hook(request)
        return answer if answer is not None else self.inner.handle_request(request)

    def close(self) -> None:
        self.inner.close()


def account_of(request: httpx.Request) -> int:
    return int(request.url.path.split("/")[2])


def small_portal(env: Env, seeds: list[dict[str, Any]] | None = None, **config: Any) -> None:
    """All accounts active, only these listings, no injected failures."""
    config.setdefault("failures", {})
    env.sim.reset(accounts=ALL_ACTIVE, seed_listings=seeds or [], **config)


def seed(
    account: int, sku: str | None, title: str = "Pieza", price: str = "10.00"
) -> dict[str, Any]:
    return {"account": account, "sku": sku, "title": title, "price": price}


# ----------------------------------------------------------------------- real feeds


def test_full_sync_across_all_accounts(env: Env) -> None:
    env.renew(4)
    env.import_bytes(DAY1)
    manual_before = {a: [x for x in env.portal(a) if x[1] is None] for a in (1, 2, 3, 4)}

    result = env.sync()

    assert result.exit_code is ExitCode.OK, result
    assert result.status is SyncRunStatus.SUCCEEDED
    assert done(result) == {
        1: (105, 11, 6),
        2: (157, 21, 10),
        3: (205, 42, 5),
        4: (85, 13, 9),
    }
    operations = env.operations(result.run_id)
    assert len(operations) == 552 + 87 + 30
    assert {op.status for op in operations} == {S.SUCCEEDED}
    # The simulator's special cases: a lost POST recovered (not re-sent), two 503s.
    [lost] = [op for op in operations if (op.account_id, op.product_id) == (1, "5110541")]
    assert (lost.outcome, lost.attempts) == (OperationOutcome.RECOVERED, 1)
    assert skus(env, 1)["5110541"] == 1
    assert env.sim.calls(1).count(("POST", "5110541", 504)) == 1
    assert ("POST", "5110541", 201) not in env.sim.calls(1)
    [flaky] = [op for op in operations if (op.account_id, op.product_id) == (2, "P2000417")]
    assert (flaky.outcome, flaky.attempts) == (OperationOutcome.APPLIED, 3)
    # Manual listings untouched; the mirror is exactly the portal.
    assert {a: [x for x in env.portal(a) if x[1] is None] for a in (1, 2, 3, 4)} == manual_before
    env.assert_mirror_matches(1, 2, 3, 4)
    for account in (1, 2, 3, 4):
        state = env.account_state(account)
        assert (state.last_error_code, state.last_success_at is not None) == (None, True)
    assert env.count(Alert) == 0
    run = env.run(result.run_id)
    assert run.summary["accounts"]["1"]["recovered"] == 1
    assert run.catalog_import_id == 1


def test_repeated_sync_makes_no_writes(env: Env) -> None:
    env.renew(4)
    env.import_bytes(DAY1)
    env.sync()
    writes_before = len(env.writes())

    again = env.sync()

    assert again.exit_code is ExitCode.OK
    assert len(env.writes()) == writes_before
    assert env.operations(again.run_id) == []
    assert all(len(r.plan.unchanged) > 0 for r in again.accounts if r.plan is not None)
    env.assert_mirror_matches(1, 2, 3, 4)


def test_expired_account_is_skipped_and_the_others_sync(env: Env) -> None:
    env.import_bytes(DAY1)  # boot config: account 4's token is expired

    result = env.sync()

    assert result.exit_code is ExitCode.SYNC_INCOMPLETE
    assert result.status is SyncRunStatus.PARTIAL
    account4 = by_account(result)[4]
    assert (account4.outcome, account4.error_code, account4.plan) == (
        AccountOutcome.UNAVAILABLE,
        "token_expired",
        None,
    )
    assert env.sim.calls(4) == [("GET", None, 401)]  # read once, never written
    assert {op.account_id for op in env.operations()} == {1, 2, 3}
    assert done(result) == {1: (105, 11, 6), 2: (157, 21, 10), 3: (205, 42, 5)}
    assert env.mirror(4) == []  # never read: nothing mirrored
    env.assert_mirror_matches(1, 2, 3)
    [alert] = env.alerts(AlertKind.ACCOUNT_UNAVAILABLE)
    assert (alert.account_id, alert.resolved_at, alert.run_id) == (4, None, result.run_id)
    state = env.account_state(4)
    assert (state.last_error_code, state.last_success_at) == ("token_expired", None)

    # Another run while still expired refreshes the same alert instead of adding one.
    env.sync()
    assert len(env.alerts(AlertKind.ACCOUNT_UNAVAILABLE)) == 1

    env.renew(4)
    fixed = env.sync()

    assert fixed.exit_code is ExitCode.OK
    assert done(fixed)[4] == (85, 13, 9)
    assert done(fixed)[1] == (0, 0, 0)
    [alert] = env.alerts(AlertKind.ACCOUNT_UNAVAILABLE)
    assert alert.resolved_at is not None
    assert alert.details["resolved_by_run_id"] == fixed.run_id
    assert env.account_state(4).last_error_code is None
    env.assert_mirror_matches(1, 2, 3, 4)


def test_pagination_failure_halfway_skips_the_whole_account(env: Env) -> None:
    env.renew(4)
    env.import_bytes(DAY1)
    # A previous observation of account 3 that must survive a failed read.
    with env.factory.begin() as session:
        run = SyncRun(status=SyncRunStatus.SUCCEEDED, finished_at=func.now())
        session.add(run)
        session.flush()
        session.add(
            Listing(
                account_id=3,
                listing_id="L-OLD",
                sku="X",
                title="Visto antes",
                price=Decimal("1.00"),
                portal_created_at=func.now(),
                portal_updated_at=func.now(),
                observed_at=func.now(),
                observed_run_id=run.id,
            )
        )

    def page2_of_account3_fails(request: httpx.Request) -> httpx.Response | None:
        if account_of(request) == 3 and request.url.params.get("page") == "2":
            return httpx.Response(503, json={"error": "unavailable", "detail": "down"})
        return None

    result = env.sync(Wrap(page2_of_account3_fails))

    assert result.exit_code is ExitCode.SYNC_INCOMPLETE
    account3 = by_account(result)[3]
    assert (account3.outcome, account3.error_code, account3.plan) == (
        AccountOutcome.FETCH_FAILED,
        "unavailable",
        None,
    )
    assert env.sim.calls(3) == [("GET", None, 200)]  # page 1 read; no write at all
    assert 3 not in {op.account_id for op in env.operations()}
    assert [x[0] for x in env.mirror(3)] == ["L-OLD"]  # left as last observed
    assert done(result) == {1: (105, 11, 6), 2: (157, 21, 10), 4: (85, 13, 9)}
    assert env.alerts(AlertKind.ACCOUNT_UNAVAILABLE) == []  # transient: no alert
    assert env.account_state(3).last_error_code == "unavailable"


def test_dry_run_writes_nothing_anywhere(env: Env) -> None:
    env.import_bytes(DAY1)
    portal_before = {a: env.portal(a) for a in (1, 2, 3, 4)}

    result = env.sync(dry_run=True)

    assert result.dry_run and result.run_id is None
    assert result.exit_code is ExitCode.SYNC_INCOMPLETE  # account 4 could not be read
    plans = {a: r.plan for a, r in by_account(result).items() if r.plan is not None}
    assert {a: (p.creates, p.updates, p.deletes) for a, p in plans.items()} == {
        1: (105, 11, 6),
        2: (157, 21, 10),
        3: (205, 42, 5),
    }
    assert env.writes() == []
    assert {call[0] for call in env.sim.calls()} == {"GET"}
    assert {a: env.portal(a) for a in (1, 2, 3, 4)} == portal_before
    for model in (SyncRun, SyncOperation, Listing, AccountState, Alert):
        assert env.count(model) == 0, model.__name__


def test_recovery_after_a_crash_replans_and_never_replays(env: Env) -> None:
    env.renew(4)
    env.import_bytes(DAY1)

    class Crash(BaseException):  # like the process being killed: no cleanup code runs
        pass

    posts = 0

    def crash_on_40th_post(request: httpx.Request) -> httpx.Response | None:
        nonlocal posts
        if request.method == "POST":
            posts += 1
            if posts == 40:
                raise Crash
        return None

    with pytest.raises(Crash):
        env.sync(Wrap(crash_on_40th_post))

    crashed = env.run(1)
    assert crashed.status is SyncRunStatus.RUNNING  # nobody closed it
    left = Counter(op.status for op in env.operations(1))
    assert left[S.IN_PROGRESS] == 1 and left[S.PENDING] > 0
    first_creates = sum(
        1 for op in env.operations(1) if op.action is A.CREATE and op.status is S.SUCCEEDED
    )
    assert 0 < first_creates < 40  # some creates done before the crash, not all

    result = env.sync()

    assert result.exit_code is ExitCode.OK
    assert result.interrupted_runs == (1,)
    crashed = env.run(1)
    assert (crashed.status, crashed.finished_at is not None) == (SyncRunStatus.INTERRUPTED, True)
    assert {op.status for op in env.operations(1)} <= {S.SUCCEEDED, S.INTERRUPTED}
    # The new run planned from what the portal really had: only what was left.
    total_creates = first_creates + sum(c for c, _, _ in done(result).values())
    assert total_creates == 552
    for account in (1, 2, 3, 4):
        duplicated = [sku for sku, n in skus(env, account).items() if sku and n > 1]
        assert duplicated == []
    leftover = env.sync(dry_run=True)
    assert [r.plan.operations for r in leftover.accounts if r.plan] == [(), (), (), ()]
    env.assert_mirror_matches(1, 2, 3, 4)


# ------------------------------------------------------------------- small portals


def test_unfinished_operations_of_a_dead_run_are_not_replayed(env: Env) -> None:
    small_portal(env, [seed(1, "K1")])
    env.import_csv("K1,Pieza,10.00,1")
    with env.factory.begin() as session:  # a run that died with a delete pending
        dead = SyncRun(status=SyncRunStatus.RUNNING)
        session.add(dead)
        session.flush()
        session.add(
            SyncOperation(
                run_id=dead.id,
                account_id=1,
                product_id="K1",
                listing_id="L1",
                action=A.DELETE,
                reason=OperationReason.NOT_IN_CATALOG,
                status=S.PENDING,
            )
        )

    result = env.sync()

    assert result.exit_code is ExitCode.OK
    assert result.interrupted_runs == (1,)
    assert env.writes() == []  # K1 is wanted: the stale delete is not executed
    assert [x[0] for x in env.portal(1)] == ["L1"]
    [stale] = env.operations(1)
    assert stale.status is S.INTERRUPTED


def test_deletion_guard_blocks_deletes_but_not_creates_and_updates(env: Env) -> None:
    orphans = [seed(1, f"ORPH{i:02}") for i in range(12)]
    small_portal(env, [*orphans, *(seed(1, f"K{i}") for i in range(1, 5))])
    env.import_csv(
        "K1,Pieza,11.00,1", "K2,Pieza,10.00,1", "K3,Pieza,10.00,1", "K4,Pieza,10.00,1",
        "K5,Pieza nueva,5.00,1",
    )  # fmt: skip

    result = env.sync()

    # 12 deletes of 16 managed listings: above 10 and above 50%.
    assert result.exit_code is ExitCode.DELETES_BLOCKED
    assert result.status is SyncRunStatus.PARTIAL
    report = by_account(result)[1]
    assert report.deletes_blocked and report.guard is not None
    assert (report.guard.deletes, report.guard.managed) == (12, 16)
    assert report.count(A.DELETE, S.BLOCKED) == 12
    assert done(result)[1] == (1, 1, 0)  # K5 created, K1 updated anyway
    assert env.writes() == [("PUT", "K1", 200), ("POST", "K5", 201)]
    assert skus(env, 1)["ORPH00"] == 1
    blocked = [op for op in env.operations(result.run_id) if op.action is A.DELETE]
    assert {op.status for op in blocked} == {S.BLOCKED}
    [alert] = env.alerts(AlertKind.DELETES_BLOCKED)
    assert (alert.account_id, alert.resolved_at) == (1, None)
    assert "--allow-mass-delete" in alert.message
    assert env.account_state(1).last_error_code == "deletes_blocked"
    env.assert_mirror_matches(1)

    allowed = env.sync(allow_mass_delete=True)

    assert allowed.exit_code is ExitCode.OK
    assert done(allowed)[1] == (0, 0, 12)
    assert all(not sku.startswith("ORPH") for sku in skus(env, 1) if sku)
    [alert] = env.alerts(AlertKind.DELETES_BLOCKED)
    assert alert.resolved_at is not None
    assert env.run(allowed.run_id).allow_mass_delete is True
    env.assert_mirror_matches(1)


def test_blocked_deletes_outrank_an_unavailable_account(env: Env) -> None:
    accounts = {**ALL_ACTIVE, "4": {**ALL_ACTIVE["4"], "expired": True}}
    env.sim.reset(
        accounts=accounts, seed_listings=[seed(1, f"ORPH{i:02}") for i in range(11)], failures={}
    )
    env.import_csv("K1,Pieza,10.00,1|4")

    result = env.sync()

    assert result.exit_code is ExitCode.DELETES_BLOCKED  # 11 of 11, and account 4 down


def test_deletes_within_the_free_allowance_go_through(env: Env) -> None:
    small_portal(env, [seed(1, f"ORPH{i:02}") for i in range(10)])  # 10 of 10: 100%
    env.import_csv("K1,Pieza,10.00,2")

    result = env.sync()

    assert result.exit_code is ExitCode.OK
    assert done(result)[1] == (0, 0, 10)


def test_products_removed_from_the_catalog_are_deleted(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1|2", "K2,Pieza,10.00,1")
    env.sync()
    env.import_csv("K2,Pieza,10.00,1")  # K1 deactivated (forced: 50% removed)

    result = env.sync()

    assert done(result) == {1: (0, 0, 1), 2: (0, 0, 1), 3: (0, 0, 0), 4: (0, 0, 0)}
    assert {op.reason for op in env.operations(result.run_id)} == {OperationReason.NOT_IN_CATALOG}
    assert "K1" not in skus(env, 1) and "K1" not in skus(env, 2)


def test_manual_listings_are_never_modified(env: Env) -> None:
    small_portal(env, [seed(1, None, "Lote manual", "1.00"), seed(1, None, "Pieza", "10.00")])
    env.import_csv("K1,Pieza,10.00,1")

    result = env.sync()

    assert env.writes() == [("POST", "K1", 201)]
    assert by_account(result)[1].plan.manual_listings == ("L1", "L2")
    env.assert_mirror_matches(1)  # mirrored as observed, sku null


def test_recovered_post_is_mirrored_once(env: Env) -> None:
    small_portal(
        env,
        failures={"accept_then_timeout": [{"method": "POST", "account": 2, "sku": "K2"}]},
    )
    env.import_csv("K1,Pieza,10.00,2", "K2,Pieza,10.00,2")

    result = env.sync()

    assert result.exit_code is ExitCode.OK
    assert by_account(result)[2].recovered == 1
    [op] = [op for op in env.operations() if op.product_id == "K2"]
    assert (op.status, op.outcome, op.listing_id) == (S.SUCCEEDED, OperationOutcome.RECOVERED, "L2")
    assert [c for c in env.writes() if c[1] == "K2"] == [("POST", "K2", 504)]  # not re-sent
    env.assert_mirror_matches(2)


def test_ambiguous_post_is_uncertain_mirrored_as_found_and_never_duplicated(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1", "K2,Pieza,10.00,1", "K3,Pieza,10.00,1")
    inner = httpx.HTTPTransport()
    failing_reads = 0

    def lose_k2_and_its_check(request: httpx.Request) -> httpx.Response | None:
        nonlocal failing_reads
        if request.method == "POST" and b'"K2"' in request.content:
            inner.handle_request(request).read()  # the portal applies it...
            failing_reads = 5  # ...and the check that follows cannot read the account
            raise httpx.ReadTimeout("lost", request=request)
        if request.method == "GET" and failing_reads:
            failing_reads -= 1
            return httpx.Response(503, json={"error": "unavailable", "detail": "down"})
        return None

    result = env.sync(Wrap(lose_k2_and_its_check))

    assert result.exit_code is ExitCode.SYNC_INCOMPLETE
    report = by_account(result)[1]
    assert report.outcome is AccountOutcome.INCOMPLETE
    assert report.count(A.CREATE, S.UNCERTAIN) == 1
    [k2] = [op for op in env.operations() if op.product_id == "K2"]
    assert (k2.status, k2.outcome, k2.error_code) == (S.UNCERTAIN, None, "unavailable")
    assert [c for c in env.writes() if c[1] == "K2"] == [("POST", "K2", 201)]  # sent once
    assert done(result)[1] == (2, 0, 0)  # K3 still done after the uncertain K2
    env.assert_mirror_matches(1)  # re-read after the uncertain write: K2 is there

    again = env.sync()

    assert again.exit_code is ExitCode.OK
    assert env.operations(again.run_id) == []  # K2 exists: nothing to do
    assert skus(env, 1)["K2"] == 1


@pytest.mark.parametrize("applied_late", [True, False], ids=["applied late", "never applied"])
def test_lost_post_not_found_is_left_to_the_next_sync(env: Env, applied_late: bool) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1", "K2,Pieza,10.00,1", "K3,Pieza,10.00,1")
    lost: list[httpx.Request] = []

    def lose_k2(request: httpx.Request) -> httpx.Response | None:
        if request.method == "POST" and b'"K2"' in request.content and not lost:
            lost.append(request)  # held back: the portal has not seen it when we re-read
            raise httpx.ReadTimeout("lost", request=request)
        return None

    transport = Wrap(lose_k2)
    result = env.sync(transport)

    assert result.exit_code is ExitCode.SYNC_INCOMPLETE
    [k2] = [op for op in env.operations() if op.product_id == "K2"]
    assert (k2.status, k2.outcome, k2.error_code) == (S.UNCERTAIN, None, "timeout")
    assert [c for c in env.writes() if c[1] == "K2"] == []  # not re-sent after the re-read
    assert done(result)[1] == (2, 0, 0)
    env.assert_mirror_matches(1)

    if applied_late:  # the portal applies the first POST after our re-read
        transport.inner.handle_request(lost[0]).read()

    again = env.sync()

    assert again.exit_code is ExitCode.OK
    creates = [op.product_id for op in env.operations(again.run_id)]
    assert creates == ([] if applied_late else ["K2"])
    assert skus(env, 1)["K2"] == 1  # never duplicated
    env.assert_mirror_matches(1)


def test_account_lost_midway_stops_only_that_account(env: Env) -> None:
    small_portal(env)
    env.import_csv(*(f"K{i},Pieza,10.00,1|2" for i in range(1, 6)))
    posts = 0

    def expire_account1_after_two_posts(request: httpx.Request) -> httpx.Response | None:
        nonlocal posts
        if request.method == "POST" and account_of(request) == 1:
            posts += 1
            if posts == 3:
                env.sim.admin.post("/_admin/accounts/1/expire").raise_for_status()
        return None

    result = env.sync(Wrap(expire_account1_after_two_posts))

    assert result.exit_code is ExitCode.SYNC_INCOMPLETE
    account1 = by_account(result)[1]
    assert (account1.outcome, account1.error_code) == (AccountOutcome.UNAVAILABLE, "token_expired")
    assert (account1.count(A.CREATE, S.SUCCEEDED), account1.count(A.CREATE, S.FAILED)) == (2, 1)
    assert account1.count(A.CREATE, S.SKIPPED) == 2
    # Stopped at the first 401: not retried, and nothing tried after it.
    assert env.sim.calls(1)[-1] == ("POST", "K3", 401)
    assert env.sim.calls(1).count(("POST", "K3", 401)) == 1
    assert done(result)[2] == (5, 0, 0)  # account 2 carried on
    env.assert_mirror_matches(1, 2)  # the 2 confirmed creates are mirrored
    [alert] = env.alerts(AlertKind.ACCOUNT_UNAVAILABLE)
    assert alert.account_id == 1


def test_portal_down_for_an_account_stops_it_after_three_failures(env: Env) -> None:
    small_portal(env)
    env.import_csv(*(f"K{i},Pieza,10.00,1|2" for i in range(1, 8)))

    def writes_to_account1_fail(request: httpx.Request) -> httpx.Response | None:
        if request.method == "POST" and account_of(request) == 1:
            return httpx.Response(503, json={"error": "unavailable", "detail": "down"})
        return None

    result = env.sync(Wrap(writes_to_account1_fail))

    account1 = by_account(result)[1]
    assert (account1.outcome, account1.error_code) == (
        AccountOutcome.INCOMPLETE,
        "portal_unavailable",
    )
    assert (account1.count(A.CREATE, S.FAILED), account1.count(A.CREATE, S.SKIPPED)) == (3, 4)
    assert done(result)[2] == (7, 0, 0)
    assert result.exit_code is ExitCode.SYNC_INCOMPLETE


def failing_posts(plan: dict[tuple[int, str], int]) -> Wrap:
    """POSTs answered with the given status, by (account, sku); the rest reach the portal."""

    def hook(request: httpx.Request) -> httpx.Response | None:
        if request.method != "POST":
            return None
        status = plan.get((account_of(request), json.loads(request.content)["sku"]))
        if status is None:
            return None
        code = {503: "unavailable", 422: "validation"}[status]
        return httpx.Response(status, json={"error": code, "detail": "injected"})

    return Wrap(hook)


def test_unanswered_streak_is_per_account_and_reset_only_by_a_success(env: Env) -> None:
    small_portal(env)
    env.import_csv(*(f"K{i},Pieza,10.00,1|2" for i in range(1, 6)))
    # Account 1: K1, K2 unanswered, K3 succeeds (reset), K4, K5 unanswered: never 3 in a
    # row. Account 2: K1 unanswered: with a shared counter it would be the 3rd in a row.
    wrap = failing_posts({(1, "K1"): 503, (1, "K2"): 503, (1, "K4"): 503, (1, "K5"): 503,
                          (2, "K1"): 503})  # fmt: skip

    result = env.sync(wrap)

    account1, account2 = by_account(result)[1], by_account(result)[2]
    assert (account1.count(A.CREATE, S.FAILED), account1.count(A.CREATE, S.SUCCEEDED)) == (4, 1)
    assert account1.count(A.CREATE, S.SKIPPED) == 0
    assert account1.error_code == "operations_failed"  # not stopped
    assert (account2.count(A.CREATE, S.FAILED), account2.count(A.CREATE, S.SUCCEEDED)) == (1, 4)
    assert account2.count(A.CREATE, S.SKIPPED) == 0


def test_a_rejection_does_not_reset_the_unanswered_streak(env: Env) -> None:
    small_portal(env)
    env.import_csv(*(f"K{i},Pieza,10.00,1" for i in range(1, 6)))
    # K3 gets a 422: an answer, not a success. K4 is the 3rd unanswered: K5 is skipped.
    wrap = failing_posts({(1, "K1"): 503, (1, "K2"): 503, (1, "K3"): 422, (1, "K4"): 503})

    result = env.sync(wrap)

    account1 = by_account(result)[1]
    assert account1.error_code == "portal_unavailable"
    assert (account1.count(A.CREATE, S.FAILED), account1.count(A.CREATE, S.SKIPPED)) == (4, 1)
    [k3] = [op for op in env.operations() if op.product_id == "K3"]
    assert (k3.status, k3.error_code) == (S.FAILED, "validation")


def test_sync_without_a_catalog_fails_and_writes_nothing(env: Env) -> None:
    result = env.sync()

    assert result.exit_code is ExitCode.FAILURE
    assert result.error is not None and "ningún catálogo" in result.error
    run = env.run(result.run_id)
    assert (run.status, run.error_detail) == (SyncRunStatus.FAILED, result.error)
    assert env.sim.calls() == []


def test_a_held_lock_means_another_sync_is_running(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1")

    with sync_lock(env.engine) as acquired:
        assert acquired
        result = env.sync()

    assert result.locked_out and result.exit_code is ExitCode.OK
    assert env.sim.calls() == [] and env.count(SyncRun) == 0
    assert env.sync().exit_code is ExitCode.OK  # released afterwards


def test_concurrent_syncs_run_only_once(env: Env) -> None:
    small_portal(env)
    env.import_csv("K1,Pieza,10.00,1", "K2,Pieza,10.00,1")
    first_is_inside, let_first_finish = threading.Event(), threading.Event()

    def pause_first_request(request: httpx.Request) -> httpx.Response | None:
        if not first_is_inside.is_set():
            first_is_inside.set()
            assert let_first_finish.wait(10)
        return None

    results: list[SyncResult] = []
    first = threading.Thread(target=lambda: results.append(env.sync(Wrap(pause_first_request))))
    first.start()
    assert first_is_inside.wait(10)

    second = env.sync()  # while the first one is fetching

    let_first_finish.set()
    first.join(10)
    assert second.locked_out and second.exit_code is ExitCode.OK
    [completed] = results
    assert completed.exit_code is ExitCode.OK
    assert env.count(SyncRun) == 1
    assert sorted(c[1] for c in env.writes()) == ["K1", "K2"]  # each created once


# --------------------------------------------------------------------------------- CLI


@pytest.fixture
def cli_env(env: Env, empty_database_url: str, monkeypatch: pytest.MonkeyPatch) -> Env:
    monkeypatch.setenv("CATALOG_SYNC_DATABASE_URL", empty_database_url)
    monkeypatch.setenv("CATALOG_SYNC_ACCOUNTS_FILE", str(REPO_ROOT / "accounts.csv"))
    monkeypatch.setenv("CATALOG_SYNC_PIEZALIA_BASE_URL", PORTAL_URL)
    return env


def test_cli_sync_prints_a_summary_and_exits_with_the_result(cli_env: Env) -> None:
    orphans = [seed(1, f"ORPH{i:02}") for i in range(12)]
    small_portal(cli_env, [*orphans, seed(1, "K1", price="9.00")])
    cli_env.import_csv("K1,Pieza,10.00,1", "K2,Pieza nueva,5.00,1")
    runner = CliRunner()

    preview = runner.invoke(app, ["sync", "--dry-run"])
    assert preview.exit_code == ExitCode.DELETES_BLOCKED, preview.output
    assert "Simulación (--dry-run)" in preview.output
    assert "Cuenta 1: 1 a crear, 1 a actualizar, 12 a retirar, 0 sin cambios" in preview.output
    assert "crear [K2] «Pieza nueva» 5.00" in preview.output
    assert "actualizar L13 [K1]: precio 9.00 → 10.00" in preview.output
    assert "retirar L1 [ORPH00]: no está en el catálogo activo" in preview.output
    assert "Retiradas se bloquearían: 12 retiradas de 13" in preview.output
    assert "Resultado previsto si se ejecuta: retiradas bloqueadas" in preview.output
    assert cli_env.writes() == []

    blocked = runner.invoke(app, ["sync"])
    assert blocked.exit_code == ExitCode.DELETES_BLOCKED, blocked.output
    assert "Sincronización #1" in blocked.output
    assert "1 creados, 1 actualizados, 0 retirados (12 bloqueados)" in blocked.output
    assert "Retiradas BLOQUEADAS" in blocked.output
    assert "Resultado: retiradas bloqueadas en alguna cuenta" in blocked.output

    forced = runner.invoke(app, ["sync", "--allow-mass-delete"])
    assert forced.exit_code == ExitCode.OK, forced.output
    assert "0 creados, 0 actualizados, 12 retirados, 2 sin cambios" in forced.output
    assert "Resultado: completa (código 0)" in forced.output
