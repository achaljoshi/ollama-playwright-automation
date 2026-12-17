"""Sandbox for model-generated code — the only way generated tests and scripts may run.

Generated code is untrusted: it is shaped by ticket, knowledge-base and page content, so it runs
only after (1) static checks reject filesystem/process/network escapes, (2) the owner has approved
that exact code (see ``oapw.team.automation.request_code_approval``), and (3) inside this sandbox:
a scrubbed environment (no inherited secrets; HOME and caches redirected into the sandbox), the
sandbox directory as working directory, CPU/file/descriptor limits, a hard timeout that kills the
whole process group, and capped output. On Linux with bubblewrap available the process additionally
runs in a mount namespace where only the sandbox and explicitly listed paths exist. Set
``OAPW_REQUIRE_OS_SANDBOX=1`` to refuse execution when no OS-level confinement is available.
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TZ", "SystemRoot", "windir", "COMSPEC", "PATHEXT")


class SandboxUnavailable(RuntimeError):
    pass


def code_hash(*parts: str) -> str:
    """Content hash identifying one exact piece of generated code (its approval key)."""
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def browsers_path() -> Path | None:
    """Where Playwright browsers live, so a redirected HOME still finds them."""
    raw = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")
    candidates = [Path(raw)] if raw else [Path.home() / ".cache" / "ms-playwright",
                                          Path.home() / "Library" / "Caches" / "ms-playwright"]
    return next((c for c in candidates if c.exists()), None)


def scrubbed_env(extra: dict[str, str] | None, sandbox_dir: Path) -> dict[str, str]:
    """An environment with nothing inherited but the basics a test runner needs."""
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("home", "tmp", "cache", "npm-cache"):
        (sandbox_dir / sub).mkdir(exist_ok=True)
    env = {k: os.environ[k] for k in _PASSTHROUGH if k in os.environ}
    env.update({
        "HOME": str(sandbox_dir / "home"),
        "TMPDIR": str(sandbox_dir / "tmp"), "TEMP": str(sandbox_dir / "tmp"), "TMP": str(sandbox_dir / "tmp"),
        "XDG_CACHE_HOME": str(sandbox_dir / "cache"),
        "npm_config_cache": str(sandbox_dir / "npm-cache"),
        "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
        "OAPW_SANDBOX_DIR": str(sandbox_dir),
    })
    browsers = browsers_path()
    if browsers is not None:
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers)
    env.update(extra or {})
    return env


def _bwrap_command(cmd: list[str], cwd: Path, writable: list[Path], readable: list[Path]) -> list[str] | None:
    if not sys.platform.startswith("linux") or not shutil.which("bwrap"):
        return None
    args = ["bwrap", "--die-with-parent", "--unshare-pid", "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp"]
    for base in ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc"):
        if Path(base).exists():
            args += ["--ro-bind", base, base]
    home = str(Path.home())
    if Path(home).exists():
        args += ["--tmpfs", home]            # the owner's home does not exist in the sandbox …
    for path in readable:                    # … except the paths the run legitimately needs
        if Path(path).exists():
            args += ["--ro-bind", str(path), str(path)]
    for path in writable:
        Path(path).mkdir(parents=True, exist_ok=True)
        args += ["--bind", str(path), str(path)]
    args += ["--chdir", str(cwd), "--", *cmd]
    return args


def os_sandbox_command(cmd: list[str], cwd: Path, writable: list[Path],
                       readable: list[Path]) -> list[str] | None:
    """The command wrapped in OS confinement, or None when this platform offers none."""
    return _bwrap_command(cmd, cwd, writable, readable)


def _limits(timeout: int):  # pragma: no cover - runs in the child via preexec
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (timeout + 10, timeout + 30))
    resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024 * 1024, 64 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_NOFILE, (512, 512))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def run_confined(cmd: list[str], cwd: Path, env: dict[str, str], timeout: int = 600,
                 max_output: int = 200_000, writable: list[Path] | None = None,
                 readable: list[Path] | None = None) -> tuple[int, str]:
    """Run ``cmd`` confined; returns (exit code, output capped at ``max_output`` characters)."""
    cwd = Path(cwd)
    writable = [cwd, *(writable or [])]
    sandbox_dir = Path(env.get("OAPW_SANDBOX_DIR") or cwd)
    if sandbox_dir not in writable:
        writable.append(sandbox_dir)
    readable = list(readable or [])
    browsers = browsers_path()
    if browsers is not None and browsers not in readable:
        readable.append(browsers)
    wrapped = os_sandbox_command(cmd, cwd, writable, readable)
    if wrapped is None and os.environ.get("OAPW_REQUIRE_OS_SANDBOX") == "1":
        raise SandboxUnavailable("no OS sandbox (bubblewrap) is available on this machine")
    final = wrapped or cmd
    try:
        proc = subprocess.Popen(final, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, start_new_session=True,
                                preexec_fn=(lambda: _limits(timeout)) if os.name == "posix" else None)
    except FileNotFoundError as exc:
        return 127, f"{exc.filename} is not installed"
    chunks: list[str] = []
    total = [0]

    def _drain() -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        for chunk in iter(lambda: stdout.read(8192), ""):
            total[0] += len(chunk)
            chunks.append(chunk)
            while sum(len(c) for c in chunks) > max_output:
                chunks.pop(0)
            if total[0] > max_output * 20:      # a runaway printer: stop it
                _kill(proc)
                return

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    timed_out = False
    while proc.poll() is None:
        if time.monotonic() > deadline:
            timed_out = True
            _kill(proc)
            break
        time.sleep(0.05)
    reader.join(timeout=5)
    out = "".join(chunks)[-max_output:]
    if timed_out:
        return 124, (out + f"\ntimed out after {timeout}s")[-max_output:]
    return proc.returncode or 0, out


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


# ── Static checks: generated code may not reach outside the browser ──────────

_TS_IMPORT = re.compile(r"""(?:from|import|require)\s*\(?\s*['"`]([^'"`]+)['"`]""")
_TS_ALLOWED_IMPORT = re.compile(r"^(@playwright/test|\.\./fixtures|\.\./pages/[\w.-]+\.page)$")
_TS_FORBIDDEN = [
    (re.compile(r"\bimport\s*\("), "dynamic import() is not allowed in generated code"),
    (re.compile(r"\brequire\s*\("), "require() is not allowed in generated code"),
    (re.compile(r"\beval\s*\("), "eval() is not allowed in generated code"),
    (re.compile(r"\bnew\s+Function\b"), "the Function constructor is not allowed in generated code"),
    (re.compile(r"(?<![\w.])fetch\s*\("), "direct fetch() bypasses the browser policy: use page.request"),
    (re.compile(r"\bglobalThis\s*\.\s*fetch\b"), "direct fetch() bypasses the browser policy: use page.request"),
    (re.compile(r"\bnew\s+(XMLHttpRequest|WebSocket)\b"), "direct network clients bypass the browser policy"),
    (re.compile(r"\b(child_process|execSync|execFile|spawnSync|spawn|readFileSync|writeFileSync|"
                r"createReadStream|createWriteStream|readdirSync|unlinkSync)\b"),
     "filesystem/process access is not allowed in generated code"),
    (re.compile(r"(?<![\w.])exec\s*\("), "process execution is not allowed in generated code"),
    (re.compile(r"\bnewContext\s*\("), "a separate request context bypasses the browser policy"),
    (re.compile(r"\bbaseURL\b"), "generated code may not override baseURL"),
    (re.compile(r"\bstorageState\b"), "generated code may not set storageState"),
    (re.compile(r"\btest\s*\.\s*use\s*\("), "generated code may not reconfigure the test runner"),
    (re.compile(r"\b(__dirname|__filename|import\.meta)\b"), "path probing is not allowed in generated code"),
    (re.compile(r"""['"`]file:"""), "file: URLs are not allowed in generated code"),
]
_TS_ENV_OK = re.compile(r"process\.env\.E2E_[A-Z0-9_]+|process\.env\[\s*['\"`]E2E_[A-Z0-9_]+['\"`]\s*\]")


def check_typescript(code: str) -> list[str]:
    """Problems that keep generated TypeScript from ever running."""
    problems: list[str] = []
    for spec in _TS_IMPORT.findall(code):
        if not _TS_ALLOWED_IMPORT.match(spec):
            problems.append(f"import of '{spec}' is not allowed: generated code may only import "
                            "@playwright/test, ../fixtures and its page object")
    for pattern, message in _TS_FORBIDDEN:
        if pattern.search(code):
            problems.append(message)
    for m in re.finditer(r"process\b[^\n;]{0,40}", code):
        if not _TS_ENV_OK.match(code, m.start()):
            problems.append("generated code may only read E2E_* environment variables")
            break
    return problems


_PY_ALLOWED_IMPORTS = frozenset({
    "playwright", "asyncio", "re", "json", "time", "sys", "datetime", "math", "typing", "collections",
})
_PY_FORBIDDEN_CALLS = frozenset({
    "open", "eval", "exec", "compile", "__import__", "input", "globals", "locals", "vars",
    "getattr", "setattr", "delattr", "breakpoint", "memoryview",
})


def check_python_script(script: str, allowed_hosts: set[str] | None = None) -> list[str]:
    """Problems that keep a generated Python script from ever running."""
    try:
        tree = ast.parse(script)
    except SyntaxError as exc:
        return [f"the script does not parse: {exc}"]
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in _PY_ALLOWED_IMPORTS:
                    problems.append(f"import of '{alias.name}' is not allowed in generated scripts")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if node.level or root not in _PY_ALLOWED_IMPORTS:
                problems.append(f"import from '{node.module}' is not allowed in generated scripts")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _PY_FORBIDDEN_CALLS:
                problems.append(f"{node.func.id}() is not allowed in generated scripts")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") and node.attr != "__name__":
                problems.append(f"access to '{node.attr}' is not allowed in generated scripts")
            if node.attr == "modules" and isinstance(node.value, ast.Name) and node.value.id == "sys":
                problems.append("sys.modules is not allowed in generated scripts")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.lower().startswith("file:"):
                problems.append("file: URLs are not allowed in generated scripts")
            if allowed_hosts is not None:
                m = re.match(r"https?://([^/:'\"]+)", node.value)
                if m and m.group(1).lower() not in allowed_hosts:
                    problems.append(f"URL host '{m.group(1)}' is outside the test target")
    return sorted(set(problems))
