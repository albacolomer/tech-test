"""Errors raised by :class:`~catalog_sync.piezalia.client.PiezaliaClient`.

Each class tells the caller what to do next, not just what went wrong:

- :class:`AccountUnavailableError`: stop using this account (401, unknown account).
- :class:`ListingNotFoundError`: the listing is gone; re-read the account.
- :class:`InvalidRequestError`: the portal refused the data (422); retrying won't help.
- :class:`RetriesExhaustedError`: transient failures (429, 503, network) outlasted the
  retry budget. Nothing was applied, as far as the client can tell.
- :class:`AmbiguousWriteError`: a write may or may not have been applied, and it
  could not be confirmed (for a POST: the re-read did not show it, or failed). It is
  not re-sent. Re-read the account before deciding anything.
- :class:`UnexpectedResponseError`: the portal answered something the API does not
  describe (unknown status, malformed body).
"""

from __future__ import annotations


class PiezaliaError(Exception):
    def __init__(
        self,
        message: str,
        *,
        account_id: int,
        method: str,
        path: str,
        status: int | None = None,
        code: str | None = None,
        detail: str | None = None,
        attempts: int = 0,
    ) -> None:
        super().__init__(message)
        self.account_id = account_id
        self.method = method
        self.path = path
        self.status = status  # HTTP status of the last response, if any
        self.code = code  # the API's "error" field, or our own for transport errors
        self.detail = detail
        self.attempts = attempts

    def __str__(self) -> str:
        parts = [f"{self.method} {self.path}: {self.args[0]}"]
        if self.status is not None:
            parts.append(f"HTTP {self.status}")
        if self.code:
            parts.append(self.code)
        if self.detail:
            parts.append(repr(self.detail))
        return " | ".join(parts)


class AccountUnavailableError(PiezaliaError):
    """401 (``token_expired``, ``invalid_token``), 404 ``account_not_found``, or no token
    configured. Not retried: it needs a person (renew the token, fix accounts.csv)."""


class ListingNotFoundError(PiezaliaError):
    """404 ``listing_not_found`` on PUT (DELETE treats it as already deleted)."""


class InvalidRequestError(PiezaliaError):
    """422 ``validation``: nothing was applied, and the same request will fail again."""


class RetriesExhaustedError(PiezaliaError):
    """429 / 503 / connection failures until the retry budget ran out."""


class AmbiguousWriteError(PiezaliaError):
    """A write got a 504 or timed out, and whether it was applied is unknown. For a
    POST, also when the re-read does not show it: the portal may apply it later."""


class UnexpectedResponseError(PiezaliaError):
    """A status or body the API does not describe."""
