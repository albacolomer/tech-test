"""PiezaliaClient against the provided simulator (docker compose service ``portal``).

Each test resets the simulator, often with a tailored config, and restores the boot
config afterwards. The simulator's call log (``/_admin/calls``) shows exactly what
the client sent. Its failures are counter-based, so retries do not need to really
wait: sleeps are recorded instead (except where a real timeout is the point).
"""

from __future__ import annotations

import copy
import json
import os
import time
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from catalog_sync.accounts import Account, load_accounts
from catalog_sync.piezalia import (
    AccountUnavailableError,
    AmbiguousWriteError,
    InvalidRequestError,
    ListingNotFoundError,
    PiezaliaClient,
    RetriesExhaustedError,
    RetryPolicy,
    WriteOutcome,
)

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[1]
PORTAL_URL = os.environ.get("TEST_PIEZALIA_URL", "http://127.0.0.1:8080")
DEFAULT_CONFIG = json.loads((REPO / "portal-sim" / "config" / "default.json").read_text("utf-8"))
ACCOUNTS = load_accounts(REPO / "accounts.csv")
FAST = RetryPolicy(jitter=False, backoff_base_seconds=0.01)


class Simulator:
    def __init__(self, admin: httpx.Client) -> None:
        self.admin = admin

    def reset(self, **overrides: Any) -> None:
        """Boot config, with top-level keys (and ``failures`` keys) replaced."""
        config = copy.deepcopy(DEFAULT_CONFIG)
        failures = overrides.pop("failures", None)
        config.update(overrides)
        if failures is not None:
            config["failures"] = failures
        self.admin.post("/_admin/reset", json=config).raise_for_status()

    def listings(self, account: int) -> list[dict[str, Any]]:
        state = self.admin.get("/_admin/state").json()
        return [x for x in state["listings"] if x["account"] == account]

    def calls(self, account: int | None = None) -> list[tuple[str, str, int]]:
        """(method, sku, status) for each request the portal received."""
        return [
            (c["method"], c["sku"], c["status"])
            for c in self.admin.get("/_admin/calls").json()
            if account is None or c["account"] == account
        ]


@pytest.fixture
def sim() -> Iterator[Simulator]:
    with httpx.Client(base_url=PORTAL_URL, timeout=5) as admin:
        try:
            admin.get("/_admin/state").raise_for_status()
        except httpx.HTTPError:
            pytest.skip(f"simulator not reachable at {PORTAL_URL} (docker compose up -d portal)")
        simulator = Simulator(admin)
        simulator.reset()
        try:
            yield simulator
        finally:
            admin.post("/_admin/reset")  # back to the boot config


@pytest.fixture
def sleeps() -> list[float]:
    return []


Factory = Callable[..., PiezaliaClient]


