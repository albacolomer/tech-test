from __future__ import annotations

import httpx

from catalog_sync.accounts import Account
from catalog_sync.doctor import CheckStatus, check_database, check_portal

ACCOUNTS = [Account(account_id=i, token=f"tok-{i}") for i in (1, 2, 3, 4)]


def portal(handler: httpx.MockTransport) -> httpx.Client:
    return httpx.Client(transport=handler, base_url="http://portal:8080")


def test_classifies_each_account_response() -> None:
    seen_tokens: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        account = request.url.path.split("/")[2]
        seen_tokens[account] = request.headers["Authorization"]
        assert request.url.params["page"] == "1"
        if account == "1":
            return httpx.Response(200, json={"items": [{}, {}], "page": 1, "next_page": 2})
        if account == "2":
            return httpx.Response(429, json={"error": "rate_limited", "detail": "..."})
        if account == "3":
            return httpx.Response(401, json={"error": "invalid_token", "detail": "..."})
        return httpx.Response(401, json={"error": "token_expired", "detail": "..."})

    results = check_portal(portal(httpx.MockTransport(handler)), ACCOUNTS)

    assert [(r.name, r.status) for r in results] == [
        ("cuenta 1", CheckStatus.OK),
        ("cuenta 2", CheckStatus.WARN),
        ("cuenta 3", CheckStatus.FAIL),
        ("cuenta 4", CheckStatus.WARN),
    ]
    assert "hay más páginas" in results[0].detail
    assert "invalid_token" in results[2].detail
    assert seen_tokens == {str(i): f"Bearer tok-{i}" for i in (1, 2, 3, 4)}


def test_unreachable_portal_is_reported_once() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    results = check_portal(portal(httpx.MockTransport(handler)), ACCOUNTS)

    assert len(results) == 1
    assert results[0].status is CheckStatus.FAIL
    assert "inaccesible" in results[0].detail


def test_non_json_error_body_is_handled() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(502, text="Bad Gateway"))

    [result, *_] = check_portal(portal(transport), ACCOUNTS[:1])

    assert result.status is CheckStatus.FAIL
    assert result.detail == "HTTP 502"


def test_unreachable_database_is_reported() -> None:
    # Port 1 on localhost: nothing listens there, so the connection is refused at once.
    result = check_database("postgresql+psycopg://user:pw@127.0.0.1:1/db")

    assert result.status is CheckStatus.FAIL
    assert result.detail.startswith("sin conexión")
    assert "pw" not in result.detail
