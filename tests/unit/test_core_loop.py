"""Issue #17 — drive the real core loop once, end to end.

A real Planner (only its LLM transport stubbed) produces a plan; a real
Executor + real LocatorResolver carry it out against a real Chromium page
holding a login form. If Executor ever stops calling the resolver, or the
planner wiring breaks, this fails — the mock-around tests cannot see that.
Skips cleanly where no Chromium is installed.
"""

from __future__ import annotations

import pytest
from oapw.agents.executor import Executor
from oapw.agents.models import Step, StepAction
from oapw.agents.planner import Planner
from oapw.core.config import reset_config

LOGIN_HTML = """
<html><body>
  <form id="login">
    <label>Email <input type="email" name="email"></label>
    <label>Password <input type="password" name="password"></label>
    <button type="submit">Sign in</button>
  </form>
  <p id="welcome" hidden>Welcome back</p>
  <script>
    document.getElementById('login').addEventListener('submit', (e) => {
      e.preventDefault();
      document.getElementById('welcome').hidden = false;
    });
  </script>
</body></html>
"""


class _StubLLM:
    """Stands in for the model transport: planning returns a fixed plan."""

    def prompt_hash(self, text: str, model: str, temperature: float) -> str:
        import hashlib
        return hashlib.blake2b(text.encode(), digest_size=16).hexdigest()

    async def generate_structured(self, *, prompt, schema, model, temperature, system):
        return schema.model_validate({
            "goal": "log in",
            "steps": [
                {"action": "fill", "target": "Email", "value": "qa@example.com",
                 "description": "fill the email field"},
                {"action": "fill", "target": "Password", "value": "s3cret",
                 "description": "fill the password field"},
                {"action": "click", "target": "Sign in",
                 "description": "submit the login form"},
            ],
        })


@pytest.fixture(autouse=True)
def _cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("OAPW_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OAPW_HOME", str(tmp_path / "home"))
    reset_config()
    yield
    reset_config()


async def test_real_planner_executor_resolver_login_flow():
    from playwright.async_api import async_playwright

    try:
        pw = await async_playwright().start()
        browser = await pw.chromium.launch()
    except Exception:
        pytest.skip("no Chromium available in this environment")

    try:
        page = await browser.new_page()
        await page.set_content(LOGIN_HTML)

        planner = Planner(ollama=_StubLLM(), model="stub")  # type: ignore[arg-type]
        plan = await planner.plan("log in with the form", page)
        assert [s.action for s in plan.steps] == [StepAction.FILL, StepAction.FILL, StepAction.CLICK]

        executor = Executor(ollama=_StubLLM(), model="stub")  # type: ignore[arg-type]
        results = await executor.execute_plan(plan.steps, page)
        assert all(r.success for r in results), [r.error for r in results]
        assert await page.locator("#welcome").is_visible()
        assert await page.locator("input[name=email]").input_value() == "qa@example.com"
    finally:
        await browser.close()
        await pw.stop()


async def test_ai_assert_does_not_pass_unconditionally(monkeypatch):
    """ai_assert must consult the model judgement path, not rubber-stamp."""

    # With the assertion cache disabled and no model answer available, an
    # assertion about absent content must not come back passed.
    monkeypatch.setenv("OAPW_DISABLE_LLM_ASSERT_CACHE", "1")
    reset_config()
    from playwright.async_api import async_playwright

    try:
        pw = await async_playwright().start()
        browser = await pw.chromium.launch()
    except Exception:
        pytest.skip("no Chromium available in this environment")
    try:
        page = await browser.new_page()
        await page.set_content("<html><body><p>hello</p></body></html>")
        calls = {"n": 0}

        class _RefusingLLM:
            def prompt_hash(self, text, model, temperature):
                return "x"

            async def generate_structured(self, **kwargs):
                calls["n"] += 1
                raise RuntimeError("no model in test")

        executor = Executor(ollama=_RefusingLLM(), model="stub")  # type: ignore[arg-type]
        step = Step(action=StepAction.ASSERT, target="the dashboard shows revenue charts",
                    description="assert revenue charts are shown")
        result = await executor.execute_step(step, page)
        assert result.success is False
    finally:
        await browser.close()
        await pw.stop()
