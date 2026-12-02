"""PiezaliaClient against an in-memory fake portal (httpx.MockTransport): every error
path and retry decision, with no network and no real sleeping."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
from typing import Any

import httpx
import pytest

from catalog_sync.accounts import Account
from catalog_sync.piezalia import (
    AccountUnavailableError,
    AmbiguousWriteError,
    InvalidRequestError,
    ListingNotFoundError,
    PiezaliaClient,
    RetriesExhaustedError,
    RetryPolicy,
    UnexpectedResponseError,
    WriteOutcome,
)

ACCOUNTS = {i: Account(i, f"tok-{i}") for i in (1, 2)}
NO_JITTER = RetryPolicy(jitter=False)


@dataclass
class Failure:
    method: str
    status: int | None = None  # respond with this status...
    exc: type[httpx.TransportError] | None = None  # ...or raise this
    apply: bool = False  # process the request first (the write happens), then fail
    headers: dict[str, str] = field(default_factory=dict)


class FakePortal:
    """Just enough of Piezalia: bearer auth, pages, listings, injected failures."""

    def __init__(self, page_size: int = 2) -> None:
        self.page_size = page_size
        self.listings: dict[str, dict[str, Any]] = {}
        self.next_id = 1
        self.failures: list[Failure] = []
        self.requests: list[httpx.Request] = []

    def add(self, account: int, sku: str | None, title: str = "Pieza", price: str = "10.00") -> str:
        listing_id = f"L{self.next_id}"
        self.next_id += 1
        stamp = (datetime(2026, 11, 28, tzinfo=UTC) + timedelta(seconds=self.next_id)).isoformat()
        self.listings[listing_id] = {
            "listing_id": listing_id,
            "account": account,
            "sku": sku,
            "title": title,
            "price": price,
            "created_at": stamp,
            "updated_at": stamp,
        }
        return listing_id

    def fail(self, method: str, *failures: int | type[httpx.TransportError], **kw: Any) -> None:
        for failure in failures:
            if isinstance(failure, int):
                self.failures.append(Failure(method, status=failure, **kw))
            else:
                self.failures.append(Failure(method, exc=failure, **kw))

    def calls(self, method: str | None = None) -> list[str]:
        return [
            f"{r.method} {r.url.path}{'?' + r.url.query.decode() if r.url.query else ''}"
            for r in self.requests
            if method is None or r.method == method
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        failure = next((f for f in self.failures if f.method == request.method), None)
        if failure is not None:
            self.failures.remove(failure)
            if not failure.apply:
                return self._fail(failure, request)
        response = self._process(request)
        if failure is not None:
            return self._fail(failure, request)
        return response

    def _fail(self, failure: Failure, request: httpx.Request) -> httpx.Response:
        if failure.exc is not None:
            raise failure.exc("injected", request=request)
        assert failure.status is not None
        codes = {429: "rate_limited", 503: "unavailable", 504: "gateway_timeout"}
        body = {"error": codes.get(failure.status, "boom"), "detail": "injected"}
        return httpx.Response(failure.status, json=body, headers=failure.headers)

    def _process(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        account = int(parts[1])
        if request.headers.get("Authorization") != f"Bearer tok-{account}":
            return httpx.Response(401, json={"error": "invalid_token", "detail": "bad"})
        if request.method == "GET":
            mine = [x for x in self.listings.values() if x["account"] == account]
            page = int(request.url.params["page"])
            start = (page - 1) * self.page_size
            more = start + self.page_size < len(mine)
            body = {
                "items": mine[start : start + self.page_size],
                "page": page,
                "next_page": page + 1 if more else None,
            }
            return httpx.Response(200, json=body)
        payload = json.loads(request.content) if request.content else {}
        if request.method == "POST":
            listing_id = self.add(account, payload["sku"], payload["title"], payload["price"])
            return httpx.Response(201, json=self.listings[listing_id])
        listing = self.listings.get(parts[3])
        if listing is None or listing["account"] != account:
            return httpx.Response(404, json={"error": "listing_not_found", "detail": "gone"})
        if request.method == "PUT":
            listing.update(title=payload["title"], price=payload["price"])
            return httpx.Response(200, json=listing)
        del self.listings[parts[3]]
        return httpx.Response(204)


@pytest.fixture
def portal() -> FakePortal:
    return FakePortal()


@pytest.fixture
def sleeps() -> list[float]:
    return []


def make_client(
    portal: FakePortal,
    sleeps: list[float],
    *,
    retry: RetryPolicy = NO_JITTER,
    handler: Any = None,
) -> PiezaliaClient:
    return PiezaliaClient(
        "http://portal",
        ACCOUNTS,
        retry=retry,
        transport=httpx.MockTransport(handler or portal.handler),
        sleep=sleeps.append,
    )


@pytest.fixture
def client(portal: FakePortal, sleeps: list[float]) -> PiezaliaClient:
    return make_client(portal, sleeps)


def create(client: PiezaliaClient, sku: str = "SKU1", **kw: Any) -> Any:
    return client.create_listing(1, sku=sku, title="Faro", price=Decimal("12.50"), **kw)


# ------------------------------------------------------------------------------ reading


def test_lists_every_page_with_the_account_token(
    client: PiezaliaClient, portal: FakePortal
) -> None:
    ids = [portal.add(1, f"S{i}") for i in range(5)]
    portal.add(1, None, "Publicado a mano")
    portal.add(2, "OTHER")

    listings = client.list_listings(1)

    assert [x.listing_id for x in listings] == [*ids, "L6"]
    assert portal.calls() == [f"GET /accounts/1/listings?page={n}" for n in (1, 2, 3)]
    assert {r.headers["Authorization"] for r in portal.requests} == {"Bearer tok-1"}
    first, manual = listings[0], listings[-1]
    assert (first.sku, first.price, first.created_at.tzinfo is not None) == (
        "S0",
        Decimal("10.00"),
        True,
    )
    assert manual.sku is None


def test_empty_account_is_one_request(client: PiezaliaClient, portal: FakePortal) -> None:
    assert client.list_listings(2) == []
    assert portal.calls() == ["GET /accounts/2/listings?page=1"]


def page(items: list[dict[str, Any]], number: int, next_page: int | None) -> httpx.Response:
    return httpx.Response(200, json={"items": items, "page": number, "next_page": next_page})


def test_an_item_repeated_across_pages_is_kept_once(
    portal: FakePortal, sleeps: list[float]
) -> None:
    portal.add(1, "A")
    portal.add(1, "B")
    a, b = portal.listings["L1"], portal.listings["L2"]

    def handler(request: httpx.Request) -> httpx.Response:
        n = int(request.url.params["page"])
        return page([a, b], 1, 2) if n == 1 else page([b], 2, None)

    listings = make_client(portal, sleeps, handler=handler).list_listings(1)

    assert [x.listing_id for x in listings] == ["L1", "L2"]


@pytest.mark.parametrize(
    "response",
    [
        page([], 1, 1),  # next page is not after this one: would loop forever
        page([], 2, None),  # not the page asked for
        httpx.Response(200, json={"items": "nope"}),
        httpx.Response(200, content=b"<html>"),
        page([{"listing_id": "L1", "account": 1, "sku": "A", "title": "T", "price": "x"}], 1, None),
    ],
    ids=["looping", "wrong page", "bad items", "not json", "bad listing"],
)
def test_malformed_pages_are_unexpected(
    portal: FakePortal, sleeps: list[float], response: httpx.Response
) -> None:
    client = make_client(portal, sleeps, handler=lambda request: response)

    with pytest.raises(UnexpectedResponseError):
        client.list_listings(1)


def test_a_listing_from_another_account_is_unexpected(
    portal: FakePortal, sleeps: list[float]
) -> None:
    portal.add(2, "A")
    other = portal.listings["L1"]
    client = make_client(portal, sleeps, handler=lambda request: page([other], 1, None))

    with pytest.raises(UnexpectedResponseError, match="es de la cuenta 2"):
        client.list_listings(1)


# ---------------------------------------------------------------------------- writing


def test_create_update_delete(client: PiezaliaClient, portal: FakePortal) -> None:
    created = create(client)
    assert (created.outcome, created.attempts) == (WriteOutcome.APPLIED, 1)
    assert created.listing is not None
    assert json.loads(portal.requests[0].content) == {
        "sku": "SKU1",
        "title": "Faro",
        "price": "12.50",  # a string, never a float
    }

    updated = client.update_listing(
        1, created.listing.listing_id, title="Faro nuevo", price=Decimal("9.5")
    )
    assert updated.listing is not None
    assert (updated.listing.title, json.loads(portal.requests[1].content)["price"]) == (
        "Faro nuevo",
        "9.5",  # not rounded: the portal decides what is valid
    )

    deleted = client.delete_listing(1, created.listing.listing_id)
    assert (deleted.outcome, deleted.listing, deleted.attempts) == (WriteOutcome.APPLIED, None, 1)
    assert portal.listings == {}


def test_listing_ids_are_escaped_in_paths(client: PiezaliaClient, portal: FakePortal) -> None:
    client.delete_listing(1, "L1/../2")

    assert portal.requests[0].url.raw_path == b"/accounts/1/listings/L1%2F..%2F2"


def test_deleting_a_missing_listing_counts_as_done(
    client: PiezaliaClient, portal: FakePortal
) -> None:
    result = client.delete_listing(1, "L404")

    assert (result.outcome, result.attempts) == (WriteOutcome.ALREADY_DELETED, 1)


def test_updating_a_missing_listing_fails(client: PiezaliaClient, portal: FakePortal) -> None:
    with pytest.raises(ListingNotFoundError) as caught:
        client.update_listing(1, "L404", title="T", price=Decimal("1"))

    assert (caught.value.status, caught.value.code, caught.value.attempts) == (
        404,
        "listing_not_found",
        1,
    )


# ------------------------------------------------------------------- final errors


@pytest.mark.parametrize(
    ("status", "code", "error"),
    [
        (401, "token_expired", AccountUnavailableError),
        (401, "invalid_token", AccountUnavailableError),
        (404, "account_not_found", AccountUnavailableError),
        (422, "validation", InvalidRequestError),
        (400, "bad_request", UnexpectedResponseError),
        (404, "not_found", UnexpectedResponseError),
    ],
)
def test_final_errors_are_never_retried(
    portal: FakePortal, sleeps: list[float], status: int, code: str, error: type[Exception]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        portal.requests.append(request)
        return httpx.Response(status, json={"error": code, "detail": "nope"})

    client = make_client(portal, sleeps, handler=handler)

    with pytest.raises(error) as caught:
        create(client)

    assert len(portal.requests) == 1
    assert sleeps == []
    assert getattr(caught.value, "code", None) == code


def test_an_account_without_token_sends_nothing(client: PiezaliaClient, portal: FakePortal) -> None:
    with pytest.raises(AccountUnavailableError) as caught:
        client.list_listings(9)

    assert caught.value.code == "no_token"
    assert portal.requests == []


def test_tokens_never_appear_in_errors_or_logs(
    portal: FakePortal, sleeps: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    portal.fail("GET", 503, 503, 503, 503, 503)
    client = make_client(portal, sleeps)

    with pytest.raises(RetriesExhaustedError) as caught:
        client.list_listings(1)

    assert "tok-1" not in str(caught.value)
    assert "tok-1" not in caplog.text
    assert "retrying" in caplog.text


# ---------------------------------------------------------------- transient errors


def test_429_waits_for_retry_after(
    client: PiezaliaClient, portal: FakePortal, sleeps: list[float]
) -> None:
    portal.fail("GET", 429, headers={"Retry-After": "3"})

    assert client.list_listings(1) == []
    assert sleeps == [3.0]
    assert len(portal.requests) == 2


def test_429_on_post_is_retried_without_checking(
    client: PiezaliaClient, portal: FakePortal, sleeps: list[float]
) -> None:
    portal.fail("POST", 429, headers={"Retry-After": "1"})

    result = create(client)

    assert (result.outcome, result.attempts) == (WriteOutcome.APPLIED, 2)
    assert portal.calls("GET") == []  # nothing was applied: no need to look
    assert len(portal.listings) == 1


def test_retry_after_as_http_date(
    client: PiezaliaClient, portal: FakePortal, sleeps: list[float]
) -> None:
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    portal.fail("GET", 429, headers={"Retry-After": when})

    client.list_listings(1)

    assert 25 < sleeps[0] <= 30


def test_429_without_retry_after_backs_off(
    client: PiezaliaClient, portal: FakePortal, sleeps: list[float]
) -> None:
    portal.fail("GET", 429, headers={"Retry-After": "soon"})

    client.list_listings(1)

    assert sleeps == [0.5]


def test_a_retry_after_too_long_is_not_waited_for(
    client: PiezaliaClient, portal: FakePortal, sleeps: list[float]
) -> None:
    portal.fail("GET", 429, headers={"Retry-After": "3600"})

    with pytest.raises(RetriesExhaustedError, match="Retry-After de 3600s"):
        client.list_listings(1)

    assert sleeps == []


def test_503_backs_off_exponentially_until_success(
    client: PiezaliaClient, portal: FakePortal, sleeps: list[float]
) -> None:
    portal.fail("POST", 503, 503, 503, 503)

    result = create(client)

    assert (result.outcome, result.attempts) == (WriteOutcome.APPLIED, 5)
    assert sleeps == [0.5, 1.0, 2.0, 4.0]
    assert portal.calls("GET") == []  # 503: nothing applied, nothing to check
    assert len(portal.listings) == 1


def test_503_retries_are_bounded(
    client: PiezaliaClient, portal: FakePortal, sleeps: list[float]
) -> None:
    portal.fail("POST", 503, 503, 503, 503, 503)

    with pytest.raises(RetriesExhaustedError) as caught:
        create(client)

    assert (caught.value.attempts, caught.value.status, caught.value.code) == (
        5,
        503,
        "unavailable",
    )
    assert len(sleeps) == 4  # no wait after the last attempt
    assert portal.listings == {}


def test_backoff_is_capped_and_jittered() -> None:
    policy = RetryPolicy(backoff_base_seconds=1, backoff_max_seconds=3)

    assert [policy.backoff(n, lambda: 1.0) for n in (1, 2, 3, 4)] == [1, 2, 3, 3]
    assert [policy.backoff(n, lambda: 0.0) for n in (1, 2, 3)] == [0.5, 1, 1.5]


def test_a_get_that_times_out_is_retried(
    client: PiezaliaClient, portal: FakePortal, sleeps: list[float]
) -> None:
    portal.fail("GET", httpx.ReadTimeout)

    assert client.list_listings(1) == []
    assert len(portal.requests) == 2


def test_a_post_that_could_not_connect_is_retried_without_checking(
    client: PiezaliaClient, portal: FakePortal
) -> None:
    portal.fail("POST", httpx.ConnectError)

    result = create(client)

    assert (result.outcome, result.attempts) == (WriteOutcome.APPLIED, 2)
    assert portal.calls("GET") == []


# ------------------------------------------------------- ambiguous writes: POST


@pytest.mark.parametrize("failure", [504, httpx.ReadTimeout, httpx.RemoteProtocolError])
def test_lost_post_that_was_applied_is_found_not_resent(
    client: PiezaliaClient, portal: FakePortal, failure: Any
) -> None:
    portal.fail("POST", failure, apply=True)

    result = create(client)

    assert (result.outcome, result.attempts) == (WriteOutcome.RECOVERED, 1)
    assert len(portal.calls("POST")) == 1  # never sent twice
    assert portal.calls("GET") == ["GET /accounts/1/listings?page=1"]
    assert result.listing is not None
    assert (result.listing.listing_id, result.listing.sku) == ("L1", "SKU1")
    assert len(portal.listings) == 1


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (504, 504, "gateway_timeout"),
        (httpx.ReadTimeout, None, "timeout"),
        (httpx.RemoteProtocolError, None, "connection_lost"),
    ],
)
def test_lost_post_not_found_is_ambiguous_and_never_resent(
    client: PiezaliaClient,
    portal: FakePortal,
    sleeps: list[float],
    failure: Any,
    status: int | None,
    code: str,
) -> None:
    portal.fail("POST", failure)  # not applied (yet): the re-read does not show it

    with pytest.raises(AmbiguousWriteError, match="no aparece al releer") as caught:
        create(client)

    # The portal may still apply it after our read: a second POST could duplicate it.
    assert [r.method for r in portal.requests] == ["POST", "GET"]
    assert (caught.value.attempts, caught.value.status, caught.value.code) == (1, status, code)
    assert sleeps == []
    assert portal.listings == {}


def test_lost_post_after_retryable_failures_is_ambiguous_on_that_attempt(
    client: PiezaliaClient, portal: FakePortal, sleeps: list[float]
) -> None:
    portal.fail("POST", httpx.ConnectError, 503, 504)  # never left, nothing applied, lost

    with pytest.raises(AmbiguousWriteError) as caught:
        create(client)

    assert [r.method for r in portal.requests] == ["POST", "POST", "POST", "GET"]
    assert caught.value.attempts == 3
    assert sleeps == [0.5, 1.0]


def test_existing_listings_with_the_sku_are_not_mistaken_for_the_new_one(
    client: PiezaliaClient, portal: FakePortal
) -> None:
    old = portal.add(1, "SKU1")
    portal.fail("POST", 504)  # not applied

    with pytest.raises(AmbiguousWriteError):
        create(client, known_listing_ids={old})

    assert len(portal.calls("POST")) == 1


def test_existing_listings_with_the_sku_are_skipped_when_recovering(
    client: PiezaliaClient, portal: FakePortal
) -> None:
    old = portal.add(1, "SKU1")
    portal.fail("POST", 504, apply=True)

    result = create(client, known_listing_ids={old})

    assert result.outcome is WriteOutcome.RECOVERED
    assert result.listing is not None and result.listing.listing_id == "L2"


def test_lost_post_found_twice_returns_the_newest(
    client: PiezaliaClient, portal: FakePortal
) -> None:
    # An earlier uncertain POST that the portal applied after this run read the account
    # (so it is not known), and this one, lost and applied too.
    portal.add(1, "SKU1")
    portal.fail("POST", 504, apply=True)

    result = create(client)

    assert result.outcome is WriteOutcome.RECOVERED
    assert result.listing is not None and result.listing.listing_id == "L2"


def test_lost_post_that_cannot_be_checked_is_ambiguous(
    portal: FakePortal, sleeps: list[float]
) -> None:
    portal.fail("POST", 504, apply=True)
    portal.fail("GET", 503, 503)
    client = make_client(portal, sleeps, retry=RetryPolicy(max_attempts=2, jitter=False))

    with pytest.raises(AmbiguousWriteError) as caught:
        create(client)

    assert len(portal.calls("POST")) == 1  # unknown outcome: never re-sent
    assert caught.value.attempts == 1
    assert isinstance(caught.value.__cause__, RetriesExhaustedError)


# ------------------------------------------------- ambiguous writes: PUT, DELETE


def test_put_after_504_is_retried(client: PiezaliaClient, portal: FakePortal) -> None:
    listing_id = portal.add(1, "SKU1")
    portal.fail("PUT", 504, apply=True)

    result = client.update_listing(1, listing_id, title="Nuevo", price=Decimal("5.00"))

    assert (result.outcome, result.attempts) == (WriteOutcome.APPLIED, 2)
    assert portal.listings[listing_id]["title"] == "Nuevo"


def test_put_that_may_have_been_applied_stays_ambiguous(
    client: PiezaliaClient, portal: FakePortal
) -> None:
    listing_id = portal.add(1, "SKU1")
    portal.fail("PUT", 504, 503, 503, 503, 503)  # later failures do not clear the doubt

    with pytest.raises(AmbiguousWriteError) as caught:
        client.update_listing(1, listing_id, title="Nuevo", price=Decimal("5.00"))

    assert caught.value.attempts == 5


def test_delete_after_504_that_was_applied_ends_already_deleted(
    client: PiezaliaClient, portal: FakePortal
) -> None:
    listing_id = portal.add(1, "SKU1")
    portal.fail("DELETE", 504, apply=True)

    result = client.delete_listing(1, listing_id)

    assert (result.outcome, result.attempts) == (WriteOutcome.ALREADY_DELETED, 2)
    assert portal.listings == {}
