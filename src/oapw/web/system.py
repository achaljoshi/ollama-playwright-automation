"""Everything the web page needs so that nothing has to be run from a terminal.

  * Ollama: started with the web app (and stopped with it, if the app started it); start/stop buttons.
  * Models: what is installed, and downloads with progress (Ollama's own /api/pull).
  * Browsers: installing Firefox and WebKit for cross-browser runs.
  * macOS: a "QA Agent Team" app in ~/Applications that starts the server and opens the page, and a
    login item (LaunchAgent) so the app is always running and schedules always fire.

App-wide settings live in $OAPW_HOME/settings.json (not per project).
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from oapw.project import home

DEFAULTS: dict[str, Any] = {"ollama_autostart": True, "trace": "on_failure", "video": "on_failure",
                            "models": {}, "intent_tiers": {}, "memory_saver": True,   # model router (core/model_router.py)
                            "max_cases": 10}                                         # test cases designed per story
_CHOICES = {"trace": ("on_failure", "always", "off"), "video": ("on_failure", "always", "off")}
LAUNCH_LABEL = "com.qaagentteam.server"
APP_NAME = "QA Agent Team"
_OLLAMA_CANDIDATES = ("/opt/homebrew/bin/ollama", "/usr/local/bin/ollama",
                      "/Applications/Ollama.app/Contents/Resources/ollama", "/usr/bin/ollama")


# ── Settings ──────────────────────────────────────────────────────────────────

def _settings_file() -> Path:
    return home() / "settings.json"


def settings() -> dict[str, Any]:
    try:
        return {**DEFAULTS, **json.loads(_settings_file().read_text())}
    except (FileNotFoundError, json.JSONDecodeError):
        return dict(DEFAULTS)


def save_settings(**changes: Any) -> dict[str, Any]:
    current = settings()
    for key, allowed in _CHOICES.items():
        if key in changes and changes[key] not in allowed:
            raise ValueError(f"{key} must be one of {', '.join(allowed)}")
    from oapw.core.model_router import INTENTS, TIERS
    if "models" in changes:
        models = changes["models"] or {}
        if not isinstance(models, dict) or set(models) - set(TIERS) or not all(isinstance(v, str) for v in models.values()):
            raise ValueError(f"models: a model name for each of {', '.join(TIERS)}")
        changes["models"] = {k: v.strip() for k, v in models.items() if v.strip()}
    if "intent_tiers" in changes:
        tiers = changes["intent_tiers"] or {}
        if not isinstance(tiers, dict) or set(tiers) - set(INTENTS) or set(tiers.values()) - set(TIERS):
            raise ValueError(f"intent_tiers: intents {', '.join(INTENTS)} → tiers {', '.join(TIERS)}")
        changes["intent_tiers"] = {k: v for k, v in tiers.items() if v != INTENTS[k].tier}
    if "memory_saver" in changes:
        changes["memory_saver"] = bool(changes["memory_saver"])
    if "max_cases" in changes:
        try:
            n = int(changes["max_cases"])
        except (TypeError, ValueError):
            raise ValueError("max_cases must be a whole number") from None
        if not 1 <= n <= 20:
            raise ValueError("max_cases must be between 1 and 20")
        changes["max_cases"] = n
    current.update({k: v for k, v in changes.items() if k in DEFAULTS})
    _settings_file().write_text(json.dumps(current, indent=1))
    return current


def is_macos() -> bool:
    return platform.system() == "Darwin"


# ── Ollama ────────────────────────────────────────────────────────────────────

class OllamaManager:
    """Starts and stops a local `ollama serve`, but only ever stops the one it started itself."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None

    @staticmethod
    def binary() -> str:
        found = shutil.which("ollama")
        if found:
            return found
        return next((p for p in _OLLAMA_CANDIDATES if Path(p).is_file()), "")

    @staticmethod
    def url() -> str:
        from oapw.core.config import get_config
        return get_config().ollama_base_url.rstrip("/")

    def is_up(self, timeout: float = 2.0) -> bool:
        import httpx
        try:
            return httpx.get(self.url() + "/api/tags", timeout=timeout).status_code == 200
        except Exception:
            return False

    @property
    def started_here(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, wait_s: float = 20.0) -> dict[str, Any]:
        if self.is_up():
            return {"ok": True, "message": "Ollama is running."}
        binary = self.binary()
        if not binary:
            return {"ok": False, "message": "Ollama is not installed. Get it from https://ollama.com/download, then press Start."}
        log = home() / "ollama.log"
        env = {**os.environ, "OLLAMA_MAX_LOADED_MODELS": "1", "OLLAMA_NUM_PARALLEL": "1"}
        with log.open("ab") as out:
            self.proc = subprocess.Popen([binary, "serve"], stdout=out, stderr=subprocess.STDOUT, env=env,
                                         start_new_session=True)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if self.is_up(timeout=1.0):
                return {"ok": True, "message": "Ollama started (one model in memory at a time)."}
            if self.proc.poll() is not None:
                return {"ok": False, "message": f"Ollama exited at start; see {log}"}
            time.sleep(0.5)
        return {"ok": False, "message": f"Ollama did not answer within {int(wait_s)} s; see {log}"}

    def stop(self) -> dict[str, Any]:
        if not self.started_here:
            return {"ok": False, "message": "This Ollama was not started by QA Agent Team (quit it from the Ollama app)."}
        self.proc.terminate()  # type: ignore[union-attr]
        try:
            self.proc.wait(timeout=10)  # type: ignore[union-attr]
        except subprocess.TimeoutExpired:
            self.proc.kill()  # type: ignore[union-attr]
        self.proc = None
        return {"ok": True, "message": "Ollama stopped."}


