"""Secret backend abstraction: keyring (default), env (read-only), file (0600 JSON)."""

from __future__ import annotations

import json
import stat
import sys
import types

import pytest

from oapw.project import profile, secrets


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path))
    return tmp_path


def test_env_var_name_mapping():
    assert secrets.env_var_name("oapw:persona", "shop:qa:qa-admin") == \
        "OAPW_SECRET__OAPW_PERSONA__SHOP_QA_QA_ADMIN"
    assert secrets.env_var_name("oapw:llm", "voyage") == "OAPW_SECRET__OAPW_LLM__VOYAGE"


def test_env_backend_reads_and_refuses_writes(home, monkeypatch):
    monkeypatch.setenv("OAPW_SECRET_BACKEND", "env")
    monkeypatch.setenv("OAPW_SECRET__OAPW_PERSONA__SHOP_QA_QA_ADMIN", "s3cret")
    assert secrets.get_secret("oapw:persona", "shop:qa:qa-admin") == "s3cret"
    assert secrets.get_secret("oapw:persona", "shop:qa:nobody") == ""
    with pytest.raises(secrets.SecretBackendError, match="read-only"):
        secrets.set_secret("oapw:persona", "shop:qa:qa-admin", "new")
    with pytest.raises(secrets.SecretBackendError, match="read-only"):
        secrets.delete_secret("oapw:persona", "shop:qa:qa-admin")


def test_file_backend_round_trip_and_permissions(home, monkeypatch):
    monkeypatch.setenv("OAPW_SECRET_BACKEND", "file")
    assert secrets.get_secret("oapw:persona", "a:b:c") == ""      # missing file
    secrets.set_secret("oapw:persona", "a:b:c", "pw1")
    secrets.set_secret("oapw:connector", "a:jira:token", "tok1")
    assert secrets.get_secret("oapw:persona", "a:b:c") == "pw1"
    assert secrets.get_secret("oapw:connector", "a:jira:token") == "tok1"
    path = home / "secrets.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["oapw:persona\x00a:b:c"] == "pw1"
    secrets.set_secret("oapw:persona", "a:b:c", "pw2")
    assert secrets.get_secret("oapw:persona", "a:b:c") == "pw2"
    secrets.delete_secret("oapw:persona", "a:b:c")
    assert secrets.get_secret("oapw:persona", "a:b:c") == ""
    assert secrets.get_secret("oapw:connector", "a:jira:token") == "tok1"
    secrets.set_secret("oapw:connector", "a:jira:token", "")     # empty value deletes
    assert secrets.get_secret("oapw:connector", "a:jira:token") == ""


def test_file_backend_corrupt_file_raises(home, monkeypatch):
    monkeypatch.setenv("OAPW_SECRET_BACKEND", "file")
    (home / "secrets.json").write_text("{not json")
    with pytest.raises(secrets.SecretBackendError):
        secrets.get_secret("oapw:persona", "a:b:c")


def test_keyring_is_default_backend(home, monkeypatch):
    monkeypatch.delenv("OAPW_SECRET_BACKEND", raising=False)
    store: dict[tuple[str, str], str] = {}
    fake = types.SimpleNamespace(
        get_password=lambda s, k: store.get((s, k)),
        set_password=lambda s, k, v: store.__setitem__((s, k), v),
        delete_password=lambda s, k: store.pop((s, k)),
    )
    monkeypatch.setitem(sys.modules, "keyring", fake)
    secrets.set_secret("oapw:persona", "a:b:c", "pw")
    assert store[("oapw:persona", "a:b:c")] == "pw"
    assert secrets.get_secret("oapw:persona", "a:b:c") == "pw"
    secrets.delete_secret("oapw:persona", "a:b:c")
    assert secrets.get_secret("oapw:persona", "a:b:c") == ""


def test_unknown_backend_rejected(home, monkeypatch):
    monkeypatch.setenv("OAPW_SECRET_BACKEND", "vault")
    with pytest.raises(secrets.SecretBackendError, match="OAPW_SECRET_BACKEND"):
        secrets.get_secret("oapw:persona", "a:b:c")


def test_persona_and_connector_secrets_on_file_backend(home, monkeypatch):
    monkeypatch.setenv("OAPW_SECRET_BACKEND", "file")
    persona = profile.Persona(name="qa-admin", env="qa", username="admin@example.com", role="admin")
    assert not profile.has_persona_secret("shop", persona)
    profile.set_persona_secret("shop", persona, "pw-admin")
    assert profile.persona_secret("shop", persona) == "pw-admin"
    assert profile.has_persona_secret("shop", persona)
    profile.delete_persona_secret("shop", persona)
    assert not profile.has_persona_secret("shop", persona)

    conn = profile.ConnectorConfig("jira", "jira", "Jira", settings={"email": "qa@example.com"})
    profile.set_connector_secret("shop", "jira", "token", "jira-tok")
    assert profile.connector_secret("shop", conn, "token") == "jira-tok"
    profile.set_connector_secret("shop", "jira", "token", "")
    assert profile.connector_secret("shop", conn, "token") == ""
    # Legacy fallback: oapw:atlassian/<email> still resolves for jira/confluence token.
    secrets.set_secret("oapw:atlassian", "qa@example.com", "legacy-tok")
    assert profile.connector_secret("shop", conn, "token") == "legacy-tok"


def test_voyage_key_uses_secret_backend(home, monkeypatch):
    monkeypatch.setenv("OAPW_SECRET_BACKEND", "file")
    monkeypatch.delenv("VOYAGE_API_KEY", raising=False)
    from oapw.knowledge import embeddings

    assert embeddings.voyage_key() == ""
    embeddings.set_voyage_key("  pa-test  ")
    assert embeddings.voyage_key() == "pa-test"
    embeddings.set_voyage_key("")
    assert embeddings.voyage_key() == ""
    monkeypatch.setenv("VOYAGE_API_KEY", "pa-env")
    assert embeddings.voyage_key() == "pa-env"      # env fallback preserved
