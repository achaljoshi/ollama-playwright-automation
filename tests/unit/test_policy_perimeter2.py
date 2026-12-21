"""Issue #18 — policy perimeter completion: canonical hosts, prod-named
envs, dot-segment paths, encoded substitutions, credential destinations,
legacy CLI refusal."""

from __future__ import annotations

import pytest
from oapw.core.config import reset_config
from oapw.team import llm
from oapw.team.envs import canonical_host, is_prod_host, load_env
from oapw.team.policy import Policy

QA_WEB = "https://app.qa.acme-portal.test"


@pytest.fixture(autouse=True)
def team_home(tmp_path, monkeypatch):
    import os

    from oapw.team import envs
    monkeypatch.setattr(envs, "_load_dotenv", lambda: None)
    for key in [k for k in os.environ if k.startswith("OAPW_URL_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    monkeypatch.setenv("OAPW_PRODUCTION_HOSTS", "acme-portal.com")
    monkeypatch.setenv("OAPW_URL_QA_PORTAL_WEB", QA_WEB)
    monkeypatch.setenv("OAPW_URL_STG_PORTAL_WEB", "https://app.stg.acme-portal.test")
    reset_config()
    llm.reset()
    yield tmp_path


def test_canonical_host_variants_match_production():
    assert canonical_host("APP.ACME-PORTAL.COM.") == "app.acme-portal.com"
    assert is_prod_host("acme-portal.com.")
    assert is_prod_host("APP.ACME-PORTAL.COM.")
    assert not is_prod_host("app.qa.acme-portal.test")


def test_prod_named_env_is_production():
    from oapw.project.profile import Environment
    assert Environment(name="prod-eu", mode="full").is_production
    assert Environment(name="live_2", mode="full").is_production
    assert not Environment(name="qa", mode="full").is_production
    assert not Environment(name="product", mode="full").is_production


def test_dot_segment_path_is_checked_normalized():
    stg = "https://app.stg.acme-portal.test"
    p = Policy(env=load_env("stg"), agent="api", may_write=True)  # read_mostly
    # /api/login/../../admin/delete resolves to /admin/delete — not a login,
    # so read_mostly refuses it; the plain login path is still allowed.
    assert not p.check("POST", f"{stg}/api/login/../../admin/delete").allowed
    assert p.check("POST", f"{stg}/api/login").allowed


def test_placeholder_values_are_percent_encoded():
    from oapw.team.agents.api import fill_placeholders
    filled, missing = fill_placeholders("/api/items/{id}", {"id": "../../admin"})
    assert missing == []
    assert filled == "/api/items/..%2F..%2Fadmin"


def test_auth_url_never_embeds_token_into_refused_destinations():
    from oapw.knowledge.connectors import auth_url
    meta = "https://169.254.169.254/repos/x.git"
    assert auth_url("github", meta, "sekret-token") == meta
    ok = auth_url("github", "https://github.com/acme/repo.git", "sekret-token")
    assert "x-access-token" in ok and "sekret-token" in ok


def test_atlassian_client_refuses_plain_http():
    from oapw.enterprise.atlassian_client import AtlassianClient
    with pytest.raises(ValueError, match="https"):
        AtlassianClient(base_url="http://attacker.example", email="a@b.c", api_token="t")
    AtlassianClient(base_url="https://acme.atlassian.net", email="a@b.c", api_token="t")


def test_legacy_run_goal_refuses_production_url(monkeypatch):
    monkeypatch.setenv("OAPW_PRODUCTION_HOSTS", "prod.example.com")
    from oapw.cli.main import app
    from typer.testing import CliRunner
    result = CliRunner().invoke(app, ["run", "goal", "look around",
                                      "--url", "https://prod.example.com./home"])
    assert result.exit_code == 2
    assert "production" in result.output.lower()