OLLAMA = OllamaManager()


def required_models() -> list[dict[str, str]]:
    """The models the router uses (one per tier) plus embeddings, and what this machine should run."""
    from oapw.core import model_router
    from oapw.core.config import get_config
    tiers = model_router.tier_models()
    uses = {t: ", ".join(i.name for i in model_router.INTENTS.values() if model_router.tier_for(i.name) == t)
            for t in model_router.TIERS}
    out = [
        {"name": tiers["fast"], "role": f"fast model: {uses['fast'] or 'nothing'} (stepping through pages, drafts)",
         "required": "yes"},
        {"name": tiers["strong"], "role": f"strong model: {uses['strong'] or 'nothing'} (falls back to the fast one)",
         "required": "yes"},
        {"name": get_config().ollama_embed_model, "role": "knowledge base embeddings", "required": "yes"},
        {"name": tiers["code"], "role": "code model: writes Playwright TypeScript (falls back to the strong one)",
         "required": "optional"},
    ]
    seen = {m["name"] for m in out}
    for tier, name in model_router.recommended().items():
        if name not in seen:
            seen.add(name)
            out.append({"name": name, "role": f"recommended {tier} model for this machine "
                                              f"({model_router.memory_gb():.0f} GB)", "required": "optional"})
    unique: dict[str, dict[str, str]] = {}
    for m in out:
        unique.setdefault(m["name"], m)
    return list(unique.values())


def models_state() -> list[dict[str, Any]]:
    import httpx
    installed: dict[str, int] = {}
    try:
        for m in httpx.get(OLLAMA.url() + "/api/tags", timeout=3).json().get("models", []):
            installed[m["name"]] = int(m.get("size", 0))
    except Exception:
        pass
    out = []
    for m in required_models():
        name = m["name"]
        hit = installed.get(name) or installed.get(f"{name}:latest")
        out.append({**m, "installed": hit is not None, "size_gb": round((hit or 0) / 1e9, 1)})
    return out


async def pull_model(name: str, log: Callable[[str], None], cancelled: Callable[[], bool]) -> dict[str, Any]:
    """Download a model through Ollama, logging progress about every 5 %."""
    import httpx
    last = -5
    async with httpx.AsyncClient(timeout=None) as client:
        async with client.stream("POST", OLLAMA.url() + "/api/pull", json={"name": name, "stream": True}) as r:
            if r.status_code != 200:
                raise RuntimeError(f"Ollama refused the download ({r.status_code})")
            async for line in r.aiter_lines():
                if cancelled():
                    log("Cancelled.")
                    return {"ok": False}
                if not line.strip():
                    continue
                ev = json.loads(line)
                if ev.get("error"):
                    raise RuntimeError(ev["error"])
                total, done = ev.get("total") or 0, ev.get("completed") or 0
                if total:
                    pct = int(done * 100 / total)
                    if pct >= last + 5 or pct == 100:
                        last = pct
                        log(f"{ev.get('status', 'downloading')}: {pct}% of {total / 1e9:.1f} GB")
                elif ev.get("status"):
                    log(ev["status"])
    log(f"✓ {name} is ready.")
    return {"ok": True}


