from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from catalog_sync.cli import app
from catalog_sync.exit_codes import ExitCode

runner = CliRunner()


def test_help_lists_the_commands() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == ExitCode.OK
    for command in ("import", "sync", "status", "migrate", "doctor"):
        assert command in result.output


def test_import_requires_an_existing_file(tmp_path: Path) -> None:
    result = runner.invoke(app, ["import", str(tmp_path / "missing.csv")])

    assert result.exit_code == ExitCode.USAGE


def test_pending_commands_fail_explicitly() -> None:
    result = runner.invoke(app, ["status", "0044000602"])

    assert result.exit_code == ExitCode.FAILURE
    assert "todavía no está implementado" in result.output


@pytest.mark.parametrize("args", [["sync"], ["sync", "--dry-run", "--allow-mass-delete"]])
def test_sync_fails_without_an_accounts_file(args: list[str]) -> None:
    result = runner.invoke(app, args)

    assert result.exit_code == ExitCode.FAILURE
    assert "No se puede sincronizar" in result.output


def test_import_fails_without_an_accounts_file(tmp_path: Path) -> None:
    # Checked before touching the database: store_id cannot be validated without it.
    feed = tmp_path / "feed.csv"
    feed.write_text("product_id,title,price,store_id\n", encoding="utf-8")

    result = runner.invoke(app, ["import", str(feed), "--force"])

    assert result.exit_code == ExitCode.FAILURE
    assert "No se puede importar" in result.output


def test_invalid_configuration_fails_before_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CATALOG_SYNC_SYNC_DELETE_MAX_RATIO", "2")

    result = runner.invoke(app, ["sync"])

    assert result.exit_code == ExitCode.FAILURE
    assert "Configuración inválida" in result.output
