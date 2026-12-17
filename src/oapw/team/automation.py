"""Automation Engineer support: a self-contained Playwright TypeScript project, proving a generated test,
and committing it to the team's automation repository with a pull/merge request.

The generated project lives in the repository's configured folder (default ``tests/e2e``) and never
touches the rest of the repository:

    package.json            @playwright/test, pinned to the version this app uses (shares its browsers)
    playwright.config.ts    baseURL and credentials from environment variables, a sign-in setup project
    auth.setup.ts           signs in once per run; the session is kept in .auth/ (git-ignored)
    fixtures.ts             blocks production hosts and, on read-only environments, every write
    pages/*.page.ts         page objects
    specs/*.spec.ts         the tests

No password or token is ever written into a file: tests read E2E_BASE_URL, E2E_USERNAME and
E2E_PASSWORD from the environment (CI secrets in the repository; this app's keyring when it verifies).

A test is only proposed after it has (1) passed three times in a row and (2) failed when one of its
assertions was deliberately broken, so it is stable and can actually catch a regression.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

import httpx

from oapw.team import ledger
from oapw.team.store import connect, now, team_dir

PROVIDERS = ("github", "gitlab", "bitbucket", "azure", "git")


class AutomationError(RuntimeError):
    pass


def playwright_version() -> str:
    from importlib.metadata import version
    try:
        return version("playwright")
    except Exception:
        return "1.60.0"


def slug(text: str, limit: int = 48) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit] or "test"


def class_name(text: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", text)[:4]
    return ("".join(w[:1].upper() + w[1:] for w in words) or "Main") + "Page"


# ── The project skeleton ──────────────────────────────────────────────────────

def scaffold(login_path: str = "", username_selector: str = "", password_selector: str = "",
             submit_selector: str = "") -> dict[str, str]:
    """The files of a self-contained Playwright TypeScript project (paths relative to its folder)."""
    user = json.dumps(username_selector or "input[type=email], input[autocomplete=username], input[name*=user i], input[name*=email i]")
    pw = json.dumps(password_selector or "input[type=password]")
    submit = json.dumps(submit_selector or "button[type=submit]")
    return {
        "package.json": json.dumps({
            "name": "e2e-tests", "private": True,
            "scripts": {"test": "playwright test", "report": "playwright show-report"},
            "devDependencies": {"@playwright/test": playwright_version()},
        }, indent=2) + "\n",
        ".gitignore": "node_modules/\n.auth/\ntest-results/\nplaywright-report/\n",
        "playwright.config.ts": """import { defineConfig, devices } from '@playwright/test';

// Everything environment-specific comes from environment variables (CI secrets), never from files.
export default defineConfig({
  testDir: '.',
  timeout: 60_000,
  expect: { timeout: 10_000 },
  retries: process.env.CI ? 1 : 0,
  reporter: [['list'], ['html', { open: 'never' }]],
  use: {
    baseURL: process.env.E2E_BASE_URL,
    trace: 'retain-on-failure',
    video: 'retain-on-failure',
  },
  projects: [
    { name: 'setup', testMatch: /auth\\.setup\\.ts/ },
    {
      name: 'chromium',
      testMatch: /specs\\/.*\\.spec\\.ts/,
      dependencies: ['setup'],
      use: { ...devices['Desktop Chrome'], storageState: '.auth/user.json' },
    },
  ],
});
""",
        "auth.setup.ts": f"""import {{ test as setup, expect }} from '@playwright/test';

// Signs in once with E2E_USERNAME / E2E_PASSWORD and keeps the session for the tests.
setup('sign in', async ({{ page }}) => {{
  const username = process.env.E2E_USERNAME;
  const password = process.env.E2E_PASSWORD;
  if (!username || !password) {{
    await page.context().storageState({{ path: '.auth/user.json' }});
    return;                                    // the tests run signed out
  }}
  await page.goto(process.env.E2E_LOGIN_URL || {json.dumps(login_path or "/")});
  // Credentials are typed only on the environment or a pinned sign-in host (E2E_LOGIN_HOSTS).
  const allowedHosts = new Set(['login.microsoftonline.com',
    ...(process.env.E2E_LOGIN_HOSTS || '').split(',').map((h) => h.trim()).filter(Boolean)]);
  for (const u of [process.env.E2E_BASE_URL, process.env.E2E_LOGIN_URL]) {{
    if (u) {{ try {{ allowedHosts.add(new URL(u).hostname); }} catch {{}} }}
  }}
  const assertOrigin = () => {{
    const host = new URL(page.url()).hostname;
    if (!allowedHosts.has(host)) throw new Error(`sign-in reached an unexpected origin ${{host}}: credentials were not typed`);
  }};
  assertOrigin();
  const pw = page.locator({pw}).first();
  const user = page.locator({user}).first();
  if (!(await pw.isVisible().catch(() => false)) && (await user.isVisible().catch(() => false))) {{
    await user.fill(username);                 // two-step sign-in: user name first
    await page.locator({submit}).first().click();
  }}
  await pw.waitFor();
  assertOrigin();
  if (await user.isVisible().catch(() => false)) await user.fill(username);
  assertOrigin();
  await pw.fill(password);
  await page.locator({submit}).first().click();
  await expect(page.locator({pw})).toHaveCount(0, {{ timeout: 30_000 }});
  await page.context().storageState({{ path: '.auth/user.json' }});
}});
""",
        "fixtures.ts": """import { test as base, expect } from '@playwright/test';

