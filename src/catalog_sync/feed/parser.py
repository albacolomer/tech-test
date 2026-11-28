"""Parses and validates a feed: the bytes of Rovira's CSV in, a :class:`ParsedFeed` out.

Pure: no database, no network. Two levels of validation (see DECISIONES.md):

- File level: problems that make the whole file untrustworthy (undecodable, wrong
  header, no rows, signs of truncation, too many invalid rows).
- Row level: an invalid row is reported, not fatal. If its ``product_id`` is readable
  the product counts as present, so it will keep its last valid data instead of being
  removed.
"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from decimal import Decimal

from catalog_sync.enums import RejectionReason
from catalog_sync.feed.result import (
    FeedRow,
    FeedWarning,
    FieldError,
    FileIssue,
    ParsedFeed,
    RowError,
    RowErrorCode,
    WarningCode,
)

EXPECTED_COLUMNS = ("product_id", "title", "price", "store_id")
MAX_PRICE = Decimal("99999.99")  # Piezalia's maximum
STORE_SEPARATOR = "|"
REPLACEMENT_CHARACTER = "\ufffd"

# A plain decimal with a dot. The sign is accepted here only to give "-5.00" a
# clearer "out of range" message instead of "not a number".
_PRICE_PATTERN = re.compile(r"-?[0-9]+(?:\.([0-9]+))?")
_ACCOUNT_PATTERN = re.compile(r"[0-9]+")


def parse_feed(
    data: bytes, *, known_accounts: Collection[int], max_invalid_ratio: float
) -> ParsedFeed:
    """Parse a whole feed file.

    ``known_accounts`` are the accounts in ``accounts.csv``; any other ``store_id`` is
    invalid. ``max_invalid_ratio`` is the share of invalid rows above which the whole
    file is flagged (``RejectionReason.TOO_MANY_INVALID``).
    """
    text = _decode(data)
    if isinstance(text, FileIssue):
        return ParsedFeed(file_issues=(text,))

    records, read_issue = _read_records(text)
    if read_issue is not None and not read_issue.forceable:
        return ParsedFeed(file_issues=(read_issue,))
    if not records:
        return ParsedFeed(
            file_issues=(FileIssue(RejectionReason.NO_ROWS, "el fichero está vacío"),)
        )

    header, *body = records
    columns = _column_positions(header.fields)
    if columns is None:
        expected = ",".join(EXPECTED_COLUMNS)
        found = ",".join(header.fields)
        message = f"la cabecera es {found!r}; se esperan las columnas {expected}"
        return ParsedFeed(file_issues=(FileIssue(RejectionReason.HEADER_MISMATCH, message, 1),))

    data_records = [record for record in body if not _is_blank(record.fields)]
    blank_lines = len(body) - len(data_records)
    if not data_records:
        issue = FileIssue(RejectionReason.NO_ROWS, "el fichero solo tiene la cabecera")
        return ParsedFeed(file_issues=(issue,), blank_lines=blank_lines)

    validator = _RowValidator(columns, frozenset(known_accounts))
    for record in data_records:
        validator.validate(record)
    rows, row_errors, warnings = validator.resolve_duplicates()

    issues: list[FileIssue] = []
    if read_issue is not None:
        issues.append(read_issue)
    else:
        issues.extend(_truncation_issues(text, data_records[-1]))
    invalid_ratio = len(row_errors) / len(data_records)
    if invalid_ratio > max_invalid_ratio:
        message = (
            f"{len(row_errors)} de {len(data_records)} filas son inválidas "
            f"({invalid_ratio:.1%}; el máximo es {max_invalid_ratio:.0%})"
        )
        issues.append(FileIssue(RejectionReason.TOO_MANY_INVALID, message))

    return ParsedFeed(
        rows=rows,
        row_errors=row_errors,
        warnings=warnings,
        file_issues=tuple(issues),
        data_rows=len(data_records),
        blank_lines=blank_lines,
    )


# ------------------------------------------------------------------------- file level


@dataclass(frozen=True, slots=True)
class _Record:
    line_no: int  # physical line where the record starts
    fields: tuple[str, ...]


def _decode(data: bytes) -> str | FileIssue:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        message = f"no es texto UTF-8 válido (byte {exc.start})"
        return FileIssue(RejectionReason.UNDECODABLE, message)
    if "\x00" in text:
        # Never part of a text CSV, and Postgres cannot store it in text or jsonb.
        return FileIssue(RejectionReason.UNDECODABLE, "contiene bytes nulos: no es un CSV de texto")
    return text.removeprefix("\ufeff")


def _read_records(text: str) -> tuple[list[_Record], FileIssue | None]:
    """Split into CSV records. ``strict`` makes broken quoting an error instead of
    silently merging lines; an error at the very end means the file was cut."""
    buffer = io.StringIO(text, newline="")
    reader = csv.reader(buffer, strict=True)
    records: list[_Record] = []
    previous_line = 0
    try:
        for fields in reader:
            records.append(_Record(previous_line + 1, tuple(fields)))
            previous_line = reader.line_num
    except csv.Error as exc:
        line_no = previous_line + 1
        if buffer.read() == "":  # nothing left: the file ends inside the record
            message = f"el fichero termina a mitad de la fila de la línea {line_no}"
            return records, FileIssue(RejectionReason.TRUNCATED, message, line_no)
        message = f"CSV mal formado en la línea {line_no}: {exc}"
        return records, FileIssue(RejectionReason.UNDECODABLE, message, line_no)
    return records, None


def _column_positions(header: tuple[str, ...]) -> dict[str, int] | None:
    names = [name.strip().lower() for name in header]
    if sorted(names) != sorted(EXPECTED_COLUMNS):
        return None
    return {name: position for position, name in enumerate(names)}


def _is_blank(fields: tuple[str, ...]) -> bool:
    return not fields or (len(fields) == 1 and not fields[0].strip())


def _truncation_issues(text: str, last_record: _Record) -> list[FileIssue]:
    """A half-exported file usually stops mid-line: no final line break, or a last
    row with missing fields. A cut exactly at a line break is caught later, by the
    import's limit on removed products."""
    issues = []
    if not text.endswith(("\n", "\r")):
        message = "el fichero no termina en salto de línea: puede estar cortado"
        issues.append(FileIssue(RejectionReason.TRUNCATED, message, last_record.line_no))
    if len(last_record.fields) != len(EXPECTED_COLUMNS):
        message = (
            f"la última fila (línea {last_record.line_no}) tiene "
            f"{len(last_record.fields)} campos: puede estar cortada"
        )
        issues.append(FileIssue(RejectionReason.TRUNCATED, message, last_record.line_no))
    return issues


