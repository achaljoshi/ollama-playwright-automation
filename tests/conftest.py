"""Shared test fixtures."""

import pytest
from oapw.cache.manager import reset_cache
from oapw.core.config import reset_config


@pytest.fixture(autouse=True)
def reset_singletons(monkeypatch, tmp_path_factory):
    """Ensure config and cache singletons are fresh for every test. The memory saver is off: it would
    ask the real Ollama on this machine to unload models (tests that need it switch it back on).
    Tests use Ollama as the provider and its embeddings unless they choose otherwise, never a cloud
    service, and Docling is off (its layout models are not downloaded in tests). Every test has its own
    empty home folder, so nothing can read or change the owner's real ~/.oapw (settings, projects)."""
    import os

    from oapw.knowledge import keyword, rag_config
    from oapw.knowledge.embeddings import reset_embedding_service
    from oapw.knowledge.vector_store import reset_knowledge_store
    from oapw.llm import registry
    monkeypatch.setenv("OAPW_HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path_factory.mktemp("data")))     # never the real board or KB
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    for name in list(os.environ):
        if name.startswith("OAPW_RAG_"):
            monkeypatch.delenv(name)
    rag_config.reset()
    # Retrieval improvements are off unless a test turns them on: no reranker calls to Voyage (the
    # owner's real key is in the keychain), no keyword index, the plain single-entry layout.
    rag_config.override(chunk_tickets=False, redact_secrets=False, hybrid=False, rerank=False,
                        one_per_parent=False, expand_parent=False, edge_order=False, log_queries=False,
                        strict_grounding=False)
    keyword.reset_index()
    monkeypatch.setenv("OAPW_MEMORY_SAVER", "0")
    monkeypatch.setenv("OAPW_PROVIDER", "ollama")
    monkeypatch.setenv("OAPW_EMBEDDINGS", "ollama")
    monkeypatch.setenv("OAPW_DOCLING", "0")
    reset_config()
    reset_cache()
    registry.reset()
    reset_embedding_service()
    reset_knowledge_store()
    yield
    rag_config.reset()
    reset_config()
    reset_cache()
    registry.reset()
