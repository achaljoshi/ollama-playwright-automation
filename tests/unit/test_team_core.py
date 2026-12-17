"""Team core: environments, policy, approvals, board, evidence gate and dispatcher (no browser, no model)."""

from __future__ import annotations

import pytest
from oapw.core.config import reset_config
from oapw.team import agents as registry
from oapw.team import approvals, board, dispatcher, gates, llm
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.envs import EnvError, EnvProfile, is_prod_host, load_env
from oapw.team.evidence import EvidenceBundle
from oapw.team.policy import Policy
from oapw.team.store import stop_file, team_dir

QA_WEB = "https://app.qa.acme-portal.test"
QA_API = "https://api.qa.acme-portal.test"


@pytest.fixture(autouse=True)
def team_home(tmp_path, monkeypatch):
    import os

    from oapw.team import envs
    monkeypatch.setattr(envs, "_load_dotenv", lambda: None)          # never the developer's own .env
    for key in [k for k in os.environ if k.startswith("OAPW_URL_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OAPW_PROJECT_FILE", raising=False)
    monkeypatch.setenv("OAPW_PRODUCTION_HOSTS", "acme-portal.com")
    monkeypatch.setenv("OAPW_URL_QA_PORTAL_WEB", QA_WEB)
    monkeypatch.setenv("OAPW_URL_QA_PORTAL_API", QA_API)
    monkeypatch.setenv("OAPW_URL_STG_PORTAL_WEB", "https://app.stg.acme-portal.test")
    monkeypatch.setenv("OAPW_URL_RC_PORTAL_WEB", "https://app.rc.acme-portal.test")
    monkeypatch.setenv("OAPW_URL_PROD_PORTAL_WEB", "https://app.acme-portal.com")
    reset_config()
    llm.reset()
    yield tmp_path
    for name in list(registry.names()):
        if name.startswith(("fake_", "reviewer")):
            registry.unregister(name)


def _qa() -> EnvProfile:
    return load_env("qa")


# ── Environments ──────────────────────────────────────────────────────────────

def test_prod_is_refused_under_every_name():
    for name in ("prod", "production", "PRD"):
        with pytest.raises(EnvError, match="is production"):
            load_env(name)


def test_unknown_env_is_refused():
    with pytest.raises(EnvError, match="Unknown environment"):
        load_env("nowhere")


def test_env_profile_resolves_services_and_aliases():
    qa = _qa()
    assert qa.web_url == QA_WEB
    assert qa.url("api") == QA_API and qa.url("portal") == QA_WEB and qa.url("nothing") == ""
    assert "app.qa.acme-portal.test" in qa.hosts
    assert load_env("staging").name == "stg"


def test_prod_hosts_detected():
    assert is_prod_host("app.acme-portal.com")
    assert is_prod_host("anything.acme-portal.com")
    assert not is_prod_host("app.qa.acme-portal.test")


# ── Policy ────────────────────────────────────────────────────────────────────

def test_policy_blocks_prod_even_for_reads():
    p = Policy(env=_qa(), agent="smoke")
    assert not p.check("GET", "https://app.acme-portal.com/").allowed


def test_policy_reads_allowed_writes_need_capability():
    reader = Policy(env=_qa(), agent="smoke", may_write=False)
    writer = Policy(env=_qa(), agent="functional", may_write=True)
    assert reader.check("GET", QA_WEB + "/workers").allowed
    assert not reader.check("POST", QA_API + "/api/workers").allowed
    assert reader.check("POST", QA_API + "/api/auth/login").allowed       # login is always allowed
    assert writer.check("POST", QA_API + "/api/workers").allowed


def test_policy_blocks_writes_outside_the_environment():
    writer = Policy(env=_qa(), agent="functional", may_write=True)
    assert not writer.check("POST", "https://telemetry.example.com/collect").allowed
    assert not writer.check("POST", "https://app.dev.acme-portal.test/api/workers").allowed


def test_policy_stg_is_read_mostly_and_rc_uses_allowlist():
    stg = Policy(env=load_env("stg"), agent="functional", may_write=True)
    assert not stg.check("POST", "https://app.stg.acme-portal.test/api/workers").allowed
    assert stg.check("POST", "https://app.stg.acme-portal.test/api/token").allowed
    rc = Policy(env=load_env("rc"), agent="functional", may_write=True, allow_write_paths=(r"^/api/notes",))
    assert rc.check("POST", "https://app.rc.acme-portal.test/api/notes/1").allowed
    assert not rc.check("POST", "https://app.rc.acme-portal.test/api/workers").allowed


def test_policy_allows_sign_in_through_an_identity_provider_only():
    cognito = "https://cognito-idp.us-west-2.amazonaws.com/"
    target = lambda op: {"X-Amz-Target": f"AWSCognitoIdentityProviderService.{op}"}  # noqa: E731
    for env in ("qa", "stg"):                                   # even read-mostly stg, even a non-writer
        p = Policy(env=load_env(env), agent="sign-in-check", may_write=False)
        assert p.check("POST", cognito, target("InitiateAuth")).allowed
        assert p.check("POST", cognito, target("RespondToAuthChallenge")).allowed
        assert p.check("POST", cognito, {"x-amz-target": "AWSCognitoIdentityProviderService.GetTokensFromRefreshToken"}).allowed
        for op in ("SignUp", "ChangePassword", "UpdateUserAttributes", "DeleteUser", "ForgotPassword"):
            assert not p.check("POST", cognito, target(op)).allowed, op
        assert not p.check("POST", cognito).allowed             # no operation named: blocked
    from dataclasses import replace
    pinned = replace(_qa(), login_hosts=("acme.us.auth0.com", "acme.okta.com"))
    writer = Policy(env=pinned, agent="functional", may_write=True)
    assert writer.check("POST", "https://acme.us.auth0.com/oauth/token").allowed
    assert writer.check("POST", "https://login.microsoftonline.com/tenant/oauth2/v2.0/token").allowed
    assert writer.check("POST", "https://acme.okta.com/api/v1/authn").allowed
    assert not writer.check("POST", "https://acme.us.auth0.com/dbconnections/signup").allowed
    assert not writer.check("POST", "https://acme.okta.com/api/v1/users").allowed
    assert not writer.check("POST", "https://cognito-idp.evil.example.com/").allowed   # look-alike host
    assert not writer.check("GET", "https://app.acme-portal.com/oauth2/token").allowed  # production still wins
    # Tenant providers must be pinned by exact host: another tenant is refused.
    assert not writer.check("POST", "https://other.us.auth0.com/oauth/token").allowed
    assert writer.check("POST", "https://acme.us.auth0.com/u/login").allowed
    unpinned = Policy(env=_qa(), agent="functional", may_write=True)
    assert not unpinned.check("POST", "https://acme.us.auth0.com/u/login").allowed
    # Cognito identity-pool credential minting is not sign-in.
    p = Policy(env=_qa(), agent="sign-in-check", may_write=False)
    for op in ("GetId", "GetCredentialsForIdentity", "GetOpenIdToken"):
        assert not p.check("POST", cognito, target(op)).allowed, op


def test_policy_project_sign_in_hosts():
    from dataclasses import replace
    qa = replace(_qa(), login_hosts=("auth.acme-portal.test",))
    p = Policy(env=qa, agent="sign-in-check")
    assert p.check("POST", "https://auth.acme-portal.test/realms/acme/protocol/openid-connect/token").allowed
    assert not p.check("POST", "https://auth.acme-portal.test/admin/realms/acme/users").allowed
    assert not Policy(env=_qa(), agent="sign-in-check").check(
        "POST", "https://auth.acme-portal.test/realms/acme/protocol/openid-connect/token").allowed


def test_policy_stop_blocks_every_write_and_ledgers_it():
    stop_file().write_text("test")
    p = Policy(env=_qa(), agent="functional", may_write=True)
    assert not p.enforce("POST", QA_API + "/api/workers").allowed
    assert p.blocked and "STOP" in p.blocked[0]
    ledger_text = "".join(f.read_text() for f in (team_dir() / "ledger").glob("*.tsv"))
    assert "BLOCKED" in ledger_text


# ── Approvals ─────────────────────────────────────────────────────────────────

def test_cards_dedupe_answer_apply_and_ack():
    q1 = approvals.ask("kb_proposal", "curator", "Field renamed", "body", ["Approve", "Reject"], dedupe_key="k1")
    assert approvals.ask("kb_proposal", "curator", "again", "body", ["Approve", "Reject"], dedupe_key="k1") == q1

    seen = []
    approvals.register_applier("kb_proposal", lambda c: seen.append(c.id) or "upserted")
    approvals.answer(q1, 1, "looks right")
    assert approvals.apply_answered() == [(q1, "upserted")]
    assert seen == [q1]
    card = approvals.get(q1)
    assert card.status == "applied" and card.approver

    assert [c.id for c in approvals.pending_for("curator")] == [q1]
    approvals.ack(q1, "done")
    assert approvals.pending_for("curator") == []


def test_rejected_proposal_is_remembered():
    q = approvals.ask("kb_proposal", "curator", "t", "b", ["Approve", "Reject"], dedupe_key="dup")
    approvals.answer(q, 2)
    assert approvals.was_rejected("dup", reject_option=2)
    assert not approvals.was_rejected("other", reject_option=2)


def test_card_validation():
    with pytest.raises(ValueError):
        approvals.ask("nonsense", "x", "t", "b", ["a", "b"])
    q = approvals.ask("question", "x", "t", "b", ["a", "b"])
    with pytest.raises(ValueError):
        approvals.answer(q, 3)


# ── Board ─────────────────────────────────────────────────────────────────────

def test_board_claim_is_atomic_and_rollup_follows_items():
    task = board.create_task("login works", "qa")
    item = board.add_item(task.id, "fake_ok", "check login")
    assert board.claim(item.id, "a") is True
    assert board.claim(item.id, "b") is False
    board.move(item.id, "done", "test", verdict="passed")
    assert board.get_task(task.id).status == "done"

    item2 = board.add_item(task.id, "fake_ok", "another")
    board.move(item2.id, "done", "test", verdict="failed")
    assert board.rollup_task(task.id) == "failed"


# ── Evidence gate ─────────────────────────────────────────────────────────────

def test_gate_requires_cited_existing_evidence(tmp_path):
    ev = EvidenceBundle("W9", 1, "qa", "fake")
    ev.record("login form shows", "passed", ["shots/missing.png"])
    ev.save()
    result = gates.check(ev.dir, "qa")
    assert not result.ok and "missing file" in result.reason

    ev2 = EvidenceBundle("W10", 1, "qa", "fake")
    ref = ev2.http("GET", QA_WEB + "/", 200, None, "<html>ok</html>")
    ev2.record("home answers 200", "passed", [ref])
    ev2.record("not checkable here", "unverified", explanation="needs a worker account")
    ev2.save()
    assert gates.check(ev2.dir, "qa").ok
    assert not gates.check(ev2.dir, "stg").ok          # env mismatch


def test_gate_catches_secrets_and_http_is_masked():
    ev = EvidenceBundle("W11", 1, "qa", "fake")
    ref = ev.http("POST", QA_API + "/api/token", 200, {"password": "hunter2"}, {"token": "abc"})
    ev.record("token issued", "passed", [ref])
    ev.save()
    assert "hunter2" not in (ev.dir / ref).read_text()
    assert gates.check(ev.dir, "qa").ok

    (ev.dir / "notes.txt").write_text("Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123")
    assert not gates.check(ev.dir, "qa").ok


# ── Dispatcher (fake agents, no browser, no model) ────────────────────────────

def _fake(name: str, verdict: str = "passed", model: str | None = None, behaviour=None):
    class _Agent(QaAgent):
        reviewable = False

        async def run(self, ctx: AgentContext) -> AgentResult:
            if behaviour:
                return await behaviour(ctx)
            ref = ctx.evidence.http("GET", ctx.env.web_url, 200, None, "ok")
            ctx.evidence.record(f"{name} criterion", verdict, [ref])
            return AgentResult(verdict=verdict, summary=f"{name} {verdict}")

    _Agent.name = name
    registry.register(_Agent)
    return _Agent


async def test_smoke_failure_blocks_the_rest_of_the_env():
    _fake("fake_smoke", verdict="failed")
    _fake("fake_func")
    task = board.create_task("t", "qa")
    smoke = board.add_item(task.id, "fake_smoke", "smoke")
    func = board.add_item(task.id, "fake_func", "func", depends_on=[smoke.id])
    await dispatcher.dispatch_once()
    assert board.get_item(smoke.id).verdict == "failed"
    f = board.get_item(func.id)
    assert f.stage == "blocked" and "dependency failed" in f.reason
    assert board.get_task(task.id).status == "failed"


async def test_reviewable_result_goes_through_the_reviewer():
    class Worker(QaAgent):
        name = "fake_worker"
        reviewable = True

        async def run(self, ctx):
            ref = ctx.evidence.http("GET", ctx.env.web_url, 200, None, "ok")
            ctx.evidence.record("c1", "passed", [ref])
            return AgentResult(verdict="passed", summary="claims pass")

    async def review(ctx):
        ref = ctx.evidence.http("GET", ctx.env.web_url, 200, None, "re-checked")
        ctx.evidence.record("c1 re-judged", "failed", [ref])
        return AgentResult(verdict="failed", summary="evidence shows a failure")

    registry.register(Worker)
    _fake("reviewer", behaviour=review)
    task = board.create_task("t", "qa")
    item = board.add_item(task.id, "fake_worker", "work")
    await dispatcher.dispatch_once()
    final = board.get_item(item.id)
    assert final.stage == "done" and final.verdict == "failed"      # the reviewer's verdict wins
    assert "reviewed by" in final.reason


async def test_needs_answer_waits_for_the_owner_then_resumes():
    async def ask_first(ctx):
        if not ctx.answers:
            qid = ctx.ask("Which role?", "AC is unclear", ["Admin", "Worker"])
            return AgentResult(verdict="unverified", needs_answer=qid)
        ref = ctx.evidence.http("GET", ctx.env.web_url, 200, None, ctx.answers[0].answer_label)
        ctx.evidence.record("role check", "passed", [ref])
        return AgentResult(verdict="passed", summary=f"used {ctx.answers[0].answer_label}")

    _fake("fake_asker", behaviour=ask_first)
    task = board.create_task("t", "qa")
    item = board.add_item(task.id, "fake_asker", "ask")
    await dispatcher.dispatch_once()
    assert board.get_item(item.id).stage == "needs_answer"
    assert board.get_task(task.id).status == "needs_answer"

    qid = board.get_item(item.id).result["needs_answer"]
    approvals.answer(qid, 2)
    await dispatcher.dispatch_once()
    done = board.get_item(item.id)
    assert done.stage == "done" and done.result["summary"] == "used Worker"
    assert approvals.get(qid).ack_at


async def test_errors_retry_then_fail_and_policy_violations_block():
    calls = {"n": 0}

    async def boom(ctx):
        calls["n"] += 1
        raise RuntimeError("page crashed")

    async def write_prod(ctx):
        ctx.policy.assert_allowed("POST", "https://app.acme-portal.com/api/x")
        return AgentResult(verdict="passed")

    _fake("fake_boom", behaviour=boom)
    _fake("fake_bad", behaviour=write_prod)
    task = board.create_task("t", "qa")
    a = board.add_item(task.id, "fake_boom", "boom")
    b = board.add_item(task.id, "fake_bad", "bad")
    await dispatcher.dispatch_once()
    assert calls["n"] == 2 and board.get_item(a.id).stage == "failed"
    blocked = board.get_item(b.id)
    assert blocked.stage == "blocked" and "production host" in blocked.reason


async def test_budget_and_stop_and_unknown_agent(monkeypatch):
    import asyncio

    (team_dir() / "agents.toml").write_text('[agents.fake_slow]\nbudget_s = 1\nmax_attempts = 1\n')

    async def slow(ctx):
        await asyncio.sleep(5)
        return AgentResult(verdict="passed")

    _fake("fake_slow", behaviour=slow)
    task = board.create_task("t", "qa")
    slow_item = board.add_item(task.id, "fake_slow", "slow")
    ghost = board.add_item(task.id, "fake_ghost", "nobody runs this")
    await dispatcher.dispatch_once()
    assert board.get_item(slow_item.id).stage == "blocked"
    assert "budget" in board.get_item(slow_item.id).reason
    assert board.get_item(ghost.id).stage == "blocked"

    _fake("fake_ok")
    later = board.add_item(task.id, "fake_ok", "later")
    dispatcher.stop("lunch")
    report = await dispatcher.dispatch_once()
    assert report.stopped and board.get_item(later.id).stage == "queued"
    dispatcher.resume()
    await dispatcher.dispatch_once()
    assert board.get_item(later.id).stage == "done"


async def test_judge_model_items_run_after_default_model_items():
    order: list[str] = []
    (team_dir() / "agents.toml").write_text('[agents.fake_judge]\nmodel = "judge"\n')

    def recorder(name):
        async def run(ctx):
            order.append(name)
            ref = ctx.evidence.http("GET", ctx.env.web_url, 200, None, "ok")
            ctx.evidence.record("c", "passed", [ref])
            return AgentResult(verdict="passed")
        return run

    _fake("fake_judge", behaviour=recorder("judge"))
    _fake("fake_small", behaviour=recorder("small"))
    task = board.create_task("t", "qa")
    board.add_item(task.id, "fake_judge", "j")
    board.add_item(task.id, "fake_small", "s")
    await dispatcher.dispatch_once()
    assert order == ["small", "judge"]


# ── Verdict reconciliation (issue #11) ────────────────────────────────────────

async def test_claimed_pass_with_only_unverified_criteria_is_not_done():
    async def behaviour(ctx):
        ctx.evidence.record("c1", "unverified", explanation="could not check")
        return AgentResult(verdict="passed", summary="claims pass anyway")

    _fake("fake_lax", behaviour=behaviour)
    task = board.create_task("t", "qa")
    item = board.add_item(task.id, "fake_lax", "work")
    await dispatcher.dispatch_once()
    final = board.get_item(item.id)
    assert final.stage in ("queued", "blocked") and final.verdict != "passed"
    assert "verdict mismatch" in final.reason


async def test_claimed_pass_over_a_failed_criterion_is_overridden():
    async def behaviour(ctx):
        ref = ctx.evidence.http("GET", ctx.env.web_url, 200, None, "ok")
        ctx.evidence.record("c1", "passed", [ref])
        ctx.evidence.record("c2", "failed", [ref], "error banner shown")
        return AgentResult(verdict="passed", summary="claims pass anyway")

    _fake("fake_lax2", behaviour=behaviour)
    task = board.create_task("t", "qa")
    item = board.add_item(task.id, "fake_lax2", "work")
    await dispatcher.dispatch_once()
    final = board.get_item(item.id)
    assert final.stage == "done" and final.verdict == "failed"


def test_gate_catches_deterministic_contradictions():
    ev = EvidenceBundle("W20", 1, "qa", "fake")
    ref = ev.http("GET", QA_API + "/api/notes", 500, None, "boom")
    ev.record("notes return 200", "passed", [ref], "got 500", method="deterministic",
              expected="200", actual="500")
    ev.save()
    result = gates.check(ev.dir, "qa")
    assert not result.ok and "deterministic" in result.reason

    ev2 = EvidenceBundle("W21", 1, "qa", "fake")
    ref2 = ev2.http("GET", QA_API + "/api/notes", 500, None, "boom")
    # Values agree with each other but not with the cited HTTP evidence.
    ev2.record("notes return 200", "passed", [ref2], "got 200", method="deterministic",
               expected="200", actual="200")
    ev2.save()
    result2 = gates.check(ev2.dir, "qa")
    assert not result2.ok and "HTTP evidence" in result2.reason

    ev3 = EvidenceBundle("W22", 1, "qa", "fake")
    ref3 = ev3.http("GET", QA_API + "/api/notes", 200, None, "ok")
    ev3.record("notes return 200", "passed", [ref3], "got 200", method="deterministic",
               expected="[200, 201]", actual="200")
    ev3.save()
    assert gates.check(ev3.dir, "qa").ok


def test_gate_flags_unsupported_deterministic_claims_and_recomputes_overall():
    ev = EvidenceBundle("W23", 1, "qa", "fake")
    ref = ev.http("GET", QA_WEB + "/", 200, None, "ok")
    ev.record("looks right", "passed", [ref], "looks fine", method="deterministic")
    ev.record("checked properly", "passed", [ref], "got 200", method="deterministic",
              expected="200", actual="200")
    ev.record("not checkable", "unverified", explanation="needs a worker account")
    ev.save()
    result = gates.check(ev.dir, "qa")
    assert result.ok and result.overall == "unverified"
    assert any("looks right" in w and "no compared values" in w for w in result.warnings)
    assert not any("checked properly" in w for w in result.warnings)


async def test_model_unavailable_blocks_the_item_with_the_reason():
    from oapw.llm.base import ModelUnavailable

    class Needy(QaAgent):
        name = "fake_needy"
        reviewable = False

        async def run(self, ctx):
            raise ModelUnavailable("the step agent needs Ollama")

    registry.register(Needy)
    task = board.create_task("t", "qa")
    item = board.add_item(task.id, "fake_needy", "work")
    await dispatcher.dispatch_once()
    final = board.get_item(item.id)
    assert final.stage == "blocked" and "model unavailable: the step agent needs Ollama" in final.reason