// E2E_BLOCK_HOSTS: comma-separated production host suffixes; requests to them are aborted.
// E2E_READ_ONLY=1: every POST/PUT/PATCH/DELETE is aborted (shared, read-only environments).
const blocked = (process.env.E2E_BLOCK_HOSTS || '').split(',').map((h) => h.trim()).filter(Boolean);
const readOnly = process.env.E2E_READ_ONLY === '1';
// Sign-in writes only: exact sign-in path shapes. Account deletion, password changes,
// registration and token minting are never sign-in.
const loginWrite = /\\/(login|signin|sign-in|logout|signout|sign-out|authn)(\\/|$|\\?)|\\/(api|auth|oauth2?|connect|openid-connect)\\/token(\\/|$|\\?)/i;
const neverLogin = /\\/(delete|destroy|register|signup|sign-up|mint|change-password|reset-password|forgot-password)(\\/|$|\\?)|\\/password\\/(change|reset|forgot|update)(\\/|$|\\?)/i;
// AWS Cognito signs in (and refreshes sessions) through one URL; the operation is in a header.
// Identity-pool operations that mint credentials are deliberately absent.
const cognitoSignIn = /\\.(InitiateAuth|RespondToAuthChallenge|GetUser|GetTokensFromRefreshToken|RevokeToken|GlobalSignOut)$/;

export const test = base.extend({
  page: async ({ page }, use) => {
    // Route at context level so popups and new tabs are covered too, not just the first page.
    await page.context().route('**/*', (route) => {
      const req = route.request();
      if (req.url().startsWith('file:')) return route.abort('blockedbyclient');
      const host = new URL(req.url()).hostname;
      if (host === '169.254.169.254' || host === 'metadata.google.internal') return route.abort('blockedbyclient');
      if (blocked.some((b) => host === b || host.endsWith('.' + b))) return route.abort('blockedbyclient');
      const path = new URL(req.url()).pathname;
      const signIn = !neverLogin.test(path) && (loginWrite.test(path) || cognitoSignIn.test(req.headers()['x-amz-target'] || ''));
      if (readOnly && req.method() !== 'GET' && req.method() !== 'HEAD' && !signIn) {
        return route.abort('blockedbyclient');
      }
      return route.continue();
    });
    await use(page);
  },
});
export { expect };
""",
        "README.md": """# End-to-end tests

Playwright tests in TypeScript, written and verified by the QA Agent Team, reviewed in pull requests.

```bash
npm ci
npx playwright install chromium
E2E_BASE_URL=https://app.qa.example.com E2E_USERNAME=... E2E_PASSWORD=... npx playwright test
```

Set `E2E_BASE_URL`, `E2E_USERNAME` and `E2E_PASSWORD` as CI secrets. Optional: `E2E_LOGIN_URL`,
`E2E_BLOCK_HOSTS` (production host suffixes to block) and `E2E_READ_ONLY=1` for shared environments.
""",
    }


# ── Checking generated code ───────────────────────────────────────────────────

_ABS_URL = re.compile(r"""['"`](https?://[^'"`\s]+)""")
_SECRETY = re.compile(r"(password|passwd|secret|token|api[_-]?key)\s*[:=]\s*['\"`][^'\"`]{3,}", re.I)