@pytest.fixture
def make_client(sleeps: list[float]) -> Iterator[Factory]:
    clients: list[PiezaliaClient] = []

    def factory(
        *,
        accounts: dict[int, Account] = ACCOUNTS,
        retry: RetryPolicy = FAST,
        timeout_seconds: float = 5,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> PiezaliaClient:
        client = PiezaliaClient(
            PORTAL_URL,
            accounts,
            retry=retry,
            timeout_seconds=timeout_seconds,
            transport=transport,
            sleep=sleep or sleeps.append,
        )
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.close()


@pytest.fixture
def client(sim: Simulator, make_client: Factory) -> PiezaliaClient:
    return make_client()


def create(client: PiezaliaClient, account: int, sku: str, **kw: Any) -> Any:
    title = f"Pieza {sku}"
    return client.create_listing(account, sku=sku, title=title, price=Decimal("12.5"), **kw)


# ------------------------------------------------------------------- default config


def test_lists_the_seeded_listings_of_each_account(client: PiezaliaClient, sim: Simulator) -> None:
    for account in (1, 2, 3):
        listings = client.list_listings(account)

        expected = sim.listings(account)
        assert [x.listing_id for x in listings] == [x["listing_id"] for x in expected]
        assert [(x.sku, x.title, str(x.price)) for x in listings] == [
            (x["sku"], x["title"], x["price"]) for x in expected
        ]
    # Account 3 has 85 listings: two pages of 50. Manual listings come through too.
    assert sim.calls(3) == [("GET", None, 200), ("GET", None, 200)]
    assert any(x.sku is None for a in (1, 2, 3) for x in client.list_listings(a))


def test_account_4_starts_with_an_expired_token(client: PiezaliaClient, sim: Simulator) -> None:
    with pytest.raises(AccountUnavailableError) as caught:
        client.list_listings(4)

    assert (caught.value.status, caught.value.code) == (401, "token_expired")
    assert sim.calls(4) == [("GET", None, 401)]  # not retried

    sim.admin.post("/_admin/accounts/4/renew").raise_for_status()
    assert len(client.list_listings(4)) == 43  # same token, once renewed


def test_wrong_token_and_unknown_account(sim: Simulator, make_client: Factory) -> None:
    client = make_client(accounts={1: Account(1, "tok-wrong"), 9: Account(9, "tok-9")})

    with pytest.raises(AccountUnavailableError) as wrong:
        client.list_listings(1)
    with pytest.raises(AccountUnavailableError) as unknown:
        client.list_listings(9)

    assert (wrong.value.status, wrong.value.code) == (401, "invalid_token")
    assert (unknown.value.status, unknown.value.code) == (404, "account_not_found")


def test_create_update_delete_round_trip(client: PiezaliaClient, sim: Simulator) -> None:
    created = create(client, 1, "NEW-1")
    assert created.outcome is WriteOutcome.APPLIED and created.listing is not None
    listing_id = created.listing.listing_id
    assert created.listing.price == Decimal("12.50")

    updated = client.update_listing(1, listing_id, title="Pieza renovada", price=Decimal("7.05"))
    assert updated.listing is not None
    [stored] = [x for x in sim.listings(1) if x["listing_id"] == listing_id]
    assert (stored["sku"], stored["title"], stored["price"]) == ("NEW-1", "Pieza renovada", "7.05")

    deleted = client.delete_listing(1, listing_id)
    assert deleted.outcome is WriteOutcome.APPLIED
    assert listing_id not in {x["listing_id"] for x in sim.listings(1)}
    assert client.delete_listing(1, listing_id).outcome is WriteOutcome.ALREADY_DELETED
    with pytest.raises(ListingNotFoundError):
        client.update_listing(1, listing_id, title="T", price=Decimal("1"))


def test_invalid_data_is_rejected_once(client: PiezaliaClient, sim: Simulator) -> None:
    with pytest.raises(InvalidRequestError) as caught:
        client.create_listing(1, sku="LONG", title="x" * 81, price=Decimal("1.00"))

    assert caught.value.detail == "title must be at most 80 characters"
    assert sim.calls(1) == [("POST", "LONG", 422)]
    with pytest.raises(InvalidRequestError, match="at most 2 decimals"):
        client.create_listing(1, sku="CENTS", title="T", price=Decimal("1.005"))


def test_post_p2000417_on_account_2_succeeds_after_two_503(
    client: PiezaliaClient, sim: Simulator, sleeps: list[float]
) -> None:
    result = create(client, 2, "P2000417")

    assert (result.outcome, result.attempts) == (WriteOutcome.APPLIED, 3)
    assert sim.calls(2) == [
        ("POST", "P2000417", 503),
        ("POST", "P2000417", 503),
        ("POST", "P2000417", 201),
    ]
    assert sleeps == [0.01, 0.02]  # exponential backoff
    assert [x["sku"] for x in sim.listings(2)].count("P2000417") == 1


def test_post_5110541_on_account_1_is_applied_then_504_and_not_resent(
    client: PiezaliaClient, sim: Simulator
) -> None:
    result = create(client, 1, "5110541")

    assert (result.outcome, result.attempts) == (WriteOutcome.RECOVERED, 1)
    # One POST (applied, answered 504), then the account was re-read: no second POST.
    assert sim.calls(1) == [("POST", "5110541", 504), ("GET", None, 200)]
    stored = [x for x in sim.listings(1) if x["sku"] == "5110541"]
    assert len(stored) == 1
    assert result.listing is not None and result.listing.listing_id == stored[0]["listing_id"]


# ------------------------------------------------------------------ tailored configs


def test_429_waits_for_retry_after(
    sim: Simulator, make_client: Factory, sleeps: list[float]
) -> None:
    sim.reset(failures={"rate_limit_every": 2})
    client = make_client()

    listings = client.list_listings(3)  # page 1, 429 on page 2, page 2 again

    assert len(listings) == 85
    assert sim.calls(3) == [("GET", None, 200), ("GET", None, 429), ("GET", None, 200)]
    assert sleeps == [1.0]  # the simulator's Retry-After


def test_persistent_429_is_bounded_and_applies_nothing(
    sim: Simulator, make_client: Factory, sleeps: list[float]
) -> None:
    sim.reset(failures={"rate_limit_every": 1})  # every request is rate limited
    client = make_client()

    with pytest.raises(RetriesExhaustedError, match="demasiadas peticiones tras 5 intentos"):
        create(client, 1, "RL-1")

    assert sim.calls(1) == [("POST", "RL-1", 429)] * 5
    assert "RL-1" not in {x["sku"] for x in sim.listings(1)}
    assert sleeps == [1.0] * 4


def test_periodic_503_on_writes_is_retried(
    sim: Simulator, make_client: Factory, sleeps: list[float]
) -> None:
    sim.reset(failures={"transient_every": 2})  # every 2nd write of the account
    client = make_client()

    results = [create(client, 1, f"T-{n}") for n in range(3)]

    assert [r.attempts for r in results] == [1, 2, 2]
    assert sim.calls(1) == [
        ("POST", "T-0", 201),
        ("POST", "T-1", 503),
        ("POST", "T-1", 201),
        ("POST", "T-2", 503),
        ("POST", "T-2", 201),
    ]
    assert sleeps == [0.01, 0.01]
    skus = [x["sku"] for x in sim.listings(1)]
    assert [skus.count(f"T-{n}") for n in range(3)] == [1, 1, 1]


def test_put_and_delete_applied_then_504_are_retried_safely(
    sim: Simulator, make_client: Factory
) -> None:
    sim.reset(
        failures={
            "accept_then_timeout": [
                {"method": "PUT", "account": 1, "sku": "PUT-1"},
                {"method": "DELETE", "account": 1, "sku": "DEL-1"},
            ]
        }
    )
    client = make_client()
    put_id = create(client, 1, "PUT-1").listing.listing_id
    del_id = create(client, 1, "DEL-1").listing.listing_id

    updated = client.update_listing(1, put_id, title="Cambiado", price=Decimal("3.00"))
    deleted = client.delete_listing(1, del_id)

    assert (updated.outcome, updated.attempts) == (WriteOutcome.APPLIED, 2)
    assert (deleted.outcome, deleted.attempts) == (WriteOutcome.ALREADY_DELETED, 2)
    assert sim.calls(1)[2:] == [
        ("PUT", "PUT-1", 504),
        ("PUT", "PUT-1", 200),
        ("DELETE", "DEL-1", 504),
        ("DELETE", None, 404),  # the simulator logs no sku once the listing is gone
    ]
    stored = {x["sku"]: x for x in sim.listings(1)}
    assert stored["PUT-1"]["title"] == "Cambiado"
    assert "DEL-1" not in stored


# ------------------------------------------------------------------- real timeouts


class LoseResponse(httpx.BaseTransport):
    """Real HTTP to the simulator, but the next POST "times out": before reaching the
    portal (``after=False``) or after the portal applied it (``after=True``)."""

    def __init__(self, *, after: bool) -> None:
        self.inner = httpx.HTTPTransport()
        self.after = after
        self.armed = True

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or not self.armed:
            return self.inner.handle_request(request)
        self.armed = False
        if self.after:
            self.inner.handle_request(request).read()
        raise httpx.ReadTimeout("simulated timeout", request=request)

    def close(self) -> None:
        self.inner.close()


def test_post_timeout_after_the_portal_applied_it_is_not_resent(
    sim: Simulator, make_client: Factory
) -> None:
    client = make_client(transport=LoseResponse(after=True))

    result = create(client, 3, "TO-1")

    assert (result.outcome, result.attempts) == (WriteOutcome.RECOVERED, 1)
    assert [c for c in sim.calls(3) if c[0] == "POST"] == [("POST", "TO-1", 201)]
    assert [x["sku"] for x in sim.listings(3)].count("TO-1") == 1


def test_post_timeout_before_reaching_the_portal_is_sent_again(
    sim: Simulator, make_client: Factory
) -> None:
    client = make_client(transport=LoseResponse(after=False))

    result = create(client, 3, "TO-2")

    assert (result.outcome, result.attempts) == (WriteOutcome.APPLIED, 2)
    # The portal saw: the check (two pages) and then the only POST that reached it.
    assert sim.calls(3) == [("GET", None, 200), ("GET", None, 200), ("POST", "TO-2", 201)]
    assert [x["sku"] for x in sim.listings(3)].count("TO-2") == 1


def test_slow_portal_leaves_the_post_ambiguous_and_never_resends_it(
    sim: Simulator, make_client: Factory
) -> None:
    sim.reset(failures={"delay_ms": 400})  # every request takes 0.4s
    client = make_client(
        timeout_seconds=0.15, retry=RetryPolicy(max_attempts=2, backoff_base_seconds=0.01)
    )

    started = time.monotonic()
    with pytest.raises(AmbiguousWriteError) as caught:
        create(client, 1, "SLOW-1")
    elapsed = time.monotonic() - started

    assert caught.value.code == "timeout"  # the check timed out as well
    assert elapsed < 2  # bounded: 1 POST + 2 GETs, 0.15s each
    time.sleep(1)  # let the simulator finish the requests the client gave up on
    posts = [c for c in sim.calls(1) if c[0] == "POST"]
    assert posts == [("POST", "SLOW-1", 201)]  # applied, and sent only once
