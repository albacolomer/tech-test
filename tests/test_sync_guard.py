"""The deletion cap and the exit-code precedence, on their own (no database, no portal)."""

from __future__ import annotations

import pytest

from catalog_sync.enums import OperationAction, OperationStatus
from catalog_sync.exit_codes import ExitCode
from catalog_sync.sync import AccountOutcome, AccountReport, SyncResult, check_deletes
from catalog_sync.sync.report import format_result


def guard(deletes: int, managed: int, allow: bool = False) -> bool:
    check = check_deletes(
        deletes, managed, free_allowance=10, max_ratio=0.5, allow_mass_delete=allow
    )
    return check.blocked


@pytest.mark.parametrize(
    ("deletes", "managed", "blocked"),
    [
        (0, 0, False),
        (10, 10, False),  # 100%, but within the 10 always allowed
        (11, 22, False),  # exactly 50%: allowed
        (11, 21, True),  # 52%
        (12, 16, True),
        (14, 213, False),  # day 2, account 2: 7%
    ],
)
def test_deletion_cap(deletes: int, managed: int, blocked: bool) -> None:
    assert guard(deletes, managed) is blocked


def test_allow_mass_delete_overrides_the_cap() -> None:
    check = check_deletes(12, 16, free_allowance=10, max_ratio=0.5, allow_mass_delete=True)

    assert (check.exceeded, check.blocked) == (True, False)
    assert check.message == (
        "12 retiradas de 16 anuncios gestionados (75%; por encima de 10, el máximo es 50%)"
    )


def report(outcome: AccountOutcome = AccountOutcome.SYNCED, blocked: bool = False) -> AccountReport:
    result = AccountReport(1, outcome)
    if blocked:
        result.guard = check_deletes(
            12, 16, free_allowance=10, max_ratio=0.5, allow_mass_delete=False
        )
        result.results[(OperationAction.DELETE, OperationStatus.BLOCKED)] = 12
    return result


@pytest.mark.parametrize(
    ("result", "code"),
    [
        (SyncResult(dry_run=False, locked_out=True), ExitCode.OK),
        (SyncResult(dry_run=False, accounts=(report(),)), ExitCode.OK),
        (
            SyncResult(dry_run=False, accounts=(report(AccountOutcome.UNAVAILABLE),)),
            ExitCode.SYNC_INCOMPLETE,
        ),
        (
            SyncResult(dry_run=False, accounts=(report(), report(AccountOutcome.FETCH_FAILED))),
            ExitCode.SYNC_INCOMPLETE,
        ),
        (SyncResult(dry_run=False, unplanned_accounts=frozenset({5})), ExitCode.SYNC_INCOMPLETE),
        (
            SyncResult(
                dry_run=False,
                accounts=(report(blocked=True), report(AccountOutcome.UNAVAILABLE)),
            ),
            ExitCode.DELETES_BLOCKED,  # blocked needs a decision: it wins over incomplete
        ),
        (SyncResult(dry_run=False, error="boom"), ExitCode.FAILURE),
    ],
    ids=["locked", "ok", "unavailable", "fetch failed", "unplanned", "blocked", "failed"],
)
def test_exit_codes(result: SyncResult, code: ExitCode) -> None:
    assert result.exit_code is code
    if not result.locked_out:
        assert format_result(result)[-1].endswith(f"(código {int(code)})")


def test_locked_out_message() -> None:
    assert format_result(SyncResult(dry_run=False, locked_out=True)) == [
        "Ya hay una sincronización en curso; no se inicia otra."
    ]


def test_a_dry_run_verdict_is_a_prediction() -> None:
    lines = format_result(SyncResult(dry_run=True, accounts=(report(blocked=True),)))

    assert lines[0].startswith("Simulación (--dry-run)")
    assert lines[-1] == (
        "Resultado previsto si se ejecuta: retiradas bloqueadas en alguna cuenta; "
        "revisa antes de forzar (código 5)"
    )
