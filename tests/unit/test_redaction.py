"""Issue #7: secret redaction on every ingestion path, before embedding/storage.

Table-driven shape coverage plus per-path tests proving secrets never reach
the (mock) Voyage client, the vector store, metadata, the keyword index or
the raw ticket store — including after a rechunk.
"""

from __future__ import annotations

import pytest
from oapw.knowledge import rag_config, tickets
from oapw.knowledge.text_prep import redact_secrets
from oapw.knowledge.vector_store import KnowledgeStore

SECRET_SHAPES = [
    ("Password is Hunter2!x for staging", "Hunter2!x"),
    ("the staging password is correcthorsebatterystaple9", "correcthorsebatterystaple9"),
    ("token: abcdef123456", "abcdef123456"),
    ("api_token = tok_live_9f8e7d6c5b", "tok_live_9f8e7d6c5b"),
    ("Authorization: Basic dXNlcjpwYXNzMTIzNDU2", "dXNlcjpwYXNzMTIzNDU2"),
    ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789", "abcdefghijklmnopqrstuvwxyz0123456789"),
    ("aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"),
    ("AKIAIOSFODNN7EXAMPLE is the access key id", "AKIAIOSFODNN7EXAMPLE"),
    ("postgres://svc:S3cretPass@db.internal:5432/app", "S3cretPass"),
    ("mongodb+srv://admin:TopSecret99@cluster0.example.net/db", "TopSecret99"),
    ("Server=db;User Id=svc;Password=P@ssw0rd!;", "P@ssw0rd!"),
    ("glpat-abcdefghijklmnopqrst", "glpat-abcdefghijklmnopqrst"),
    ("AIzaSyA1234567890abcdefghijklmnopqrstuv", "AIzaSyA1234567890"),
    ("sk-proj-abcdefghijklmnopqrstuvwx", "sk-proj-abcdefghij"),
    ("sk-ant-api03-abcdefghijklmnopqrstuv", "sk-ant-api03"),
    ("ghp_1234567890abcdefghijklmnopqrstuvwx", "ghp_1234567890"),
    ("xoxb-123456789012-abcdefghijkl", "xoxb-123456789012"),
    ("ATATT3xFfGF0abc123def456ghi789jkl", "ATATT3xFfGF0"),
    ('password = "correct horse battery staple"', "correct horse"),
    ("api_key: 'single quoted secret value'", "single quoted"),
    ('{"password": "jsonsecret42"}', "jsonsecret42"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA7\n-----END RSA PRIVATE KEY-----", "MIIEowIBAAKCAQEA7"),
    ("-----BEGIN OPENSSH PRIVATE KEY-----", "BEGIN OPENSSH PRIVATE KEY"),
    ("Login qa.user+1@example.com /Secret@123 on staging", "Secret@123"),
    ("Password: hunter22", "hunter22"),
    ("client_secret: cs_9f8e7d6c5b4a", "cs_9f8e7d6c5b4a"),
    ("refresh_token=rt_abcdef123456", "rt_abcdef123456"),
    ("https://hooks.slack.com/services/" + "T00000000/B00000000/" + "X" * 24, "hooks.slack.com"),  # split so secret scanners do not flag the fake
    ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart", "eyJhbGciOiJIUzI1NiJ9"),
    ("npm_1234567890abcdefghijklmnopqrstuvwx12", "npm_1234567890"),
    ("db_password: DbPass!234", "DbPass!234"),
    ("private_key: -----BEGIN", "-----BEGIN"),
]

PRESERVED = [
    "The password is required.",
    "The token is expired, request a new one.",
    "The password is case sensitive.",
    "Status Pass Pass.",
    "Contact help@example.com for access.",
    "secretary: Jane Doe handles scheduling",
    "tokenizer: fast wordpiece model",
    "Basic authentication is supported by the API.",
    "The secret to good testing is coverage.",
]


@pytest.mark.parametrize("text,secret", SECRET_SHAPES)
def test_secret_shapes_are_redacted(text, secret):
    assert secret not in redact_secrets(text)


@pytest.mark.parametrize("text", PRESERVED)
def test_ordinary_text_is_preserved(text):
    assert redact_secrets(text) == text


class _RecordingVoyage:
    tokens = 0

    def __init__(self):
        self.seen: list[str] = []

    async def embed_documents(self, texts, kind="text"):
        self.seen.extend(texts)
        return [[1.0, float(len(t) % 7), 0.5] for t in texts]

    async def embed_query(self, text, kind="text"):
        return [1.0, 1.0, 0.5]


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(tickets, "_db_path", lambda: tmp_path / "kb_raw.sqlite3")
    rag_config.override(redact_secrets=True)
    voyage = _RecordingVoyage()
    return KnowledgeStore(data_dir=tmp_path, voyage=voyage), voyage


def _all_texts(store):
    got = store._get_collection().get(include=["documents", "metadatas"])
    texts = list(got.get("documents") or [])
    texts += [str(v) for m in (got.get("metadatas") or []) for v in (m or {}).values()]
    return texts


async def test_add_batch_redacts_text_and_metadata_before_embedding(store):
    kb, voyage = store
    await kb.add_batch([{"id": "doc:1", "text": "The password is Hunter2!x here",
                         "metadata": {"source": "document", "title": "token: abcdef123456"}}])
    assert all("Hunter2!x" not in t and "abcdef123456" not in t for t in voyage.seen)
    assert all("Hunter2!x" not in t and "abcdef123456" not in t for t in _all_texts(kb))


async def test_code_ingest_never_embeds_password_literals(store, tmp_path):
    from oapw.enterprise.code_ingest import CodeIngestor, RepoConfig
    kb, voyage = store
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "settings.py").write_text(
        'DB_PASSWORD = "DbPass!234"\n\n\ndef connect():\n    return DB_PASSWORD\n')
    ingestor = CodeIngestor(store=kb)
    r = await ingestor.sync_repo(RepoConfig(url="https://example.invalid/x.git", branch="main",
                                            name="x", local_path=repo, local_sha="abc123"))
    assert r.errors == 0 and r.chunks_added > 0
    assert all("DbPass!234" not in t for t in voyage.seen)
    assert all("DbPass!234" not in t for t in _all_texts(kb))