# -------------------------------------------------------------------------- row level


def _has_control_characters(value: str, *, include_invisible: bool) -> bool:
    categories = ("Cc", "Cf") if include_invisible else ("Cc",)
    return any(unicodedata.category(char) in categories for char in value)


def _readable_product_id(raw: str) -> str | None:
    product_id = raw.strip()
    if not product_id or _has_control_characters(product_id, include_invisible=True):
        return None
    return product_id


class _RowValidator:
    def __init__(self, columns: dict[str, int], known_accounts: frozenset[int]) -> None:
        self._columns = columns
        self._known_accounts = known_accounts
        self._rows: list[FeedRow] = []
        self._errors: list[RowError] = []
        self._warnings: list[FeedWarning] = []
        self._raw_fields: dict[int, tuple[str, ...]] = {}  # by line, for valid rows too

    def validate(self, record: _Record) -> None:
        fields = record.fields
        self._raw_fields[record.line_no] = fields
        id_position = self._columns["product_id"]
        if len(fields) != len(EXPECTED_COLUMNS):
            readable = (
                _readable_product_id(fields[id_position]) if len(fields) > id_position else None
            )
            message = f"la fila tiene {len(fields)} campos; se esperan {len(EXPECTED_COLUMNS)}"
            error = FieldError("row", RowErrorCode.FIELD_COUNT, message)
            self._errors.append(RowError(record.line_no, readable, fields, (error,)))
            return

        def column(name: str) -> str:
            return fields[self._columns[name]]

        errors: list[FieldError] = []
        product_id = self._product_id(record, column("product_id"), errors)
        title = self._title(record, product_id, column("title"), errors)
        price = _price(column("price"), errors)
        accounts = self._accounts(record, product_id, column("store_id"), errors)

        # Each helper returns None exactly when it recorded an error.
        if product_id is None or title is None or price is None or accounts is None:
            self._errors.append(RowError(record.line_no, product_id, fields, tuple(errors)))
            return
        self._rows.append(FeedRow(record.line_no, product_id, title, price, accounts))

    def _product_id(self, record: _Record, raw: str, errors: list[FieldError]) -> str | None:
        product_id = raw.strip()
        if not product_id:
            errors.append(
                FieldError("product_id", RowErrorCode.PRODUCT_ID_MISSING, "product_id vacío")
            )
            return None
        if _has_control_characters(product_id, include_invisible=True):
            message = f"product_id {raw!r} contiene caracteres de control o invisibles"
            errors.append(FieldError("product_id", RowErrorCode.PRODUCT_ID_INVALID, message))
            return None
        if product_id != raw:
            self._warn(
                WarningCode.PRODUCT_ID_WHITESPACE,
                f"product_id {raw!r} tenía espacios alrededor; se usa {product_id!r}",
                (record.line_no,),
                product_id,
            )
        return product_id

    def _title(
        self, record: _Record, product_id: str | None, raw: str, errors: list[FieldError]
    ) -> str | None:
        title = raw.strip()
        if not title:
            errors.append(FieldError("title", RowErrorCode.TITLE_MISSING, "title vacío"))
            return None
        if _has_control_characters(title, include_invisible=False):
            message = "title contiene caracteres de control (saltos de línea, tabuladores...)"
            errors.append(FieldError("title", RowErrorCode.TITLE_INVALID, message))
            return None
        if REPLACEMENT_CHARACTER in title:
            self._warn(
                WarningCode.TITLE_REPLACEMENT_CHARACTER,
                "title contiene '\ufffd': el programa de gestión perdió algún carácter",
                (record.line_no,),
                product_id,
            )
        return title

    def _accounts(
        self, record: _Record, product_id: str | None, raw: str, errors: list[FieldError]
    ) -> tuple[int, ...] | None:
        if not raw.strip():
            errors.append(FieldError("store_id", RowErrorCode.STORES_MISSING, "store_id vacío"))
            return None
        parts = [part.strip() for part in raw.split(STORE_SEPARATOR)]
        if not all(_ACCOUNT_PATTERN.fullmatch(part) for part in parts):
            message = f"store_id {raw!r} no es una lista de cuentas separadas por '|'"
            errors.append(FieldError("store_id", RowErrorCode.STORES_INVALID, message))
            return None
        accounts = [int(part) for part in parts]
        unknown = sorted(set(accounts) - self._known_accounts)
        if unknown:
            listed = ", ".join(str(account) for account in unknown)
            message = f"store_id {raw!r} incluye cuentas que no existen: {listed}"
            errors.append(FieldError("store_id", RowErrorCode.STORES_UNKNOWN_ACCOUNT, message))
            return None
        if len(set(accounts)) != len(accounts):
            self._warn(
                WarningCode.DUPLICATE_STORE_ID,
                f"store_id {raw!r} repite cuentas; se cuentan una vez",
                (record.line_no,),
                product_id,
            )
        return tuple(sorted(set(accounts)))

    def _warn(
        self, code: WarningCode, message: str, line_nos: tuple[int, ...], product_id: str | None
    ) -> None:
        self._warnings.append(FeedWarning(code, message, line_nos, product_id))

    def resolve_duplicates(
        self,
    ) -> tuple[tuple[FeedRow, ...], tuple[RowError, ...], tuple[FeedWarning, ...]]:
        """Identical repetitions merge into one product (with a warning). Anything else
        (different data, or any repetition invalid) is ambiguous: every line becomes an
        error and the product is quarantined, keeping its last valid data."""
        occurrences: dict[str, list[FeedRow | RowError]] = defaultdict(list)
        items: list[FeedRow | RowError] = [*self._rows, *self._errors]
        for item in items:
            if item.product_id is not None:
                occurrences[item.product_id].append(item)

        rows: list[FeedRow] = [row for row in self._rows if len(occurrences[row.product_id]) == 1]
        errors: list[RowError] = [
            error
            for error in self._errors
            if error.product_id is None or len(occurrences[error.product_id]) == 1
        ]
        for product_id, items in occurrences.items():
            if len(items) == 1:
                continue
            items.sort(key=lambda item: item.line_no)
            lines = tuple(item.line_no for item in items)
            listed = ", ".join(str(line) for line in lines)
            valid = [item for item in items if isinstance(item, FeedRow)]
            if len(valid) == len(items) and len({_content(row) for row in valid}) == 1:
                rows.append(valid[0])
                message = f"product_id repetido con los mismos datos en las líneas {listed}"
                self._warn(WarningCode.DUPLICATE_IDENTICAL, message, lines, product_id)
                continue
            message = f"product_id repetido con datos distintos o inválidos en las líneas {listed}"
            conflict = FieldError("product_id", RowErrorCode.DUPLICATE_CONFLICT, message)
            for item in items:
                if isinstance(item, FeedRow):
                    raw = self._raw_fields[item.line_no]
                    errors.append(RowError(item.line_no, product_id, raw, (conflict,)))
                else:
                    errors.append(
                        RowError(
                            item.line_no, product_id, item.raw_fields, (*item.errors, conflict)
                        )
                    )

        return (
            tuple(sorted(rows, key=lambda row: row.line_no)),
            tuple(sorted(errors, key=lambda error: error.line_no)),
            tuple(sorted(self._warnings, key=lambda warning: warning.line_nos)),
        )


def _content(row: FeedRow) -> tuple[str, Decimal, tuple[int, ...]]:
    return (row.title, row.price, row.accounts)


def _price(raw: str, errors: list[FieldError]) -> Decimal | None:
    value = raw.strip()
    if not value:
        errors.append(FieldError("price", RowErrorCode.PRICE_MISSING, "price vacío"))
        return None
    match = _PRICE_PATTERN.fullmatch(value)
    if match is None:
        message = f"price {raw!r} no es un número con punto decimal"
        errors.append(FieldError("price", RowErrorCode.PRICE_NOT_A_NUMBER, message))
        return None
    decimals = match.group(1) or ""
    if len(decimals) > 2:
        message = f"price {raw!r} tiene más de 2 decimales"
        errors.append(FieldError("price", RowErrorCode.PRICE_TOO_MANY_DECIMALS, message))
        return None
    price = Decimal(value)
    if not Decimal(0) < price <= MAX_PRICE:
        message = (
            f"price {raw!r} fuera de rango: tiene que ser mayor que 0 y como mucho {MAX_PRICE}"
        )
        errors.append(FieldError("price", RowErrorCode.PRICE_OUT_OF_RANGE, message))
        return None
    return price.quantize(Decimal("0.01"))
