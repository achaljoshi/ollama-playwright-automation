"""Shared test fixtures."""

import pytest
from oapw.cache.manager import reset_cache
from oapw.core.config import reset_config


@pytest.fixture(autouse=True)
def reset_singletons(monkeypatch):
    """Ensure config and cache singletons are fresh for every test. The memory saver is off: it would
    ask the real Ollama on this machine to unload models (tests that need it switch it back on)."""
    monkeypatch.setenv("OAPW_MEMORY_SAVER", "0")
    reset_config()
    reset_cache()
    yield
    reset_config()
    reset_cache()
