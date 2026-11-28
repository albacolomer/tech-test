"""Runtime configuration, read from environment variables (prefix ``CATALOG_SYNC_``).

Defaults target a developer machine running the docker compose services; inside
compose the ``app`` service overrides the hosts. The safety thresholds are the
values agreed in DECISIONES.md.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CATALOG_SYNC_",
        env_file=".env",
        extra="ignore",
        frozen=True,
    )

    database_url: str = "postgresql+psycopg://catalog:catalog@localhost:5432/catalog"
    piezalia_base_url: str = "http://localhost:8080"
    # Read on every run, so a renewed token only needs an updated file.
    accounts_file: Path = Path("accounts.csv")
    http_timeout_seconds: float = Field(default=30.0, gt=0)
    log_level: str = "INFO"

    # Piezalia rejects longer titles; the simulator makes it configurable too.
    max_title_length: int = Field(default=80, ge=1)

    # Import guards: reject the whole feed when exceeded (override: import --force).
    # Share of distinct active products the feed would deactivate.
    import_max_removed_ratio: float = Field(default=0.20, ge=0, le=1)
    # Share of data rows that are invalid.
    import_max_invalid_ratio: float = Field(default=0.10, ge=0, le=1)

    # Sync deletion cap per account (override: sync --allow-mass-delete).
    # Up to this many deletions are always allowed...
    sync_delete_free_allowance: int = Field(default=10, ge=0)
    # ...beyond that, deletions may not exceed this share of the managed listings.
    sync_delete_max_ratio: float = Field(default=0.50, ge=0, le=1)

    @field_validator("piezalia_base_url")
    @classmethod
    def _normalise_base_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("must start with http:// or https://")
        return value.rstrip("/")

    @field_validator("log_level")
    @classmethod
    def _normalise_log_level(cls, value: str) -> str:
        level = value.upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("must be one of DEBUG, INFO, WARNING, ERROR, CRITICAL")
        return level