async def test_document_ingest_redacts_bearer_tokens(store, monkeypatch):
    from oapw.knowledge import documents
    kb, voyage = store
    monkeypatch.setattr("oapw.knowledge.vector_store.get_knowledge_store", lambda: kb)
    n = await documents.ingest_document(
        "webpage", "https://example.invalid/runbook",
        b"# Runbook\n\nUse Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789 to call the API.\n",
        {"title": "Runbook", "connector": "web-1"}, ext=".md")
    assert n > 0
    assert all("abcdefghijklmnopqrstuvwxyz0123456789" not in t for t in voyage.seen)
    assert all("abcdefghijklmnopqrstuvwxyz0123456789" not in t for t in _all_texts(kb))


async def test_learned_notes_are_redacted_at_the_choke_point(store):
    kb, voyage = store
    await kb.add("learned:1", "# Login\n\nThe test account password is Hunter2!x on staging.",
                 {"source": "learned", "title": "Login"})
    assert all("Hunter2!x" not in t for t in voyage.seen)
    assert all("Hunter2!x" not in t for t in _all_texts(kb))


async def test_ticket_secret_in_title_is_scrubbed_everywhere(store):
    kb, voyage = store
    record = tickets.Record(
        "jira:A-9", "jira", "A-9",
        "JIRA A-9: Reset flow (password is Hunter2!x)",
        "Steps mention token: abcdef123456 in passing.",
        {"source": "jira", "jira_key": "A-9", "title": "JIRA A-9: Reset flow (password is Hunter2!x)"},
        "\nDescription:\npassword is Hunter2!x")
    await tickets.index(kb, [record])
    assert all("Hunter2!x" not in t and "abcdef123456" not in t for t in voyage.seen)
    assert all("Hunter2!x" not in t and "abcdef123456" not in t for t in _all_texts(kb))
    saved = tickets.get_record("jira:A-9")
    assert saved is not None
    assert "Hunter2!x" not in saved.header + saved.body + saved.legacy_body
    assert "Hunter2!x" not in str(saved.metadata)
    # After a rechunk the secrets stay gone (raw store was scrubbed, not just the index).
    await tickets.rechunk(kb)
    assert all("Hunter2!x" not in t and "abcdef123456" not in t for t in _all_texts(kb))
    saved = tickets.get_record("jira:A-9")
    assert saved is not None and "Hunter2!x" not in saved.header + str(saved.metadata)


async def test_scrub_raw_store_cleans_preexisting_copies(store):
    kb, _voyage = store
    dirty = tickets.Record("jira:A-1", "jira", "A-1", "JIRA A-1: x", "password is Hunter2!x",
                           {"source": "jira", "jira_key": "A-1", "title": "token: abcdef123456"}, "")
    tickets.save([dirty])  # simulate a raw copy written before redaction covered metadata
    assert tickets.scrub_raw_store() == 1
    saved = tickets.get_record("jira:A-1")
    assert saved is not None
    assert "Hunter2!x" not in saved.body and "abcdef123456" not in str(saved.metadata)
