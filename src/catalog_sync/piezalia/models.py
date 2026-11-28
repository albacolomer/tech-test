"""What the Piezalia API returns, parsed and typed."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict


class Listing(BaseModel):
    """A listing as the portal reports it. ``sku`` is None for listings published by
    hand in the portal: those are not ours."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    listing_id: str
    account: int
    sku: str | None
    title: str
    price: Decimal  # the portal sends "12.50"
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @property
    def sort_key(self) -> tuple[AwareDatetime, int, str]:
        """Oldest first: creation time, then the numeric part of the id ("L9" < "L10")."""
        digits = "".join(ch for ch in self.listing_id if ch.isdigit())
        return (self.created_at, int(digits) if digits else 0, self.listing_id)


class ListingPage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    items: list[Listing]
    page: int
    next_page: int | None


class WriteOutcome(StrEnum):
    APPLIED = "applied"
    # POST whose response was lost (504 / timeout); the listing was found afterwards.
    RECOVERED = "recovered"
    # DELETE answered 404: the listing is not there (often an earlier attempt's work).
    ALREADY_DELETED = "already_deleted"


@dataclass(frozen=True, slots=True)
class WriteResult:
    outcome: WriteOutcome
    listing: Listing | None  # the created or updated listing; None for deletions
    attempts: int  # write requests sent (verification reads not included)