def check_code(spec: str, page_object: str, env_hosts: frozenset[str]) -> list[str]:
    """Problems that make generated code unacceptable before it is even run."""
    from oapw.core.sandbox import check_typescript
    problems = check_typescript(spec) + check_typescript(page_object)
    code = spec + "\n" + page_object
    if "from '../fixtures'" not in spec and 'from "../fixtures"' not in spec:
        problems.append("the spec must import { test, expect } from '../fixtures'")
    if "expect(" not in spec:
        problems.append("the spec has no assertion")
    for url in _ABS_URL.findall(code):
        host = urllib.parse.urlparse(url).hostname or ""
        problems.append(f"absolute URL {url}: use relative paths (baseURL is set per environment)"
                        if host in env_hosts else f"URL outside the environment: {url}")
    if _SECRETY.search(code):
        problems.append("a credential is written in the code: read it from process.env")
    return problems


_MUTATIONS: list[tuple[re.Pattern[str], Any]] = [
    (re.compile(r"\.toBeVisible\(\)"), ".toBeHidden()"),
    (re.compile(r"\.toHaveURL\(([^)]*)\)"), ".toHaveURL(/__qa_agent_mutation__/)"),
    (re.compile(r"\.(toHaveText|toContainText)\(\s*(['\"`]).*?\2"), r".\1(\2__qa_agent_mutation__\2"),
    (re.compile(r"\.toHaveCount\(\s*(\d+)"), lambda m: f".toHaveCount({int(m.group(1)) + 7}"),
    (re.compile(r"\.toBeEnabled\(\)"), ".toBeDisabled()"),
    (re.compile(r"\.toBeChecked\(\)"), ".not.toBeChecked()"),
]


def mutate(spec: str) -> str | None:
    """The spec with its first assertion made deliberately wrong (None: no assertion we can break)."""
    for pattern, repl in _MUTATIONS:
        out, n = pattern.subn(repl, spec, count=1)
        if n:
            return out
    return None


# ── Running ───────────────────────────────────────────────────────────────────

def workspace() -> Path:
    d = team_dir() / "automation"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: int = 600) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, cwd=cwd, env={**os.environ, **(env or {})}, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + "\n" + p.stderr)[-6000:]
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    except FileNotFoundError as exc:
        return 127, f"{exc.filename} is not installed"


def prepare(project_dir: Path, files: dict[str, str], log=print) -> None:
    """Write the skeleton (keeping files that already exist) and install @playwright/test once."""
    for rel, content in files.items():
        path = project_dir / rel
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    if not (project_dir / "node_modules" / "@playwright" / "test").exists():
        if not shutil.which("npm"):
            raise AutomationError("Node.js is not installed: get it from nodejs.org (needed to run TypeScript tests).")
        log("Installing @playwright/test (first time only) …")
        from oapw.core.sandbox import run_confined, scrubbed_env
        sandbox_dir = project_dir / ".sandbox"
        # --ignore-scripts: installing the pinned test runner must not execute package lifecycle code.
        code, out = run_confined(["npm", "install", "--no-audit", "--no-fund", "--ignore-scripts"], project_dir,
                                 scrubbed_env({}, sandbox_dir), timeout=900, writable=[project_dir])
        if code:
            raise AutomationError(f"npm install failed: {out[-800:]}")


# ── Owner approval before generated code runs ─────────────────────────────────

def approved_code(digest: str) -> bool:
    """True when the owner approved running exactly this code (by content hash)."""
    from oapw.team import approvals
    return approvals.approved_card(f"code-exec:{digest}", 1) is not None


def code_declined(digest: str) -> bool:
    from oapw.team import approvals
    return approvals.was_rejected(f"code-exec:{digest}", 2)


def request_code_approval(digest: str, spec: str, page_object: str, *, agent: str, task_id: str = "",
                          item_id: str = "", title: str = "", case_id: str = "") -> str:
    """Ask the owner to approve running this exact generated code in the sandbox. Returns the card id."""
    from oapw.team import approvals
    body = (f"Generated test code for '{title or case_id or 'a test case'}' is ready to run against the test "
            f"environment. It runs in a sandbox (scrubbed environment, no access to your files or secrets), "
            f"but model-written code never runs without your approval.\nCode hash: {digest[:16]}\n\n"
            f"--- spec ---\n{spec[:2200]}\n\n--- page object ---\n{page_object[:1200]}")
    return approvals.ask("code_execution", agent, f"Run generated test code: {title or case_id}"[:200], body,
                         ["Run it in the sandbox", "Do not run"], rec=1, task_id=task_id, item_id=item_id,
                         dedupe_key=f"code-exec:{digest}",
                         payload={"hash": digest, "spec_code": spec, "page_object_code": page_object,
                                  "title": title, "case_id": case_id})


