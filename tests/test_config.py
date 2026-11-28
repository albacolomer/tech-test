from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from catalog_sync.config import Settings


def test_defaults_match_agreed_guards() -> None:
    settings = Settings()

    assert settings.import_max_removed_ratio == 0.20
    assert settings.import_max_invalid_ratio == 0.10
    assert settings.sync_delete_free_allowance == 10
    assert settings.sync_delete_max_ratio == 0.50
    assert settings.max_title_length == 80


def test_environment_overrides_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CATALOG_SYNC_PIEZALIA_BASE_URL", "http://portal:8080/")
    monkeypatch.setenv("CATALOG_SYNC_ACCOUNTS_FILE", "/config/accounts.csv")
    monkeypatch.setenv("CATALOG_SYNC_MAX_TITLE_LENGTH", "60")
    monkeypatch.setenv("CATALOG_SYNC_LOG_LEVEL", "debug")

    settings = Settings()

    assert settings.piezalia_base_url == "http://portal:8080"
    assert settings.accounts_file == Path("/config/accounts.csv")
    assert settings.max_title_length == 60
    assert settings.log_level == "DEBUG"


def test_dotenv_file_is_read(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("CATALOG_SYNC_HTTP_TIMEOUT_SECONDS=5\n", encoding="utf-8")

    assert Settings().http_timeout_seconds == 5


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("CATALOG_SYNC_IMPORT_MAX_REMOVED_RATIO", "1.5"),
        ("CATALOG_SYNC_SYNC_DELETE_MAX_RATIO", "-0.1"),
        ("CATALOG_SYNC_SYNC_DELETE_FREE_ALLOWANCE", "-1"),
        ("CATALOG_SYNC_MAX_TITLE_LENGTH", "0"),
        ("CATALOG_SYNC_PIEZALIA_BASE_URL", "portal:8080"),
        ("CATALOG_SYNC_LOG_LEVEL", "LOUD"),
    ],
)
def test_invalid_values_are_rejected(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    monkeypatch.setenv(variable, value)

    with pytest.raises(ValidationError):
        Settings()
