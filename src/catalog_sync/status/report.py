"""The Spanish explanation ``status`` prints. Pure: lines from a ProductStatus."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from catalog_sync.enums import (
    ImportStatus,
    OperationAction,
    OperationOutcome,
    OperationStatus,
    ProductEventKind,
)
from catalog_sync.status.model import AccountView, ProductStatus, Verdict

_VERDICT = {
    Verdict.IN_SYNC: "AL DÍA",
    Verdict.OUTDATED: "DESACTUALIZADA",
    Verdict.MISSING: "PENDIENTE DE PUBLICAR",
    Verdict.TO_REMOVE: "PENDIENTE DE RETIRAR",
    Verdict.REMOVED: "NO PUBLICADA",
}
_ACTION = {
    OperationAction.CREATE: "publicar",
    OperationAction.UPDATE: "actualizar",
    OperationAction.DELETE: "retirar",
}
_DONE = {
    OperationAction.CREATE: "publicada",
    OperationAction.UPDATE: "actualizada",
    OperationAction.DELETE: "retirada",
}
_EVENT = {
    ProductEventKind.CREATED: "alta",
    ProductEventKind.UPDATED: "cambio",
    ProductEventKind.REMOVED: "retirada del catálogo (ya no viene en el feed)",
    ProductEventKind.RESTORED: "vuelve al catálogo",
}


def format_status(status: ProductStatus) -> list[str]:
    if not status.known:
        lines = [f"No hay ninguna pieza con product_id {status.product_id!r}."]
        if status.suggestions:
            lines.append(f"¿Quizá: {', '.join(status.suggestions)}? (se distinguen mayúsculas)")
        return lines
    lines = [f"Pieza {status.product_id}"]
    lines.extend(_catalog(status))
    lines.extend(_accounts(status))
    lines.extend(_history(status))
    return lines


# ---------------------------------------------------------------------------- catalog


def _catalog(status: ProductStatus) -> list[str]:
    product = status.product
    lines: list[str] = []
    if product is None:
        lines.append("Catálogo: NO ESTÁ en el catálogo.")
        if status.row_errors:
            first = status.row_errors[0]
            feed = _import(status, first.import_id)
            lines.append(
                f"  Sus filas del feed de la importación #{first.import_id} ({feed}) son "
                "inválidas, así que no se ha dado de alta:"
            )
            lines.extend(_row_error_lines(status))
        return lines + _feed_warning(status)

    state = "activa" if product.active else "RETIRADA del catálogo"
    if product.active and status.quarantined:
        state += ", EN CUARENTENA"
    lines.append(f"Catálogo: {state}")
    lines.append(f"  Título: «{product.title}»")
    if status.published_title != product.title:
        lines.append(
            f"  En Piezalia se publica recortado a {status.max_title_length} caracteres: "
            f"«{status.published_title}»"
        )
    lines.append(f"  Precio: {product.price:.2f}")
    lines.append(f"  Cuentas: {', '.join(str(a) for a in product.accounts)}")
    lines.append(
        f"  Alta en la importación #{product.first_import_id}; último cambio en la "
        f"#{product.last_changed_import_id}; vista por última vez en el feed de la "
        f"#{product.last_seen_import_id}"
    )
    if not product.active and product.removed_import_id is not None:
        lines.append(
            f"  Retirada porque el feed de la importación #{product.removed_import_id} "
            f"({_import(status, product.removed_import_id)}) ya no la incluía."
        )
    if status.quarantined:
        first = status.row_errors[0]
        keeps = "se mantienen" if product.active else "no se restaura; se conservan"
        lines.append(
            f"  Cuarentena: el feed actual (importación #{first.import_id}) trae filas "
            f"inválidas para esta pieza; {keeps} los datos válidos de la importación "
            f"#{product.last_changed_import_id}:"
        )
        lines.extend(_row_error_lines(status))
    return lines + _feed_warning(status)


def _row_error_lines(status: ProductStatus) -> list[str]:
    return [
        f"    línea {error.line_no}: {'; '.join(error.messages)}" for error in status.row_errors
    ]


def _feed_warning(status: ProductStatus) -> list[str]:
    latest, accepted = status.latest_import_id, status.latest_accepted_import_id
    if latest is None or latest == accepted:
        return []
    info = status.imports.get(latest)
    if info is None or info.status is ImportStatus.ACCEPTED:
        return []
    what = (
        f"rechazado ({info.rejection_reason.value})"
        if info.status is ImportStatus.REJECTED and info.rejection_reason
        else "fallido"
    )
    base = f"la de la importación #{accepted}" if accepted else "vacío"
    return [
        f"  Aviso: el último feed (importación #{latest}, {_when(info.received_at)}) fue "
        f"{what}; el catálogo sigue siendo {base}."
    ]


# --------------------------------------------------------------------------- accounts


def _accounts(status: ProductStatus) -> list[str]:
    if not status.accounts:
        return ["Piezalia: no se pide en ninguna cuenta ni hay anuncios suyos."]
    lines = ["Piezalia (según la última lectura de cada cuenta; status no consulta el portal):"]
    for view in status.accounts:
        lines.extend(_account(status, view))
    return lines


def _account(status: ProductStatus, view: AccountView) -> list[str]:
    head = f"  Cuenta {view.account_id}: {_VERDICT[view.verdict]}"
    kept = view.kept
    if kept is not None:
        head += f" · anuncio {kept.listing_id} «{kept.title}» {kept.price:.2f}"
    lines = [head]
    if view.verdict is Verdict.OUTDATED and kept is not None and status.product is not None:
        differs = []
        if kept.price != status.product.price:
            differs.append(
                f"precio {kept.price:.2f} en Piezalia, {status.product.price:.2f} en catálogo"
            )
        if kept.title != status.published_title:
            differs.append("el título no coincide")
        lines.append(f"    Diferencia: {'; '.join(differs)}")
    if view.duplicates:
        ids = ", ".join(listing.listing_id for listing in view.duplicates)
        lines.append(f"    Duplicados de este sku pendientes de retirar: {ids}")
    if view.verdict is Verdict.REMOVED:
        lines.append(f"    {_why_not_wanted(status)}")
    if view.last_read_at is not None:
        lines.append(f"    Última lectura de la cuenta: {_when(view.last_read_at)}")
    else:
        lines.append("    Esta cuenta aún no se ha leído de Piezalia.")
    if not view.settled:
        lines.append(f"    Por qué: {_why_pending(status, view)}")
    elif view.last_operation and view.last_operation.status is OperationStatus.SUCCEEDED:
        lines.append(f"    Último cambio: {_operation_done(view)}")
    return lines


def _why_not_wanted(status: ProductStatus) -> str:
    product = status.product
    if product is None:
        return "No está en el catálogo, así que no debe publicarse."
    if not product.active:
        return "Está retirada del catálogo, así que no debe publicarse."
    return "El catálogo no la pide en esta cuenta (store_id)."


def _why_pending(status: ProductStatus, view: AccountView) -> str:
    health, op = view.health, view.last_operation
    if view.unavailable:
        code = health.last_error_code if health and health.last_error_code else "no disponible"
        since = f" desde {_when(health.last_error_at)}" if health and health.last_error_at else ""
        return (
            f"la cuenta no está disponible ({code}){since}; no se sincroniza hasta que se "
            "renueve el token en el portal o se corrija accounts.csv."
        )
    if view.read_failed and health is not None:
        return (
            f"la última sincronización no pudo leer la cuenta ({health.last_error_code}, "
            f"{_when(health.last_error_at)}); se reintentará."
        )
    if op is not None and op.status is not OperationStatus.SUCCEEDED:
        return _operation_problem(view)
    if status.catalog_newer_than_last_sync:
        assert status.product is not None and status.last_sync is not None
        product = status.product
        changed = max(product.last_changed_import_id, product.removed_import_id or 0)
        return (
            f"el catálogo cambió en la importación #{changed}, después de la última "
            f"sincronización (#{status.last_sync.run_id}); se aplicará en la próxima."
        )
    if status.last_sync is None:
        return "todavía no se ha ejecutado ninguna sincronización."
    return "se corregirá en la próxima sincronización."


def _operation_problem(view: AccountView) -> str:
    op = view.last_operation
    assert op is not None
    what = f"{_ACTION[op.action]} (sincronización #{op.run_id}, {_when(op.at)})"
    if op.status is OperationStatus.BLOCKED:
        return (
            f"la retirada está bloqueada por el límite de retiradas de la cuenta "
            f"(sincronización #{op.run_id}). Si es correcta: sync --allow-mass-delete."
        )
    if op.status is OperationStatus.UNCERTAIN:
        return (
            f"no se sabe si la última operación ({what}) se aplicó: el portal no "
            "respondió. La próxima sincronización lo comprobará leyendo la cuenta."
        )
    if op.status is OperationStatus.FAILED:
        return f"la última operación ({what}) falló: {op.error_code}. Se reintentará."
    if op.status is OperationStatus.SKIPPED:
        return f"la última operación ({what}) no se intentó: {op.error_code}. Se reintentará."
    if op.status is OperationStatus.INTERRUPTED:
        return (
            f"la última operación ({what}) quedó interrumpida; la próxima sincronización "
            "replanifica desde el estado real del portal."
        )
    return f"hay una sincronización en curso (#{op.run_id})."


def _operation_done(view: AccountView) -> str:
    op = view.last_operation
    assert op is not None
    text = f"{_DONE[op.action]} en la sincronización #{op.run_id} ({_when(op.at)})"
    if op.outcome is OperationOutcome.RECOVERED:
        text += "; el portal no respondió y se comprobó que el anuncio sí se había creado"
    if op.outcome is OperationOutcome.ALREADY_DELETED:
        text += "; ya no estaba en el portal"
    return text


# ---------------------------------------------------------------------------- history


def _history(status: ProductStatus) -> list[str]:
    if not status.events:
        return []
    lines = ["Historial en el catálogo (más reciente primero):"]
    for event in status.events:
        when = _when(event.created_at)
        text = f"  {when} · importación #{event.import_id} · {_EVENT[event.kind]}"
        detail = _event_detail(event.kind, event.before, event.after)
        lines.append(f"{text}: {detail}" if detail else text)
    if status.older_events:
        lines.append(f"  ... y {status.older_events} cambios anteriores")
    return lines


def _event_detail(
    kind: ProductEventKind, before: dict[str, Any] | None, after: dict[str, Any] | None
) -> str:
    if kind is ProductEventKind.CREATED and after:
        return f"«{after['title']}» {after['price']}, cuentas {_accounts_text(after)}"
    if before is None or after is None:
        return ""
    changes = []
    if before["price"] != after["price"]:
        changes.append(f"precio {before['price']} → {after['price']}")
    if before["title"] != after["title"]:
        changes.append(f"título «{before['title']}» → «{after['title']}»")
    if before["accounts"] != after["accounts"]:
        changes.append(f"cuentas {_accounts_text(before)} → {_accounts_text(after)}")
    return "; ".join(changes)


def _accounts_text(content: dict[str, Any]) -> str:
    return ", ".join(str(a) for a in content["accounts"])


# ---------------------------------------------------------------------------- helpers


def _import(status: ProductStatus, import_id: int) -> str:
    info = status.imports.get(import_id)
    return f"{info.file_name}, {_when(info.received_at)}" if info else "?"


def _when(moment: datetime | None) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") if moment else "nunca"
