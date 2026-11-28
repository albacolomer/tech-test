from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from catalog_sync.db.base import Base
from catalog_sync.db.migrate import upgrade_to_head
from catalog_sync.db.session import create_db_engine, create_session_factory

# Database used by integration tests. It is dropped and recreated on every test
# session, so it must never be the application's database.
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://catalog:catalog@127.0.0.1:5432/catalog_test",
)


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Keep tests independent of the developer's shell and of any local .env file."""
    for name in list(os.environ):
        if name.startswith("CATALOG_SYNC_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    yield


def _admin_engine(database_url: str) -> Engine:
    admin_url = make_url(database_url).set(database="postgres")
    return create_engine(
        admin_url, isolation_level="AUTOCOMMIT", connect_args={"connect_timeout": 3}
    )


@pytest.fixture(scope="session")
def empty_database_url() -> Iterator[str]:
    """A freshly created, empty test database (skips if Postgres is not reachable)."""
    name = make_url(TEST_DATABASE_URL).database
    if not name or not name.endswith("_test"):
        raise pytest.UsageError(f"TEST_DATABASE_URL must name a *_test database, got {name!r}")

    admin = _admin_engine(TEST_DATABASE_URL)
    try:
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            connection.execute(text(f'CREATE DATABASE "{name}"'))
    except OperationalError:
        admin.dispose()
        pytest.skip(
            f"Postgres not reachable for {make_url(TEST_DATABASE_URL).render_as_string()} "
            "(start it with: docker compose up -d db)"
        )
    try:
        yield TEST_DATABASE_URL
    finally:
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture(scope="session")
def migrated_engine(empty_database_url: str) -> Iterator[Engine]:
    """Engine on the test database, upgraded to the latest migration."""
    upgrade_to_head(empty_database_url)
    engine = create_db_engine(empty_database_url)
    yield engine
    engine.dispose()


@pytest.fixture
def db_session(migrated_engine: Engine) -> Iterator[Session]:
    """A session whose changes are rolled back after the test, commits included."""
    with migrated_engine.connect() as connection:
        transaction = connection.begin()
        session = Session(bind=connection, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            transaction.rollback()


@pytest.fixture
def clean_engine(migrated_engine: Engine) -> Engine:
    """The test database, emptied before the test: for code that commits."""
    tables = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
    with migrated_engine.begin() as connection:
        connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    return migrated_engine


@pytest.fixture
def session_factory(clean_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(clean_engine)
