"""The Spanish summary ``sync`` prints. Pure: lines from a :class:`SyncResult`."""

from __future__ import annotations

from catalog_sync.enums import OperationAction, OperationReason, OperationStatus
from catalog_sync.exit_codes import ExitCode
from catalog_sync.planner import PlannedOperation
from catalog_sync.sync.runner import AccountOutcome, AccountReport, SyncResult

MAX_LISTED_PER_ACCOUNT = 20  # dry run: operations shown per account

_DONE = {
    OperationAction.CREATE: "creados",
    OperationAction.UPDATE: "actualizados",
    OperationAction.DELETE: "retirados",
}
_TODO = {
    OperationAction.CREATE: "a crear",
    OperationAction.UPDATE: "a actualizar",
    OperationAction.DELETE: "a retirar",
}
_PROBLEMS = {
    OperationStatus.FAILED: "fallidos",
    OperationStatus.UNCERTAIN: "inciertos",
    OperationStatus.SKIPPED: "omitidos",
    OperationStatus.BLOCKED: "bloqueados",
}
_REASONS = {
    OperationReason.NOT_IN_CATALOG: "no está en el catálogo activo",
    OperationReason.ACCOUNT_NOT_REQUESTED: "el catálogo ya no la pide en esta cuenta",
    OperationReason.DUPLICATE: "anuncio duplicado",
}
_VERDICT = {
    ExitCode.OK: "completa",
    ExitCode.SYNC_INCOMPLETE: (
        "incompleta; lo pendiente se volverá a evaluar en la próxima ejecución"
    ),
    ExitCode.DELETES_BLOCKED: "retiradas bloqueadas en alguna cuenta; revisa antes de forzar",
    ExitCode.FAILURE: "fallida",
}


def format_result(result: SyncResult) -> list[str]:
    if result.locked_out:
        return ["Ya hay una sincronización en curso; no se inicia otra."]
    lines: list[str] = []
    if result.dry_run:
        lines.append("Simulación (--dry-run): no se ha escrito nada en Piezalia ni en la base.")
    else:
        lines.append(f"Sincronización #{result.run_id}")
    if result.interrupted_runs:
        runs = ", ".join(f"#{run}" for run in result.interrupted_runs)
        lines.append(
            f"  Aviso: {runs} quedó interrumpida; no se repite lo que dejó a medias, "
            "se ha planificado de nuevo desde el estado actual del portal."
        )
    if result.error is not None:
        lines.append(f"  No se ha podido sincronizar: {result.error}")
    else:
        lines.append(f"  Catálogo: importación #{result.catalog_import_id}")
        for report in result.accounts:
            lines.extend(_account(report, dry_run=result.dry_run))
        if result.unplanned_accounts:
            missing = ", ".join(str(a) for a in sorted(result.unplanned_accounts))
            lines.append(f"Cuentas pedidas por el catálogo que no están en accounts.csv: {missing}")
    code = result.exit_code
    if result.dry_run:
        # Nothing was executed: this is what a real run would report from this plan.
        lines.append(f"Resultado previsto si se ejecuta: {_VERDICT[code]} (código {int(code)})")
    else:
        lines.append(f"Resultado: {_VERDICT[code]} (código {int(code)})")
    return lines


def _account(report: AccountReport, *, dry_run: bool) -> list[str]:
    head = f"Cuenta {report.account_id}"
    if report.outcome is AccountOutcome.UNAVAILABLE and report.plan is None:
        return [
            f"{head}: NO DISPONIBLE ({report.error_code}); no se ha leído ni modificado. "
            "Renueva el token en el portal o revisa accounts.csv."
        ]
    if report.outcome is AccountOutcome.FETCH_FAILED:
        return [
            f"{head}: NO LEÍDA ({report.error_code}); sus anuncios no se pudieron leer "
            "completos y no se ha planificado nada. Se reintentará."
        ]
    plan = report.plan
    if plan is None:  # not reached by a real run: every other outcome has a plan
        return [f"{head}: {report.outcome.value} ({report.error_code})"]
    lines: list[str] = []
    if dry_run:
        lines.append(
            f"{head}: {plan.creates} {_TODO[OperationAction.CREATE]}, "
            f"{plan.updates} {_TODO[OperationAction.UPDATE]}, "
            f"{plan.deletes} {_TODO[OperationAction.DELETE]}, "
            f"{len(plan.unchanged)} sin cambios; "
            f"{len(plan.manual_listings)} manuales sin tocar"
        )
    else:
        state = {
            AccountOutcome.SYNCED: "sincronizada",
            AccountOutcome.INCOMPLETE: f"INCOMPLETA ({report.error_code})",
            AccountOutcome.UNAVAILABLE: f"NO DISPONIBLE a mitad ({report.error_code})",
        }[report.outcome]
        parts = [_done(report, action) for action in _DONE]
        lines.append(f"{head}: {state}")
        lines.append(
            f"  {', '.join(parts)}, {len(plan.unchanged)} sin cambios; "
            f"{len(plan.manual_listings)} manuales sin tocar"
        )
        if report.outcome is not AccountOutcome.SYNCED and report.error_detail:
            lines.append(f"  {report.error_detail}")
    guard = report.guard
    if guard is not None and guard.exceeded:
        if guard.blocked:
            verb = "se bloquearían" if dry_run else "BLOQUEADAS"
            lines.append(
                f"  Retiradas {verb}: {guard.message}. Si son correctas, "
                "repite con --allow-mass-delete."
            )
        else:
            lines.append(f"  Retiradas permitidas por --allow-mass-delete: {guard.message}.")
    if dry_run:
        operations = plan.operations
        for op in operations[:MAX_LISTED_PER_ACCOUNT]:
            lines.append(f"  {_describe(op)}")
        if len(operations) > MAX_LISTED_PER_ACCOUNT:
            lines.append(f"  ... y {len(operations) - MAX_LISTED_PER_ACCOUNT} operaciones más")
    return lines


def _done(report: AccountReport, action: OperationAction) -> str:
    text = f"{report.count(action, OperationStatus.SUCCEEDED)} {_DONE[action]}"
    notes = [
        f"{report.count(action, status)} {label}"
        for status, label in _PROBLEMS.items()
        if report.count(action, status)
    ]
    if action is OperationAction.CREATE and report.recovered:
        notes.append(f"{report.recovered} recuperados tras perder la respuesta")
    return f"{text} ({', '.join(notes)})" if notes else text


def _describe(op: PlannedOperation) -> str:
    if op.action is OperationAction.CREATE:
        return f"crear [{op.product_id}] «{op.title}» {op.price}"
    if op.action is OperationAction.DELETE:
        return f"retirar {op.listing_id} [{op.product_id}]: {_REASONS[op.reason]}"
    changes = []
    if op.current_price != op.price:
        changes.append(f"precio {op.current_price} → {op.price}")
    if op.current_title != op.title:
        changes.append(f"título «{op.current_title}» → «{op.title}»")
    return f"actualizar {op.listing_id} [{op.product_id}]: {'; '.join(changes)}"
