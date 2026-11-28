"""Command-line entry point (``catalog-sync``).

Cron runs these commands with nobody watching, so every command ends with an
explicit exit code from :class:`~catalog_sync.exit_codes.ExitCode`.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from pydantic import ValidationError

from catalog_sync import doctor as doctor_checks
from catalog_sync.accounts import AccountsFileError, load_accounts
from catalog_sync.config import Settings
from catalog_sync.enums import ImportStatus
from catalog_sync.exit_codes import ExitCode
from catalog_sync.log import configure_logging

if TYPE_CHECKING:
    from catalog_sync.importer import ImportResult

app = typer.Typer(
    name="catalog-sync",
    help="Sincroniza el catálogo de Desguaces Rovira con sus cuentas de Piezalia.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)
log = logging.getLogger(__name__)


@app.callback()
def main(
    ctx: typer.Context,
    log_level: Annotated[
        str | None,
        typer.Option(help="Nivel de log (DEBUG, INFO, WARNING...). Por defecto, el configurado."),
    ] = None,
) -> None:
    try:
        settings = Settings() if log_level is None else Settings(log_level=log_level)
    except ValidationError as exc:
        typer.echo(f"Configuración inválida:\n{exc}", err=True)
        raise typer.Exit(ExitCode.FAILURE) from exc
    configure_logging(settings.log_level)
    ctx.obj = settings


def _settings(ctx: typer.Context) -> Settings:
    settings = ctx.obj
    if not isinstance(settings, Settings):  # only if a command bypassed the callback
        raise RuntimeError("settings not initialised")
    return settings


# Row errors and warnings printed by `import`; the rest stay in the database.
MAX_LISTED = 50


@app.command("import")
def import_feed(
    ctx: typer.Context,
    feed: Annotated[
        Path,
        typer.Argument(
            exists=True, dir_okay=False, readable=True, help="CSV con el catálogo completo."
        ),
    ],
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Acepta el feed aunque supere los umbrales de seguridad (productos "
            "retirados, filas inválidas) o parezca truncado. No acepta ficheros ilegibles, "
            "con otra cabecera o sin filas, ni filas inválidas.",
        ),
    ] = False,
) -> None:
    """Valida el feed y guarda el catálogo en la base de datos."""
    from catalog_sync.db.session import create_db_engine, create_session_factory
    from catalog_sync.importer import import_feed as run_import

    settings = _settings(ctx)
    try:
        accounts = load_accounts(settings.accounts_file)
        data = feed.read_bytes()
    except (AccountsFileError, OSError) as exc:
        typer.echo(f"No se puede importar: {exc}", err=True)
        raise typer.Exit(ExitCode.FAILURE) from exc

    engine = create_db_engine(settings.database_url)
    try:
        result = run_import(
            create_session_factory(engine),
            data,
            file_name=feed.name,
            known_accounts=accounts.keys(),
            max_invalid_ratio=settings.import_max_invalid_ratio,
            max_removed_ratio=settings.import_max_removed_ratio,
            force=force,
        )
    finally:
        engine.dispose()
    _print_import(result, feed.name)
    raise typer.Exit(result.exit_code)


def _print_import(result: ImportResult, file_name: str) -> None:
    parsed, number = result.parsed, f"#{result.import_id}" if result.import_id else "(sin id)"
    if result.status is ImportStatus.FAILED:
        typer.echo(f"Importación {number} de {file_name} fallida: {result.error}", err=True)
        typer.echo("El catálogo no ha cambiado.", err=True)
        return

    decision = result.decision
    if decision is None or result.status is ImportStatus.REJECTED:
        typer.echo(f"Importación {number} de {file_name} RECHAZADA. El catálogo no ha cambiado.")
        for message in decision.messages if decision else ():
            typer.echo(f"  - {message}")
        if (
            decision is not None
            and decision.reason is not None
            and not any(not issue.forceable for issue in parsed.file_issues)
        ):
            typer.echo("  Si el feed es correcto, repite la importación con --force.")
    else:
        typer.echo(f"Importación {number} de {file_name} aceptada.")
        if decision.overridden:
            overridden = ", ".join(code.value for code in decision.overridden)
            typer.echo(f"  Forzada con --force; umbrales ignorados: {overridden}")
            for message in decision.messages:
                typer.echo(f"  - {message}")

    if parsed.data_rows:
        typer.echo(
            f"  Filas: {parsed.data_rows} ({parsed.invalid_rows} inválidas, "
            f"{parsed.blank_lines} en blanco); productos válidos: {len(parsed.rows)}"
        )
    counts = result.counts
    if counts is not None:
        typer.echo(
            f"  Productos: {counts.added} nuevos, {counts.updated} actualizados, "
            f"{counts.removed} retirados, {counts.restored} restaurados, "
            f"{counts.unchanged} sin cambios"
        )
        if counts.quarantined:
            typer.echo(
                f"  En cuarentena: {counts.quarantined} (fila inválida: conservan sus "
                "últimos datos válidos y no se retiran)"
            )
        if counts.not_created:
            typer.echo(f"  No creados por fila inválida: {', '.join(counts.not_created)}")
        if counts.not_restored:
            typer.echo(f"  No restaurados por fila inválida: {', '.join(counts.not_restored)}")

    _print_listed(
        "Filas inválidas",
        [
            f"línea {e.line_no} [{e.product_id or 'sin product_id legible'}]: "
            + "; ".join(field.message for field in e.errors)
            for e in parsed.row_errors
        ],
    )
    _print_listed(
        "Avisos",
        [
            f"líneas {', '.join(map(str, w.line_nos))}"
            + (f" [{w.product_id}]" if w.product_id else "")
            + f": {w.message}"
            for w in parsed.warnings
        ],
    )


def _print_listed(title: str, lines: list[str]) -> None:
    if not lines:
        return
    typer.echo(f"{title} ({len(lines)}):")
    for line in lines[:MAX_LISTED]:
        typer.echo(f"  {line}")
    if len(lines) > MAX_LISTED:
        typer.echo(f"  ... y {len(lines) - MAX_LISTED} más (guardadas en la base de datos)")


@app.command()
def sync(
    ctx: typer.Context,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Lee las cuentas y muestra el plan sin escribir nada (ni en Piezalia ni en "
            "la base de datos).",
        ),
    ] = False,
    allow_mass_delete: Annotated[
        bool,
        typer.Option(
            "--allow-mass-delete",
            help="Ejecuta las retiradas aunque superen el límite por cuenta.",
        ),
    ] = False,
) -> None:
    """Deja cada cuenta de Piezalia como dice el catálogo."""
    from catalog_sync.db.session import create_db_engine
    from catalog_sync.piezalia import PiezaliaClient
    from catalog_sync.sync import SyncOptions, run_sync
    from catalog_sync.sync.report import format_result

    settings = _settings(ctx)
    try:
        accounts = load_accounts(settings.accounts_file)
    except AccountsFileError as exc:
        typer.echo(f"No se puede sincronizar: {exc}", err=True)
        raise typer.Exit(ExitCode.FAILURE) from exc

    options = SyncOptions(
        dry_run=dry_run,
        allow_mass_delete=allow_mass_delete,
        max_title_length=settings.max_title_length,
        delete_free_allowance=settings.sync_delete_free_allowance,
        delete_max_ratio=settings.sync_delete_max_ratio,
    )
    engine = create_db_engine(settings.database_url)
    try:
        with PiezaliaClient(
            settings.piezalia_base_url, accounts, timeout_seconds=settings.http_timeout_seconds
        ) as client:
            result = run_sync(engine, client, list(accounts), options)
    finally:
        engine.dispose()
    for line in format_result(result):
        typer.echo(line)
    raise typer.Exit(result.exit_code)


@app.command()
def status(
    ctx: typer.Context,
    product_id: Annotated[str, typer.Argument(help="Referencia de la pieza (product_id).")],
) -> None:
    """Explica el estado de una pieza en el catálogo y en cada cuenta.

    Solo lee la base de datos (no consulta Piezalia): muestra lo que leyó la última
    sincronización.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from catalog_sync.db.session import create_db_engine
    from catalog_sync.status import collect_status, format_status

    settings = _settings(ctx)
    engine = create_db_engine(settings.database_url)
    try:
        found = collect_status(
            engine, product_id.strip(), max_title_length=settings.max_title_length
        )
    except SQLAlchemyError as exc:
        reason = str(getattr(exc, "orig", None) or exc).strip().splitlines()[0]
        typer.echo(f"No se puede consultar la base de datos: {reason}", err=True)
        raise typer.Exit(ExitCode.FAILURE) from exc
    finally:
        engine.dispose()
    for line in format_status(found):
        typer.echo(line)
    raise typer.Exit(ExitCode.OK if found.known else ExitCode.FAILURE)


@app.command()
def migrate(ctx: typer.Context) -> None:
    """Aplica las migraciones pendientes de la base de datos."""
    from catalog_sync.db.migrate import upgrade_to_head  # alembic only loads when needed

    upgrade_to_head(_settings(ctx).database_url)
    typer.echo("Base de datos actualizada.")


@app.command()
def doctor(ctx: typer.Context) -> None:
    """Comprueba la configuración, la base de datos y el acceso a cada cuenta."""
    results = doctor_checks.run_checks(_settings(ctx))
    for result in results:
        typer.echo(f"[{result.status.value:<5}] {result.name:<14} {result.detail}")
    failed = any(result.status is doctor_checks.CheckStatus.FAIL for result in results)
    raise typer.Exit(ExitCode.FAILURE if failed else ExitCode.OK)
