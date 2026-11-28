from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Keep tests independent of the developer's shell and of any local .env file."""
    for name in list(os.environ):
        if name.startswith("CATALOG_SYNC_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    yield