async def run_spec(project_dir: Path, spec_rel: str, env: dict[str, str], repeat: int = 1,
                   *, approval_hash: str = "") -> tuple[bool, str]:
    """Run a generated spec in the sandbox. Refuses code the owner has not approved."""
    from oapw.core.sandbox import code_hash, run_confined, scrubbed_env
    spec_path = project_dir / spec_rel
    digest = approval_hash or code_hash(spec_path.read_text(encoding="utf-8"))
    if not approved_code(digest):
        raise AutomationError("generated code has not been approved by the owner, so it was not run")
    cmd = ["npx", "playwright", "test", spec_rel, "--project=chromium", f"--repeat-each={repeat}", "--reporter=line",
           "--workers=1"]
    sandbox_dir = project_dir / ".sandbox"
    run_env = scrubbed_env({**env, "CI": "1"}, sandbox_dir)
    code, out = await asyncio.to_thread(run_confined, cmd, project_dir, run_env, 900, 200_000, [project_dir])
    return code == 0, out[-6000:]


def test_env(env_name: str, role: str = "") -> dict[str, str]:
    """Variables for a verification run: URLs and the role's test user from the keyring (process env only)."""
    from oapw.project import current
    from oapw.team.agents.common import login_start_url, pick_persona, secret_for
    from oapw.team.envs import _production_suffixes, load_env, prod_hosts
    env = load_env(env_name)
    project = current()
    out = {"E2E_BASE_URL": env.web_url, "E2E_READ_ONLY": "0" if env.mode == "full" else "1",
           "E2E_BLOCK_HOSTS": ",".join(sorted(prod_hosts() | _production_suffixes())),
           "E2E_LOGIN_HOSTS": ",".join(sorted({h.lower() for h in env.login_hosts}))}
    persona = pick_persona(project, env.name, role) if project else None
    if persona is None and project:
        persona = pick_persona(project, env.name)
    if persona and project:
        password = secret_for(project, persona)
        if password:
            out.update(E2E_USERNAME=persona.username, E2E_PASSWORD=password,
                       E2E_LOGIN_URL=login_start_url(env, persona, project.login))
    return out


# ── Repository and pull requests ──────────────────────────────────────────────

def _auth_url(repo) -> str:
    from oapw.knowledge.connectors import auth_url
    from oapw.project import current, scoped_secret
    p = current()
    token = scoped_secret(p.slug, "automation") if p else ""
    if repo.provider in ("azure", "git"):
        if not token:
            return repo.repo_url
        u = urllib.parse.urlparse(repo.repo_url)
        user = urllib.parse.quote(repo.username or "qa-agent", safe="")
        return urllib.parse.urlunparse(u._replace(netloc=f"{user}:{urllib.parse.quote(token, safe='')}@{u.hostname}"))
    return auth_url(repo.provider, repo.repo_url, token, repo.username)


def checkout(repo, log=print) -> Path:
    """A fresh clone of the base branch in the workspace (re-used and updated between runs)."""
    target = workspace() / "repo"
    url = _auth_url(repo)
    if (target / ".git").exists():
        _run(["git", "remote", "set-url", "origin", url], target)
        code, out = _run(["git", "fetch", "--depth", "1", "origin", repo.base_branch], target, timeout=300)
        if code == 0:
            _run(["git", "checkout", "-B", repo.base_branch, f"origin/{repo.base_branch}"], target)
            _run(["git", "remote", "set-url", "origin", repo.repo_url], target)     # no token at rest
            return target
        shutil.rmtree(target, ignore_errors=True)
    log(f"Cloning {repo.repo_url} ({repo.base_branch}) …")
    code, out = _run(["git", "clone", "--depth", "1", "--branch", repo.base_branch, url, str(target)], workspace(), timeout=600)
    if code:
        raise AutomationError(f"could not clone the automation repository: {_redact(out, url)[-500:]}")
    _run(["git", "remote", "set-url", "origin", repo.repo_url], target)
    return target


def _redact(text: str, url: str) -> str:
    netloc = urllib.parse.urlparse(url).netloc
    return text.replace(netloc, urllib.parse.urlparse(url).hostname or "***") if "@" in netloc else text


