"""What the feed parser returns. Plain immutable data: no I/O, no database."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from catalog_sync.enums import RejectionReason


class RowErrorCode(StrEnum):
    FIELD_COUNT = "field_count"
    PRODUCT_ID_MISSING = "product_id_missing"
    PRODUCT_ID_INVALID = "product_id_invalid"  # control or invisible characters
    TITLE_MISSING = "title_missing"
    TITLE_INVALID = "title_invalid"  # control characters (line breaks, tabs...)
    PRICE_MISSING = "price_missing"
    PRICE_NOT_A_NUMBER = "price_not_a_number"  # "12,5", "GRATIS", "45.90 €"...
    PRICE_TOO_MANY_DECIMALS = "price_too_many_decimals"  # "24.950"
    PRICE_OUT_OF_RANGE = "price_out_of_range"  # <= 0 or > 99999.99
    STORES_MISSING = "stores_missing"
    STORES_INVALID = "stores_invalid"  # "abc", "1;3", "1||3"
    STORES_UNKNOWN_ACCOUNT = "stores_unknown_account"  # "7", "1|7"
    DUPLICATE_CONFLICT = "duplicate_conflict"  # same product_id, different data


class WarningCode(StrEnum):
    DUPLICATE_IDENTICAL = "duplicate_identical"  # merged into one product
    DUPLICATE_STORE_ID = "duplicate_store_id"  # "1|1": deduplicated
    PRODUCT_ID_WHITESPACE = "product_id_whitespace"  # "  OP971D ": trimmed
    TITLE_REPLACEMENT_CHARACTER = "title_replacement_character"  # "U+FFFD": text lost upstream


# File-level problems that no `--force` can override: the content cannot be trusted
# or read at all. The others (truncation, too many invalid rows) can be forced.
NON_FORCEABLE = frozenset(
    {RejectionReason.UNDECODABLE, RejectionReason.HEADER_MISMATCH, RejectionReason.NO_ROWS}
)


@dataclass(frozen=True, slots=True)
class FeedRow:
    """A valid, normalised product. ``line_no`` is its first line in the file."""

    line_no: int
    product_id: str
    title: str
    price: Decimal
    accounts: tuple[int, ...]  # sorted, no duplicates


@dataclass(frozen=True, slots=True)
class FieldError:
    field: str  # "product_id", "title", "price", "store_id", or "row"
    code: RowErrorCode
    message: str


@dataclass(frozen=True, slots=True)
class RowError:
    """An invalid row. ``product_id`` is set when it is readable: that product is
    still present in the feed (quarantined), so it keeps its last valid data."""

    line_no: int
    product_id: str | None
    raw_fields: tuple[str, ...]
    errors: tuple[FieldError, ...]

    @property
    def codes(self) -> tuple[RowErrorCode, ...]:
        return tuple(error.code for error in self.errors)


@dataclass(frozen=True, slots=True)
class FileIssue:
    code: RejectionReason
    message: str
    line_no: int | None = None

    @property
    def forceable(self) -> bool:
        return self.code not in NON_FORCEABLE


@dataclass(frozen=True, slots=True)
class FeedWarning:
    code: WarningCode
    message: str
    line_nos: tuple[int, ...]
    product_id: str | None = None


@dataclass(frozen=True, slots=True)
class ParsedFeed:
    rows: tuple[FeedRow, ...] = ()  # one per product_id, in file order
    row_errors: tuple[RowError, ...] = ()  # in line order
    warnings: tuple[FeedWarning, ...] = ()
    file_issues: tuple[FileIssue, ...] = ()
    data_rows: int = 0  # records after the header, blank lines excluded
    blank_lines: int = 0
    _ids: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_ids", frozenset(row.product_id for row in self.rows))

    @property
    def invalid_rows(self) -> int:
        return len(self.row_errors)

    @property
    def invalid_ratio(self) -> float:
        return self.invalid_rows / self.data_rows if self.data_rows else 0.0

    @property
    def quarantined_ids(self) -> frozenset[str]:
        """Readable products whose rows are invalid: present, but keep their last data."""
        return frozenset(e.product_id for e in self.row_errors if e.product_id is not None)

    @property
    def present_ids(self) -> frozenset[str]:
        """Every product the feed lists, valid or quarantined. Anything else was removed."""
        return self._ids | self.quarantined_ids

    def is_acceptable(self, *, force: bool = False) -> bool:
        """Whether the file may be imported, judged on the file alone. The import also
        checks how many active products it would remove, which needs the database."""
        if any(not issue.forceable for issue in self.file_issues):
            return False
        return force or not self.file_issues