async def install_browsers(engines: list[str], log: Callable[[str], None]) -> dict[str, Any]:
    import asyncio
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "playwright", "install", *engines,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    assert proc.stdout is not None
    async for raw in proc.stdout:
        line = raw.decode(errors="replace").strip()
        if line and ("%" not in line or line.endswith("100%")):
            log(line[:200])
    code = await proc.wait()
    log("✓ Browsers installed." if code == 0 else f"✗ playwright install exited with {code}")
    return {"ok": code == 0}


# ── macOS: an app to open, and a login item ───────────────────────────────────

def _server_command(port: int) -> list[str]:
    return [sys.executable, "-m", "oapw", "serve", "--no-open", "--port", str(port)]


def _path_env() -> str:
    extra = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    parts = [str(Path(sys.executable).parent), *extra, *os.environ.get("PATH", "").split(":")]
    return ":".join(dict.fromkeys(p for p in parts if p))


def launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_LABEL}.plist"


def login_item_enabled() -> bool:
    return launch_agent_path().exists()


def set_login_item(on: bool, port: int, workdir: Path) -> dict[str, Any]:
    """Start QA Agent Team at login (macOS LaunchAgent). It takes effect at the next login, so it never
    starts a second server next to the one you are using now."""
    if not is_macos():
        return {"ok": False, "message": "Start at login is available on macOS only."}
    path = launch_agent_path()
    if not on:
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LAUNCH_LABEL}"], capture_output=True)
        path.unlink(missing_ok=True)
        return {"ok": True, "message": "QA Agent Team will no longer start at login."}
    import plistlib
    path.parent.mkdir(parents=True, exist_ok=True)
    log = str(home() / "server.log")
    plist = {
        "Label": LAUNCH_LABEL, "ProgramArguments": _server_command(port), "WorkingDirectory": str(workdir),
        "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 30,
        "EnvironmentVariables": {"PATH": _path_env()}, "StandardOutPath": log, "StandardErrorPath": log,
    }
    path.write_bytes(plistlib.dumps(plist))
    return {"ok": True, "message": "QA Agent Team will start when you log in (from your next login)."}


def app_bundle_path() -> Path:
    return Path.home() / "Applications" / f"{APP_NAME}.app"


def create_app_bundle(port: int, workdir: Path) -> dict[str, Any]:
    """A double-clickable app: starts the server if it is not running, then opens the page."""
    if not is_macos():
        return {"ok": False, "message": "The app icon is available on macOS only."}
    if not shutil.which("osacompile"):
        return {"ok": False, "message": "osacompile is missing (it ships with macOS)."}
    url = f"http://127.0.0.1:{port}/"
    cmd = " ".join(_quote(p) for p in _server_command(port))
    log = _quote(str(home() / "server.log"))
    script = f'''
set pageUrl to "{url}"
set isUp to false
try
  do shell script "/usr/bin/curl -s -o /dev/null --max-time 2 " & pageUrl
  set isUp to true
end try
if not isUp then
  do shell script "cd {_quote(str(workdir))}; export PATH={_quote(_path_env())}; nohup {cmd} >> {log} 2>&1 < /dev/null &"
  repeat 60 times
    try
      do shell script "/usr/bin/curl -s -o /dev/null --max-time 1 " & pageUrl
      exit repeat
    end try
    delay 0.5
  end repeat
end if
open location pageUrl
'''
    target = app_bundle_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.rmtree(target)
    r = subprocess.run(["osacompile", "-o", str(target), "-e", script], capture_output=True, text=True)
    if r.returncode != 0:
        return {"ok": False, "message": f"Could not create the app: {r.stderr.strip()[:200]}"}
    return {"ok": True, "message": f"Created {target}. Open it from Spotlight, Launchpad or the Dock.", "path": str(target)}


def _quote(text: str) -> str:
    """Single-quote for /bin/sh inside an AppleScript string literal."""
    sh = "'" + text.replace("'", "'\\''") + "'"
    return sh.replace("\\", "\\\\").replace('"', '\\"')
