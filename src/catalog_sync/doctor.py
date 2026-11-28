"""Environment checks for ``catalog-sync doctor``: configuration, database and
portal reachability per account. Read-only: one ``GET`` per account, no writes.

This is a diagnostic, not the marketplace client; the real client (with retries
and error mapping) arrives with the sync work.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

import httpx
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from catalog_sync.accounts import Account, AccountsFileError, load_accounts
from catalog_sync.config import Settings
from catalog_sync.db.session import create_db_engine


class CheckStatus(StrEnum):
    OK = "OK"
    WARN = "AVISO"
    FAIL = "ERROR"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: CheckStatus
    detail: str


def check_accounts(settings: Settings) -> tuple[CheckResult, list[Account]]:
    try:
        accounts = list(load_accounts(settings.accounts_file).values())
    except AccountsFileError as exc:
        return CheckResult("cuentas", CheckStatus.FAIL, str(exc)), []
    ids = ", ".join(str(account.account_id) for account in accounts)
    detail = f"{len(accounts)} cuentas en {settings.accounts_file} ({ids})"
    return CheckResult("cuentas", CheckStatus.OK, detail), accounts


def check_database(database_url: str) -> CheckResult:
    engine = create_db_engine(database_url, connect_timeout_seconds=5)
    try:
        with engine.connect() as connection:
            version = connection.execute(text("SHOW server_version")).scalar_one()
    except SQLAlchemyError as exc:
        reason = str(getattr(exc, "orig", None) or exc).strip().splitlines()[0]
        return CheckResult("base de datos", CheckStatus.FAIL, f"sin conexión: {reason}")
    finally:
        engine.dispose()
    return CheckResult("base de datos", CheckStatus.OK, f"PostgreSQL {version}")


def check_portal(client: httpx.Client, accounts: Sequence[Account]) -> list[CheckResult]:
    results: list[CheckResult] = []
    for account in accounts:
        name = f"cuenta {account.account_id}"
        try:
            response = client.get(
                f"/accounts/{account.account_id}/listings",
                params={"page": 1},
                headers={"Authorization": f"Bearer {account.token}"},
            )
        except httpx.HTTPError as exc:
            # Unreachable portal: checking the remaining accounts would only repeat it.
            detail = f"portal inaccesible en {client.base_url}: {type(exc).__name__}"
            results.append(CheckResult("portal", CheckStatus.FAIL, detail))
            break
        results.append(_classify_listing_response(name, response))
    return results


def _classify_listing_response(name: str, response: httpx.Response) -> CheckResult:
    if response.status_code == 200:
        page = response.json()
        more = " (hay más páginas)" if page.get("next_page") else ""
        return CheckResult(name, CheckStatus.OK, f"{len(page['items'])} anuncios en página 1{more}")
    code = _error_code(response)
    if code == "token_expired":
        return CheckResult(name, CheckStatus.WARN, "token caducado: hay que renovarlo en el portal")
    if code == "rate_limited":
        return CheckResult(name, CheckStatus.WARN, "límite de peticiones (429); el portal responde")
    return CheckResult(name, CheckStatus.FAIL, f"HTTP {response.status_code} {code or ''}".strip())


def _error_code(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) else None


def run_checks(settings: Settings) -> list[CheckResult]:
    accounts_result, accounts = check_accounts(settings)
    results = [accounts_result, check_database(settings.database_url)]
    if accounts:
        with httpx.Client(
            base_url=settings.piezalia_base_url, timeout=settings.http_timeout_seconds
        ) as client:
            results.extend(check_portal(client, accounts))
    return results
