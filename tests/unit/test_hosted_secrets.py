"""Hosted secrets: the env+file backend, and provider / Atlassian secrets going through it."""

from __future__ import annotations

import re
import stat
from pathlib import Path

import pytest
from oapw.llm import registry
from oapw.project import secrets


@pytest.fixture()
def hosted(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path))
    monkeypatch.setenv("OAPW_SECRET_BACKEND", "env+file")
    for name in [n for n in list(__import__("os").environ) if n.startswith("OAPW_SECRET__")]:
        monkeypatch.delenv(name)
    return tmp_path


def test_env_wins_then_file(hosted, monkeypatch):
    secrets.set_secret("oapw:web", "password_hash", "h1")          # the app stores its own
    assert secrets.get_secret("oapw:web", "password_hash") == "h1"
    assert stat.S_IMODE((hosted / "secrets.json").stat().st_mode) == 0o600
    monkeypatch.setenv("OAPW_SECRET__OAPW_LLM__VOYAGE", "from-vault")
    assert secrets.get_secret("oapw:llm", "voyage") == "from-vault"


def test_env_provided_secret_cannot_be_changed_from_the_app(hosted, monkeypatch):
    monkeypatch.setenv("OAPW_SECRET__OAPW_LLM__AZURE_OPENAI", "from-vault")
    with pytest.raises(secrets.SecretBackendError, match="host's secret store"):
        secrets.set_secret("oapw:llm", "azure_openai", "typed")
    with pytest.raises(secrets.SecretBackendError, match="host's secret store"):
        secrets.delete_secret("oapw:llm", "azure_openai")
    assert secrets.get_secret("oapw:llm", "azure_openai") == "from-vault"


def test_delete_from_file(hosted):
    secrets.set_secret("oapw:persona", "p:qa:admin", "pw")
    secrets.delete_secret("oapw:persona", "p:qa:admin")
    assert secrets.get_secret("oapw:persona", "p:qa:admin") == ""


def test_provider_secret_uses_the_backend(hosted, monkeypatch):
    monkeypatch.setenv("OAPW_SECRET__OAPW_LLM__AZURE_OPENAI", "k-vault")
    assert registry.secret("azure_openai") == "k-vault"
    assert registry.has_secret("azure_openai")
    registry.set_secret("anthropic", "  k-typed  ")                 # stored, trimmed
    assert registry.secret("anthropic") == "k-typed"
    registry.set_secret("anthropic", "")                            # empty removes it
    assert registry.secret("anthropic") == ""


def test_atlassian_token_uses_the_backend(hosted, monkeypatch):
    from oapw.enterprise.atlassian_client import AtlassianClient
    AtlassianClient.save_token("qa@example.com", "tok")
    assert secrets.get_secret("oapw:atlassian", "qa@example.com") == "tok"


def _kv_to_env(name: str) -> str:
    """What infra/azure/vm/oapw-secrets.sh does to a Key Vault secret name."""
    return name.upper().replace("-", "_")


def _slug(s: str) -> str:
    """What infra/azure/scripts/set-secret.sh does to a service or key."""
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


@pytest.mark.parametrize(("service", "key"), [
    ("oapw:llm", "voyage"),
    ("oapw:llm", "azure_openai"),
    ("oapw:atlassian", "qa.lead@example.com"),
    ("oapw:persona", "acme-portal:qa:qa-admin"),
    ("oapw:connector", "acme-portal:jira-1:token"),
])
def test_key_vault_names_map_to_the_variables_the_app_reads(service, key):
    kv_name = f"oapw-secret--{_slug(service)}--{_slug(key)}"
    assert re.fullmatch(r"[0-9a-zA-Z-]{1,127}", kv_name)
    assert _kv_to_env(kv_name) == secrets.env_var_name(service, key)


def test_bicep_names_the_openai_key_secret_as_the_provider_reads_it():
    root = Path(__file__).resolve().parents[2]
    bicep = (root / "infra/azure/modules/openai.bicep").read_text()
    name = re.search(r"name: '(oapw-secret--[a-z0-9-]+)'", bicep).group(1)
    assert _kv_to_env(name) == secrets.env_var_name(registry.KEYRING_SERVICE, "azure_openai")
