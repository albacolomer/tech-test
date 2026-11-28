"""Loads the Piezalia accounts and their tokens from ``accounts.csv``.

The file is the source of truth for which accounts exist: a feed ``store_id``
that is not listed here is invalid.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

EXPECTED_HEADER = ["account_id", "token"]


class AccountsFileError(Exception):
    """The accounts file is missing or malformed."""


@dataclass(frozen=True)
class Account:
    account_id: int
    token: str = field(repr=False)


def load_accounts(path: Path) -> dict[int, Account]:
    """Return the accounts keyed by id, in file order."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise AccountsFileError(f"cannot read {path}: {exc.strerror or exc}") from exc

    rows = [row for row in csv.reader(text.splitlines()) if row]
    if not rows or [cell.strip() for cell in rows[0]] != EXPECTED_HEADER:
        raise AccountsFileError(f"{path}: header must be {','.join(EXPECTED_HEADER)}")

    accounts: dict[int, Account] = {}
    for line_no, row in enumerate(rows[1:], start=2):
        if len(row) != 2:
            raise AccountsFileError(f"{path}:{line_no}: expected 2 fields, got {len(row)}")
        raw_id, token = row[0].strip(), row[1].strip()
        if not raw_id.isdigit() or int(raw_id) < 1:
            raise AccountsFileError(f"{path}:{line_no}: account_id must be a positive integer")
        if not token:
            raise AccountsFileError(f"{path}:{line_no}: token is empty")
        account_id = int(raw_id)
        if account_id in accounts:
            raise AccountsFileError(f"{path}:{line_no}: duplicate account_id {account_id}")
        accounts[account_id] = Account(account_id=account_id, token=token)

    if not accounts:
        raise AccountsFileError(f"{path}: no accounts defined")
    return accounts
