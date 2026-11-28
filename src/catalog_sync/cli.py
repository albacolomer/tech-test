"""Command-line entry point (``catalog-sync``).

Cron runs these commands with nobody watching, so every command ends with an
explicit exit code from :class:`~catalog_sync.exit_codes.ExitCode`.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from pydantic import ValidationError

from catalog_sync import doctor as doctor_checks
from catalog_sync.config import Settings
from catalog_sync.exit_codes import ExitCode
from catalog_sync.log import configure_logging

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


def _not_implemented(command: str) -> NoReturn:
    typer.echo(f"`{command}` todavía no está implementado.", err=True)
    raise typer.Exit(ExitCode.FAILURE)


@app.command("import")
def import_feed(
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
            help="Acepta el feed aunque supere los umbrales de seguridad "
            "(productos retirados o filas inválidas).",
        ),
    ] = False,
) -> None:
    """Valida el feed y guarda el catálogo en la base de datos."""
    _not_implemented("import")


@app.command()
def sync(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Muestra el plan sin escribir en Piezalia.")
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
    _not_implemented("sync")


@app.command()
def status(
    product_id: Annotated[str, typer.Argument(help="Referencia de la pieza (product_id).")],
) -> None:
    """Explica el estado de una pieza en el catálogo y en cada cuenta."""
    _not_implemented("status")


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
