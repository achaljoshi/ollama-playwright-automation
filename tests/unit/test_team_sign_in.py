"""Signing in through a slow identity provider: wait for the app, but fail at once on a real error."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from oapw.project import Persona
from oapw.team.agents import common

PAGE = """<html><body><form id="f"><input type="email" name="email"><input type="password" name="password">
<button type="submit">Sign in</button></form><div id="msg"></div>
<script>
document.getElementById('f').addEventListener('submit', (e) => {
  e.preventDefault();
  const pw = e.target.password.value;
  if (pw === 'wrong') { document.getElementById('msg').outerHTML = '<div role="alert">Incorrect username or password.</div>'; return; }
  if (pw === 'silent') return;
  document.getElementById('msg').textContent = 'Loading…';          // provider calls, then the app loads
  setTimeout(() => { document.body.innerHTML = '<h1>Welcome</h1>'; }, 3000);
});
</script></body></html>"""


@pytest.fixture
async def page():
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        pg = await browser.new_page()
        await pg.route("https://app.acme-portal.test/**",
                       lambda route: route.fulfill(status=200, content_type="text/html", body=PAGE))
        yield pg
        await browser.close()


ENV = SimpleNamespace(login_url="https://app.acme-portal.test/login", web_url="https://app.acme-portal.test",
                      url=lambda key: "")
USER = Persona(name="qa-admin", env="qa", username="admin@acme-portal.test", role="admin")


async def test_slow_sign_in_is_waited_for(page):
    assert (await common.sign_in(page, ENV, USER, "right")).startswith("https://app.acme-portal.test")
    assert await page.get_by_text("Welcome").count() == 1


async def test_sign_in_error_on_the_page_fails_at_once(page):
    start = time.monotonic()
    with pytest.raises(common.LoginError, match="Incorrect username or password"):
        await common.sign_in(page, ENV, USER, "wrong")
    assert time.monotonic() - start < 10


async def test_sign_in_that_never_finishes_fails_after_the_wait(page, monkeypatch):
    monkeypatch.setattr(common, "SIGN_IN_WAIT_S", 2)
    with pytest.raises(common.LoginError, match="stayed on the login form for 2 s"):
        await common.sign_in(page, ENV, USER, "silent")


def test_route_templates_are_filled_or_refused():
    from oapw.team.agents.api import fill_placeholders
    assert fill_placeholders("/api/projects/:projectId/forms", {"project_id": "42", "run": "r1"}) == ("/api/projects/42/forms", [])
    assert fill_placeholders("/api/items/{itemId}", {"itemid": "7"}) == ("/api/items/7", [])
    assert fill_placeholders("/api/projects/:projectId/consent-forms", {}) == ("/api/projects/:projectId/consent-forms", ["projectId"])
    assert fill_placeholders("/api/users/<id>", {}) [1] == ["id"]
    assert fill_placeholders("/api/health?x=1", {}) == ("/api/health?x=1", [])
