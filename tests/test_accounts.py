from __future__ import annotations

from pathlib import Path

import pytest

from catalog_sync.accounts import AccountsFileError, load_accounts

REPO_ROOT = Path(__file__).resolve().parents[1]


def write(tmp_path: Path, content: str, encoding: str = "utf-8") -> Path:
    path = tmp_path / "accounts.csv"
    path.write_text(content, encoding=encoding)
    return path


def test_loads_the_repository_accounts_file() -> None:
    accounts = load_accounts(REPO_ROOT / "accounts.csv")

    assert list(accounts) == [1, 2, 3, 4]
    assert accounts[1].token == "tok-1-924770d3"


def test_tolerates_bom_crlf_blank_lines_and_spaces(tmp_path: Path) -> None:
    path = write(tmp_path, "﻿account_id,token\r\n 1 , tok-a \r\n\r\n2,tok-b\r\n")

    accounts = load_accounts(path)

    assert {a.account_id: a.token for a in accounts.values()} == {1: "tok-a", 2: "tok-b"}


def test_token_is_not_shown_in_repr(tmp_path: Path) -> None:
    accounts = load_accounts(write(tmp_path, "account_id,token\n1,secret-token\n"))

    assert "secret-token" not in repr(accounts[1])


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("", "header"),
        ("id,token\n1,a\n", "header"),
        ("account_id,token\n", "no accounts"),
        ("account_id,token\n1\n", "expected 2 fields"),
        ("account_id,token\nuno,a\n", "positive integer"),
        ("account_id,token\n0,a\n", "positive integer"),
        ("account_id,token\n1, \n", "token is empty"),
        ("account_id,token\n1,a\n1,b\n", "duplicate account_id 1"),
    ],
)
def test_rejects_malformed_files(tmp_path: Path, content: str, message: str) -> None:
    with pytest.raises(AccountsFileError, match=message):
        load_accounts(write(tmp_path, content))


def test_missing_file_is_reported(tmp_path: Path) -> None:
    with pytest.raises(AccountsFileError, match="cannot read"):
        load_accounts(tmp_path / "missing.csv")
