"""Issue #14 — judging quality: model recording, confidence floor,
screenshot-only evidence, JSON repair, config anchoring."""

from __future__ import annotations

import pytest
from oapw.core.config import OapwConfig, reset_config
from oapw.team import agents as registry
from oapw.team import board, llm
from oapw.team.agents.base import AgentContext
from oapw.team.agents.models import ReviewJudgment
from oapw.team.agents.reviewer import Reviewer
from oapw.team.config import agent_config
from oapw.team.envs import load_env
from oapw.team.evidence import EvidenceBundle
from oapw.team.llm import TeamLLM
from oapw.team.policy import Policy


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
    monkeypatch.setenv("OAPW_URL_QA_PORTAL_WEB", "https://app.qa.acme-portal.test")
    reset_config()
    llm.reset()
    yield tmp_path
    for name in list(registry.names()):
        if name.startswith(("fake_", "reviewer")):
            registry.unregister(name)


def _ctx(agent: str, spec: dict | None = None) -> AgentContext:
    task = board.create_task("T", "qa")
    item = board.add_item(task.id, agent, "x", spec or {})
    e = load_env("qa")
    return AgentContext(task=task, item=item, env=e, policy=Policy(env=e, agent=agent),
                        evidence=EvidenceBundle(item.id, 1, "qa", agent),
                        llm=TeamLLM(agent, "default"), config=agent_config(agent))


class _StubLLM:
    def __init__(self, judgment: ReviewJudgment):
        self._judgment = judgment
        self.last_model = "stub-model"
        self.last_downgraded = False

    async def structured(self, prompt, schema, **kwargs):
        return self._judgment


async def test_low_confidence_real_bug_is_floored_to_unclear():
    ctx = _ctx("reviewer")
    ctx.llm = _StubLLM(ReviewJudgment(verdict="failed", classification="real_bug",
                                      confidence=0.3, explanation="maybe a bug"))  # type: ignore[assignment]
    j = await Reviewer()._ask(ctx, "the thing works", "evidence", "")
    assert j.verdict == "unverified"
    assert j.classification == "unclear"
    assert j.model == "stub-model"


async def test_screenshot_only_criterion_is_unverified():
    # Target item whose evidence bundle holds one criterion backed only by a PNG.
    task = board.create_task("T", "qa")
    target = board.add_item(task.id, "functional", "x", {})
    bundle = EvidenceBundle(target.id, 1, "qa", "functional")
    shot = bundle.dir / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n")
    bundle.record("the chart is visible", "passed", ["shot.png"], "looked fine", method="llm")
    bundle.save()

    ctx = _ctx("reviewer", {"target": target.id, "evidence_dir": str(bundle.dir)})
    ctx.llm = _StubLLM(ReviewJudgment(verdict="passed", confidence=0.99,  # type: ignore[assignment]
                                      explanation="the model would have passed it blind"))
    result = await Reviewer().run(ctx)
    entry = result.data["criteria"][0]
    assert entry["verdict"] == "unverified"
    assert "screenshot-only" in entry["explanation"]


def test_repair_json_handles_fences_and_prose():
    from oapw.core.ollama_client import _repair_json
    assert _repair_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert _repair_json('Here is the answer: {"a": 2} hope that helps') == {"a": 2}
    assert _repair_json('{"a": 3}') == {"a": 3}


def test_relative_data_dir_anchors_to_oapw_home(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    cfg = OapwConfig(data_dir=".oapw")  # type: ignore[arg-type]
    assert cfg.data_dir.is_absolute()
    assert str(cfg.data_dir).startswith(str(tmp_path / "home"))