def commit_and_push(repo, files: dict[str, str], branch: str, message: str, log=print) -> Path:
    """Write the files into a new branch of the automation repository, commit and push it."""
    root = checkout(repo, log)
    _run(["git", "checkout", "-B", branch, f"origin/{repo.base_branch}"], root)
    base = root / repo.folder.strip("/")
    for rel, content in files.items():
        path = (base / rel).resolve()
        if not path.is_relative_to(base.resolve()):
            raise AutomationError(f"refusing to write outside {repo.folder}: {rel}")
        if rel in scaffold() and path.exists():
            continue                                  # never overwrite the team's own skeleton files
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _run(["git", "add", "--", repo.folder.strip("/") or "."], root)
    ident = []
    if repo.author_name and repo.author_email:
        ident = ["-c", f"user.name={repo.author_name}", "-c", f"user.email={repo.author_email}"]
    code, out = _run(["git", *ident, "commit", "-m", message], root)
    if code:
        raise AutomationError(f"commit failed: {out[-400:]}")
    url = _auth_url(repo)
    code, out = _run(["git", "push", url, f"HEAD:refs/heads/{branch}"], root, timeout=300)
    if code:
        raise AutomationError(f"push failed: {_redact(out, url)[-400:]}")
    ledger.log("automation", "push", f"{repo.repo_url} {branch}")
    return root


def _repo_path(url: str) -> list[str]:
    path = urllib.parse.urlparse(url).path.strip("/")
    return [p for p in re.sub(r"\.git$", "", path).split("/") if p]


def open_pull_request(repo, branch: str, title: str, body: str) -> str:
    """Open a PR/MR; returns its URL ("" for plain git, which only pushes the branch)."""
    from oapw.project import current, scoped_secret
    p = current()
    token = scoped_secret(p.slug, "automation") if p else ""
    parts = _repo_path(repo.repo_url)
    if repo.provider == "git":
        return ""
    if not token:
        raise AutomationError("no access token for the automation repository (Integrations page)")
    with httpx.Client(timeout=30) as c:
        if repo.provider == "github":
            api = (repo.api_url.rstrip("/") + "/api/v3") if repo.api_url else "https://api.github.com"
            r = c.post(f"{api}/repos/{parts[0]}/{parts[1]}/pulls", headers={"Authorization": f"Bearer {token}",
                       "Accept": "application/vnd.github+json"},
                       json={"title": title, "head": branch, "base": repo.base_branch, "body": body})
            key = "html_url"
        elif repo.provider == "gitlab":
            api = (repo.api_url or "https://gitlab.com").rstrip("/")
            project_id = urllib.parse.quote("/".join(parts), safe="")
            r = c.post(f"{api}/api/v4/projects/{project_id}/merge_requests", headers={"PRIVATE-TOKEN": token},
                       json={"source_branch": branch, "target_branch": repo.base_branch, "title": title,
                             "description": body, "remove_source_branch": True})
            key = "web_url"
        elif repo.provider == "bitbucket":
            headers = ({"Authorization": "Basic " + base64.b64encode(f"{repo.username}:{token}".encode()).decode()}
                       if repo.username else {"Authorization": f"Bearer {token}"})
            r = c.post(f"https://api.bitbucket.org/2.0/repositories/{parts[0]}/{parts[1]}/pullrequests",
                       headers=headers, json={"title": title, "description": body, "close_source_branch": True,
                                              "source": {"branch": {"name": branch}},
                                              "destination": {"branch": {"name": repo.base_branch}}})
            key = "bitbucket"
        elif repo.provider == "azure":
            org, project_name, repo_name = parts[0], parts[1], parts[-1]
            r = c.post(f"https://dev.azure.com/{org}/{project_name}/_apis/git/repositories/{repo_name}/pullrequests"
                       "?api-version=7.1", auth=("", token),
                       json={"sourceRefName": f"refs/heads/{branch}", "targetRefName": f"refs/heads/{repo.base_branch}",
                             "title": title, "description": body})
            key = "azure"
        else:
            raise AutomationError(f"unknown provider {repo.provider}")
    if r.status_code >= 300:
        raise AutomationError(f"{repo.provider} refused the pull request ({r.status_code}): {r.text[:300]}")
    data = r.json()
    if key == "bitbucket":
        return ((data.get("links") or {}).get("html") or {}).get("href", "")
    if key == "azure":
        return f"https://dev.azure.com/{parts[0]}/{parts[1]}/_git/{parts[-1]}/pullrequest/{data.get('pullRequestId', '')}"
    return data.get(key, "")


# ── Tracking ──────────────────────────────────────────────────────────────────

def record(case_id: str, file: str, status: str, branch: str = "", pr_url: str = "") -> None:
    conn = connect()
    try:
        conn.execute("INSERT OR REPLACE INTO automated (case_id, file, branch, pr_url, status, at) VALUES (?,?,?,?,?,?)",
                     (case_id, file, branch, pr_url, status, now()))
    finally:
        conn.close()


def automated() -> dict[str, dict[str, Any]]:
    conn = connect()
    try:
        return {r["case_id"]: dict(r) for r in conn.execute("SELECT * FROM automated")}
    finally:
        conn.close()
