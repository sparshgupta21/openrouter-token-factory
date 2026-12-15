"""Shared pytest fixtures for OpenRouter Token Factory tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import keyring
import pytest
import pytest_asyncio

from ortf.config import ORTFConfig, load_config
from ortf.db import DatabaseManager


@pytest.fixture
def ortf_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide an isolated `~/.ortf` directory via `ORTF_HOME`."""
    home = tmp_path / ".ortf"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ORTF_HOME", str(home))
    return home


@pytest.fixture
def test_config(ortf_home: Path) -> ORTFConfig:
    """Load the default configuration inside the isolated test environment."""
    return load_config()


@pytest_asyncio.fixture
async def db(ortf_home: Path) -> AsyncIterator[DatabaseManager]:
    """Provide an initialized async SQLite `DatabaseManager` in a temp directory."""
    manager = DatabaseManager(ortf_home / "ortf.db")
    await manager.initialize()
    try:
        yield manager
    finally:
        await manager.close()


@pytest.fixture
def mock_keyring(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], str]:
    """Replace OS keyring calls with an isolated in-memory store."""
    store: dict[tuple[str, str], str] = {}

    def fake_set(service: str, username: str, password: str) -> None:
        store[(service, username)] = password

    def fake_get(service: str, username: str) -> str | None:
        return store.get((service, username))

    monkeypatch.setattr(keyring, "set_password", fake_set)
    monkeypatch.setattr(keyring, "get_password", fake_get)
    return store
