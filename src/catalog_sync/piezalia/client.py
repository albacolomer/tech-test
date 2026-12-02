"""HTTP client for the Piezalia API: authentication, pagination, typed errors, and
retries that never risk applying a write twice.

Retry rules, from the API's own error table:

- 429: nothing applied. Wait ``Retry-After`` and retry (any method).
- 503, or the request never left (connection refused, pool timeout): nothing
  applied. Exponential backoff and retry (any method).
- 504, other 5xx, a timeout or a dropped connection after sending: a write *may* have
  been applied. GET, PUT and DELETE are idempotent, so they are retried; a DELETE
  that then gets 404 was done by the earlier attempt. A POST is never sent again:
  the API has no idempotency key and accepts duplicate skus, so a second POST could
  publish the same piece twice. The account is re-read instead: if a new listing
  with the sku is there, that listing is the result; if not, the outcome stays
  unknown (:class:`AmbiguousWriteError`), because the portal may still apply the
  first POST after our read. The next sync re-reads the account and decides.
- 401, 404 ``account_not_found``, 422: final, never retried.

The client knows nothing about the catalog, the planner or the database.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any, Self
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError

from catalog_sync.accounts import Account
from catalog_sync.piezalia.errors import (
    AccountUnavailableError,
    AmbiguousWriteError,
    InvalidRequestError,
    ListingNotFoundError,
    PiezaliaError,
    RetriesExhaustedError,
    UnexpectedResponseError,
)
from catalog_sync.piezalia.models import Listing, ListingPage, WriteOutcome, WriteResult

log = logging.getLogger(__name__)

MAX_PAGES = 10_000  # a portal that never says "last page" must not loop forever


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 5  # per request, the first one included
    backoff_base_seconds: float = 0.5  # 0.5, 1, 2, 4... (with jitter: 50-100% of it)
    backoff_max_seconds: float = 8.0
    # A longer Retry-After is not waited for: the request fails (retried next run).
    max_retry_after_seconds: float = 60.0
    jitter: bool = True

    def backoff(self, retry_number: int, rand: Callable[[], float]) -> float:
        exponential = self.backoff_base_seconds * float(2 ** (retry_number - 1))
        delay = min(self.backoff_max_seconds, exponential)
        return delay * (0.5 + rand() / 2) if self.jitter else delay


@dataclass(frozen=True, slots=True)
class _Transient:
    """A failed attempt that may be retried."""

    message: str
    status: int | None
    code: str | None
    detail: str | None
    ambiguous: bool  # a write that may have been applied
    retry_after: float | None = None


@dataclass(frozen=True, slots=True)
class _Done:
    response: httpx.Response | None
    recovered: Listing | None  # set instead of response when a lost POST was found
    attempts: int


class PiezaliaClient:
    def __init__(
        self,
        base_url: str,
        accounts: Mapping[int, Account],
        *,
        timeout_seconds: float = 30.0,
        retry: RetryPolicy | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rand: Callable[[], float] = random.random,
    ) -> None:
        self._accounts = dict(accounts)
        self._retry = retry or RetryPolicy()
        self._sleep = sleep
        self._rand = rand
        self._http = httpx.Client(
            base_url=base_url,
            timeout=timeout_seconds,
            transport=transport,
            headers={"User-Agent": "catalog-sync"},
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # --------------------------------------------------------------------- operations

    def list_listings(self, account_id: int) -> list[Listing]:
        """Every listing in the account, manual ones (``sku=None``) included, in the
        order the portal pages them."""
        path = _listings_path(account_id)
        listings: dict[str, Listing] = {}
        page = 1
        for _ in range(MAX_PAGES):
            done = self._request(account_id, "GET", path, expected=200, params={"page": page})
            parsed = self._parse(ListingPage, done, account_id, "GET", path)
            if parsed.page != page or (parsed.next_page is not None and parsed.next_page <= page):
                raise self._unexpected(
                    f"paginación incoherente: pedida {page}, recibida {parsed.page}, "
                    f"siguiente {parsed.next_page}",
                    account_id,
                    "GET",
                    path,
                    done.attempts,
                )
            for item in parsed.items:
                if item.account != account_id:
                    raise self._unexpected(
                        f"el anuncio {item.listing_id} es de la cuenta {item.account}",
                        account_id,
                        "GET",
                        path,
                        done.attempts,
                    )
                # Offset pages can repeat an item if the account changes while paging.
                listings.setdefault(item.listing_id, item)
            if parsed.next_page is None:
                return list(listings.values())
            page = parsed.next_page
        raise self._unexpected(f"más de {MAX_PAGES} páginas", account_id, "GET", path, MAX_PAGES)

    def create_listing(
        self,
        account_id: int,
        *,
        sku: str,
        title: str,
        price: Decimal,
        known_listing_ids: Collection[str] = (),
    ) -> WriteResult:
        """Publish a listing. If the response is lost after sending (504, timeout), the
        POST is never sent again. The account is re-read and a listing with this ``sku``
        (not in ``known_listing_ids``, the ones that existed before) is taken as the one
        created (``RECOVERED``). If there is none, or the account cannot be read, raises
        :class:`AmbiguousWriteError`: the portal may still apply it, and the next sync,
        reading the account again, decides whether to create it. A request that never
        left (connection refused) is retried as usual."""
        path = _listings_path(account_id)
        known = frozenset(known_listing_ids)

        def find_created(lost: _Transient, attempt: int) -> Listing:
            log.warning("POST %s sku=%s: response lost; checking whether it was created", path, sku)
            try:
                listings = self.list_listings(account_id)
            except PiezaliaError as exc:
                raise AmbiguousWriteError(
                    "la respuesta se perdió y no se pudo comprobar si el anuncio se creó",
                    account_id=account_id,
                    method="POST",
                    path=path,
                    status=exc.status,
                    code=exc.code,
                    detail=str(exc),
                    attempts=attempt,
                ) from exc
            created = [x for x in listings if x.sku == sku and x.listing_id not in known]
            if not created:
                log.warning(
                    "POST %s sku=%s: not in the account yet; left uncertain, not sent again",
                    path,
                    sku,
                )
                raise AmbiguousWriteError(
                    "la respuesta se perdió y el anuncio no aparece al releer la cuenta; "
                    "no se reenvía (puede aplicarse después)",
                    account_id=account_id,
                    method="POST",
                    path=path,
                    status=lost.status,
                    code=lost.code,
                    detail=lost.detail,
                    attempts=attempt,
                )
            # More than one: an earlier uncertain POST applied after this run read the
            # account. The newest is this one; the planner keeps the oldest next run.
            newest = max(created, key=lambda x: x.sort_key)
            log.info("POST %s sku=%s: it was created as %s", path, sku, newest.listing_id)
            return newest

        body = {"sku": sku, "title": title, "price": _price(price)}
        done = self._request(
            account_id, "POST", path, expected=201, body=body, recover=find_created
        )
        if done.recovered is not None:
            return WriteResult(WriteOutcome.RECOVERED, done.recovered, done.attempts)
        listing = self._parse(Listing, done, account_id, "POST", path)
        return WriteResult(WriteOutcome.APPLIED, listing, done.attempts)

    def update_listing(
        self, account_id: int, listing_id: str, *, title: str, price: Decimal
    ) -> WriteResult:
        """Replace title and price. Raises :class:`ListingNotFoundError` if it is gone."""
        path = _listing_path(account_id, listing_id)
        body = {"title": title, "price": _price(price)}
        done = self._request(account_id, "PUT", path, expected=200, body=body)
        listing = self._parse(Listing, done, account_id, "PUT", path)
        return WriteResult(WriteOutcome.APPLIED, listing, done.attempts)

    def delete_listing(self, account_id: int, listing_id: str) -> WriteResult:
        """Delete a listing. Already gone (404) counts as done."""
        path = _listing_path(account_id, listing_id)
        try:
            done = self._request(account_id, "DELETE", path, expected=204)
        except ListingNotFoundError as exc:
            return WriteResult(WriteOutcome.ALREADY_DELETED, None, exc.attempts)
        return WriteResult(WriteOutcome.APPLIED, None, done.attempts)

    # ---------------------------------------------------------------------- transport

    def _request(
        self,
        account_id: int,
        method: str,
        path: str,
        *,
        expected: int,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        recover: Callable[[_Transient, int], Listing] | None = None,
    ) -> _Done:
        """Send with retries. ``recover`` resolves a POST whose outcome is unknown: it
        returns the listing created, or raises; the POST is never sent again."""
        policy = self._retry
        maybe_applied = False  # some attempt of this write may have been applied
        attempt = 0
        while True:
            attempt += 1
            outcome = self._attempt(account_id, method, path, expected, body, params, attempt)
            if isinstance(outcome, httpx.Response):
                return _Done(outcome, None, attempt)
            if outcome.ambiguous:
                if recover is not None:
                    return _Done(None, recover(outcome, attempt), attempt)
                maybe_applied = True

            if attempt >= policy.max_attempts:
                raise self._exhausted(outcome, maybe_applied, account_id, method, path, attempt)
            wait = self._wait(outcome, attempt, account_id, method, path)
            log.warning(
                "%s %s: %s; retrying in %.2fs (attempt %d/%d)",
                method,
                path,
                outcome.code or outcome.message,
                wait,
                attempt + 1,
                policy.max_attempts,
            )
            self._sleep(wait)

    def _attempt(
        self,
        account_id: int,
        method: str,
        path: str,
        expected: int,
        body: dict[str, Any] | None,
        params: dict[str, Any] | None,
        attempt: int,
    ) -> httpx.Response | _Transient:
        """One request. Returns the response, a retryable failure, or raises."""
        write = method != "GET"
        headers = {"Authorization": f"Bearer {self._token(account_id, method, path)}"}
        try:
            response = self._http.request(method, path, json=body, params=params, headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # The request never reached the portal.
            return _Transient("no se pudo conectar", None, "connect_failed", repr(exc), False)
        except httpx.LocalProtocolError as exc:
            return _Transient("petición no enviada", None, "connect_failed", repr(exc), False)
        except httpx.TimeoutException as exc:
            return _Transient("sin respuesta a tiempo", None, "timeout", repr(exc), write)
        except httpx.TransportError as exc:  # read/write error, connection dropped
            return _Transient("conexión interrumpida", None, "connection_lost", repr(exc), write)

        status = response.status_code
        if status == expected:
            return response
        code, detail = _error_body(response)
        context: dict[str, Any] = {
            "account_id": account_id,
            "method": method,
            "path": path,
            "status": status,
            "code": code,
            "detail": detail,
            "attempts": attempt,
        }
        if status == 401:
            raise AccountUnavailableError("la cuenta no acepta el token", **context)
        if status == 404 and code == "account_not_found":
            raise AccountUnavailableError("la cuenta no existe en el portal", **context)
        if status == 404 and code == "listing_not_found":
            raise ListingNotFoundError("el anuncio no existe en la cuenta", **context)
        if status == 422:
            raise InvalidRequestError("el portal rechazó los datos", **context)
        if status == 429:
            retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
            return _Transient("demasiadas peticiones", status, code, detail, False, retry_after)
        if status == 503:
            return _Transient("portal no disponible", status, code, detail, False)
        if status >= 500:  # 504 and anything else: the write may have happened
            return _Transient("el portal no respondió a tiempo", status, code, detail, write)
        raise UnexpectedResponseError("respuesta inesperada", **context)

    def _wait(
        self, outcome: _Transient, attempt: int, account_id: int, method: str, path: str
    ) -> float:
        if outcome.retry_after is None:
            return self._retry.backoff(attempt, self._rand)
        if outcome.retry_after > self._retry.max_retry_after_seconds:
            raise RetriesExhaustedError(
                f"Retry-After de {outcome.retry_after:.0f}s supera el máximo de "
                f"{self._retry.max_retry_after_seconds:.0f}s",
                account_id=account_id,
                method=method,
                path=path,
                status=outcome.status,
                code=outcome.code,
                detail=outcome.detail,
                attempts=attempt,
            )
        return outcome.retry_after

    def _token(self, account_id: int, method: str, path: str) -> str:
        account = self._accounts.get(account_id)
        if account is None:
            raise AccountUnavailableError(
                "no hay token para esta cuenta en accounts.csv",
                account_id=account_id,
                method=method,
                path=path,
                code="no_token",
            )
        return account.token

    # ------------------------------------------------------------------------ helpers

    @staticmethod
    def _exhausted(
        outcome: _Transient,
        maybe_applied: bool,
        account_id: int,
        method: str,
        path: str,
        attempts: int,
    ) -> PiezaliaError:
        error_class = AmbiguousWriteError if maybe_applied else RetriesExhaustedError
        suffix = " (puede haberse aplicado)" if maybe_applied else ""
        return error_class(
            f"{outcome.message} tras {attempts} intentos{suffix}",
            account_id=account_id,
            method=method,
            path=path,
            status=outcome.status,
            code=outcome.code,
            detail=outcome.detail,
            attempts=attempts,
        )

    @staticmethod
    def _unexpected(
        message: str, account_id: int, method: str, path: str, attempts: int
    ) -> UnexpectedResponseError:
        return UnexpectedResponseError(
            message, account_id=account_id, method=method, path=path, attempts=attempts
        )

    def _parse[M: BaseModel](
        self, model: type[M], done: _Done, account_id: int, method: str, path: str
    ) -> M:
        assert done.response is not None
        try:
            return model.model_validate_json(done.response.content)
        except ValidationError as exc:
            raise self._unexpected(
                f"cuerpo de respuesta inválido: {exc.error_count()} errores",
                account_id,
                method,
                path,
                done.attempts,
            ) from exc


def _listings_path(account_id: int) -> str:
    return f"/accounts/{account_id}/listings"


def _listing_path(account_id: int, listing_id: str) -> str:
    return f"/accounts/{account_id}/listings/{quote(listing_id, safe='')}"


def _price(price: Decimal) -> str:
    """Sent as a string, never a float. Not rounded: the portal rejects > 2 decimals."""
    return format(price, "f")


def _error_body(response: httpx.Response) -> tuple[str | None, str | None]:
    try:
        body = response.json()
    except ValueError:
        return None, response.text[:200] or None
    if not isinstance(body, dict):
        return None, None
    code, detail = body.get("error"), body.get("detail")
    return (
        code if isinstance(code, str) else None,
        detail if isinstance(detail, str) else None,
    )


def _retry_after_seconds(value: str | None) -> float | None:
    """``Retry-After`` as seconds (a number, or an HTTP date). None if absent or invalid."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())
