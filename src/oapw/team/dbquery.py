"""The Database page: read-only SQL against a project's test databases.

Nothing about any one project lives in this module. A project that wants the
page adds ``databases.json`` to its own folder (``$OAPW_HOME/projects/<slug>/``,
never the repository); without that file the page says it is not set up and
the agents' ``db_query`` tool is not offered. See :func:`load_config` for the
format.

PostgreSQL only, through ``psql``. Two ways to sign in:

- ``"auth": "password"``: the password is kept in the secret store, service
  ``oapw:db``, key ``<env id>`` (never in the file);
- ``"auth": "rds_iam"``: a 15-minute RDS IAM token minted from AWS SSO role
  credentials (the AWS CLI's own SSO cache; the page offers the device-code
  re-login when the session has expired).

Two ways to reach the database:

- directly, to the environment's ``endpoint``:``port``;
- through a tunnel (``"tunnel"``): an HTTP CONNECT proxy (the host of
  ``HTTPS_PROXY``, or ``tunnel.proxy_host``, on ``tunnel.proxy_port``) to a
  forwarder at ``tunnel.host``:``<env tunnel_port>``. A small threaded
  forwarder inside this process exposes that as a localhost port for psql.

Read-only is enforced twice: this module only accepts a single
SELECT/WITH/EXPLAIN/SHOW statement (see :func:`validate_sql`), and psql runs
with ``default_transaction_read_only=on`` plus a 30s statement timeout. An
environment the project marks as production is refused.

Credentials and tokens are handled in memory only: the SSO access token is
read from the AWS CLI's own cache, role credentials are cached until they
expire, and the password or IAM token exists solely as psql's PGPASSWORD
environment variable for one subprocess call. Nothing secret is logged or
stored here.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CONFIG_FILE = "databases.json"
SECRET_SERVICE = "oapw:db"
ROW_CAP = 500
MAX_SQL_CHARS = 20_000


class DbError(Exception):
    """A query could not be run; the message is written for the owner, not a log."""


class SsoExpiredError(DbError):
    """No usable AWS SSO session — the page offers the re-login flow."""


class NotConfiguredError(DbError):
    """The active project has no databases.json."""


# ── Project configuration ────────────────────────────────────────────────────

def config_path() -> Path | None:
    """Where the active project's database settings live, or None without a project."""
    try:
        from oapw import project as projects
        p = projects.current()
    except Exception:
        return None
    return p.folder / CONFIG_FILE if p else None


def _production_envs() -> set[str]:
    try:
        from oapw import project as projects
        p = projects.current()
    except Exception:
        return set()
    if not p:
        return set()
    return {name for name, env in p.environments.items() if env.is_production}


def _named_production(name: str) -> bool:
    """An environment named like production (prod, live, prod-eu …) is never queried."""
    from oapw.project.profile import Environment
    return Environment(name=name).is_production


def _normalise(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and fill defaults. Raises DbError with a readable message."""
    if not isinstance(raw, dict):
        raise DbError(f"{CONFIG_FILE} must hold one JSON object.")
    auth = str(raw.get("auth") or "password")
    if auth not in ("password", "rds_iam"):
        raise DbError(f"{CONFIG_FILE}: auth must be \"password\" or \"rds_iam\".")
    user = str(raw.get("db_user") or "").strip()
    databases = [str(d) for d in (raw.get("databases") or []) if str(d).strip()]
    if not user or not databases:
        raise DbError(f"{CONFIG_FILE}: db_user and at least one database are required.")
    aws = dict(raw.get("aws") or {})
    if auth == "rds_iam" and not aws.get("region"):
        raise DbError(f"{CONFIG_FILE}: aws.region is required for rds_iam sign-in.")
    tunnel = dict(raw.get("tunnel") or {})
    if tunnel.get("host") and not tunnel.get("proxy_port"):
        raise DbError(f"{CONFIG_FILE}: tunnel.proxy_port is required with tunnel.host.")
    production = _production_envs()
    envs: dict[str, dict[str, Any]] = {}
    for i, (key, env) in enumerate((raw.get("envs") or {}).items()):
        env = dict(env or {})
        enabled = bool(env.get("enabled", True))
        note = str(env.get("note") or "")
        if key in production or _named_production(key):
            enabled, note = False, "Production is never queried."
        if enabled and not env.get("endpoint"):
            raise DbError(f"{CONFIG_FILE}: environment '{key}' needs an endpoint.")
        envs[key] = {
            "label": str(env.get("label") or key.upper()),
            "account_id": str(env.get("account_id") or ""),
            "account_name": str(env.get("account_name") or key),
            "endpoint": str(env.get("endpoint") or ""),
            "port": int(env.get("port") or 5432),
            "tunnel_port": int(env.get("tunnel_port") or 0),
            "local_port": int(env.get("local_port") or 25432 + i),
            "enabled": enabled,
            "note": note,
        }
        if enabled and auth == "rds_iam" and not envs[key]["account_id"]:
            raise DbError(f"{CONFIG_FILE}: environment '{key}' needs an account_id for rds_iam sign-in.")
        if enabled and tunnel.get("host") and not envs[key]["tunnel_port"]:
            raise DbError(f"{CONFIG_FILE}: environment '{key}' needs a tunnel_port.")
    if not envs:
        raise DbError(f"{CONFIG_FILE}: add at least one environment under envs.")
    samples = [{"name": str(s.get("name") or "Sample"), "sql": str(s.get("sql") or "")}
               for s in (raw.get("samples") or []) if isinstance(s, dict) and s.get("sql")]
    psql = dict(raw.get("psql") or {})
    return {
        "auth": auth, "db_user": user, "databases": databases,
        "default_database": str(raw.get("default_database") or databases[0]),
        "samples": samples, "envs": envs,
        "aws": {"region": str(aws.get("region") or ""), "profile": str(aws.get("profile") or ""),
                "role_name": str(aws.get("role_name") or ""), "home": str(aws.get("home") or ""),
                "cli": str(aws.get("cli") or "aws")},
        "psql": {"bin": str(psql.get("bin") or "psql"), "lib": str(psql.get("lib") or "")},
        "tunnel": {"host": str(tunnel.get("host") or ""),
                   "proxy_port": int(tunnel.get("proxy_port") or 0),
                   "proxy_host": str(tunnel.get("proxy_host") or "")},
    }


def load_config() -> dict[str, Any] | None:
    """The active project's database settings, or None when it has none.

    ``databases.json`` (non-secret; passwords go to the secret store)::

        {
          "auth": "password",                  # or "rds_iam"
          "db_user": "qa_reader",
          "databases": ["app"],                # the first is the default
          "samples": [{"name": "Row counts", "sql": "SELECT ..."}],
          "envs": {
            "qa": {"label": "QA", "endpoint": "db.qa.example.com", "port": 5432},
            "stg": {"enabled": false, "note": "No read-only user here yet."}
          },
          "aws": {"region": "...", "profile": "...", "role_name": "...",
                  "home": "", "cli": "aws"},              # rds_iam only
          "psql": {"bin": "psql", "lib": ""},            # optional
          "tunnel": {"host": "...", "proxy_port": 0, "proxy_host": ""}   # optional
        }

    With rds_iam, each environment also needs ``account_id`` (and may name
    ``account_name``); with a tunnel, each needs ``tunnel_port`` (and may set
    ``local_port``)."""
    path = config_path()
    if path is None or not path.exists():
        return None
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise DbError(f"Could not read {path} ({exc}).") from exc
    return _normalise(raw)


def _config() -> dict[str, Any]:
    cfg = load_config()
    if cfg is None:
        where = config_path()
        raise NotConfiguredError(
            "No databases are set up for this project."
            + (f" Add {where} to use this page." if where else ""))
    return cfg


def configured() -> bool:
    try:
        return load_config() is not None
    except DbError:
        return False


def enabled_envs() -> list[str]:
    try:
        cfg = load_config()
    except DbError:
        return []
    return [k for k, e in (cfg or {}).get("envs", {}).items() if e["enabled"]]


def databases() -> list[str]:
    try:
        cfg = load_config()
    except DbError:
        return []
    return list((cfg or {}).get("databases", []))


def default_database() -> str:
    try:
        cfg = load_config()
    except DbError:
        return ""
    return (cfg or {}).get("default_database", "")


# ── SQL guard ────────────────────────────────────────────────────────────────

_ALLOWED_FIRST = {"SELECT", "WITH", "EXPLAIN", "SHOW"}
# Whole words that may never appear in an accepted statement. WITH and
# EXPLAIN can wrap writes in PostgreSQL (WITH x AS (DELETE …), EXPLAIN
# ANALYZE), and SELECT … INTO creates a table, so the scan covers the whole
# statement, not just its first keyword. String literals, quoted identifiers
# and comments are stripped first so data values cannot false-positive.
_DENIED_WORDS = {
    "INSERT", "UPDATE", "DELETE", "MERGE", "INTO", "DROP", "ALTER", "CREATE",
    "TRUNCATE", "GRANT", "REVOKE", "COPY", "CALL", "DO", "VACUUM", "ANALYZE",
    "SET", "RESET", "LOCK", "LISTEN", "NOTIFY", "UNLISTEN", "CHECKPOINT",
    "REINDEX", "DISCARD", "CLUSTER", "COMMENT", "SECURITY", "REFRESH",
}


def _strip_literals(sql: str) -> str:
    """Remove '…' strings, "…" identifiers and comments for keyword scanning."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in "'\"":
            quote = ch
            i += 1
            while i < n:
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:  # doubled quote = escaped
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(" ")
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
            out.append(" ")
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def validate_sql(sql: str) -> str:
    """Return the cleaned single statement, or raise ValueError saying why not.

    Accepts one SELECT / WITH / EXPLAIN / SHOW statement (an optional trailing
    semicolon is fine). Everything else — writes, DDL, multiple statements —
    is rejected here, before the database's own read-only transaction guard.
    """
    stmt = (sql or "").strip()
    if not stmt:
        raise ValueError("Enter a SQL query")
    if len(stmt) > MAX_SQL_CHARS:
        raise ValueError(f"Query is too long (limit {MAX_SQL_CHARS} characters)")
    scan = _strip_literals(stmt).strip()
    if scan.endswith(";"):
        scan = scan[:-1].rstrip()
    if ";" in scan:
        raise ValueError("Only one statement at a time — remove the extra ';'")
    words = re.findall(r"[A-Za-z_]+", scan)
    if not words:
        raise ValueError("Enter a SQL query")
    first = words[0].upper()
    if first not in _ALLOWED_FIRST:
        raise ValueError(
            f"Only read-only queries are allowed (SELECT, WITH, EXPLAIN, SHOW) — "
            f"this starts with {first}")
    for word in words:
        if word.upper() in _DENIED_WORDS:
            raise ValueError(
                f"Only read-only queries are allowed — '{word.upper()}' is not permitted")
    return stmt[:-1].rstrip() if stmt.endswith(";") else stmt




# ── AWS home / SSO session (rds_iam only) ────────────────────────────────────

def _aws_home(cfg: dict[str, Any] | None = None) -> Path:
    """The home directory holding the AWS CLI config + SSO cache.

    The app may run as another user than the one who signed in to AWS, so a
    configured ``aws.home`` is tried too; whichever has the SSO cache wins."""
    candidates: list[Path] = [Path.home()]
    configured_home = ((cfg or {}).get("aws") or {}).get("home") or ""
    if configured_home and Path(configured_home) not in candidates:
        candidates.append(Path(configured_home).expanduser())
    for base in candidates:
        if (base / ".aws" / "sso" / "cache").is_dir() or (base / ".aws" / "config").exists():
            return base
    return candidates[-1] if configured_home else candidates[0]


def _parse_ts(value: str) -> float | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def _sso_token(cfg: dict[str, Any] | None = None) -> tuple[str, float] | None:
    """(accessToken, expires epoch) from the AWS CLI cache, newest valid file."""
    cache = _aws_home(cfg) / ".aws" / "sso" / "cache"
    best: tuple[str, float] | None = None
    try:
        files = list(cache.glob("*.json"))
    except OSError:
        return None
    for path in files:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        token, expires = data.get("accessToken"), _parse_ts(data.get("expiresAt", ""))
        if token and expires and (best is None or expires > best[1]):
            best = (token, expires)
    return best


def sso_session(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Public view of the SSO session: present / expired / expiry time."""
    found = _sso_token(cfg)
    if not found:
        return {"present": False, "expired": True, "expires_at": ""}
    _, expires = found
    return {"present": True, "expired": expires <= time.time(),
            "expires_at": datetime.fromtimestamp(expires, UTC).isoformat()}


def _require_token(cfg: dict[str, Any]) -> str:
    found = _sso_token(cfg)
    if not found or found[1] <= time.time():
        raise SsoExpiredError(
            "Your AWS SSO session has expired. Use “Re-login to AWS SSO” on this "
            "page, approve the device in your browser, then run the query again.")
    return found[0]


def _sso_get(cfg: dict[str, Any], path: str, token: str) -> dict[str, Any]:
    """GET on the AWS SSO portal API over plain HTTPS (honours HTTPS_PROXY)."""
    portal = f"https://portal.sso.{cfg['aws']['region']}.amazonaws.com"
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    ctx = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or None)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": proxy, "http": proxy}) if proxy
        else urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx))
    req = urllib.request.Request(portal + path, headers={"x-amz-sso_bearer_token": token})
    # Some egress proxies drop connections intermittently; a fresh attempt
    # usually lands, so transport failures are retried a few times. An
    # HTTPError is a real answer from AWS (e.g. 401): surfaced at once.
    last_exc: Exception | None = None
    for attempt in range(4):
        try:
            with opener.open(req, timeout=15) as resp:  # fixed AWS host, token header only
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise DbError(f"Could not reach the AWS SSO portal ({exc}). "
                          "If this persists, re-login to AWS SSO from this page.") from exc
        except Exception as exc:  # noqa: BLE001 — retried, then surfaced as one clear error
            last_exc = exc
            if attempt < 3:
                time.sleep(0.7 * (attempt + 1))
    raise DbError(f"Could not reach the AWS SSO portal ({last_exc}). "
                  "If this persists, re-login to AWS SSO from this page.") from last_exc


_creds_lock = threading.Lock()
_creds_cache: dict[str, tuple[dict[str, str], float]] = {}


def role_credentials(cfg: dict[str, Any], env: str) -> dict[str, str]:
    """SSO role credentials for an env's account, cached until ~1 min before expiry."""
    ecfg = cfg["envs"][env]
    cache_key = f"{ecfg['account_id']}:{env}"
    with _creds_lock:
        cached = _creds_cache.get(cache_key)
        if cached and cached[1] > time.time() + 60:
            return cached[0]
    token = _require_token(cfg)
    roles = _sso_get(cfg, f"/assignment/roles?account_id={ecfg['account_id']}&max_result=100",
                     token).get("roleList") or []
    if not roles:
        raise DbError(f"No SSO role is assigned to this account ({ecfg['account_name']}).")
    wanted = cfg["aws"]["role_name"]
    role = next((r["roleName"] for r in roles if wanted and r.get("roleName") == wanted),
                roles[0].get("roleName", ""))
    data = _sso_get(cfg, f"/federation/credentials?account_id={ecfg['account_id']}"
                    f"&role_name={urllib.parse.quote(role)}", token)
    raw = data.get("roleCredentials") or {}
    if not raw.get("accessKeyId"):
        raise DbError("AWS did not return role credentials for this account.")
    creds = {"access_key_id": raw["accessKeyId"],
             "secret_access_key": raw["secretAccessKey"],
             "session_token": raw.get("sessionToken", "")}
    expires = float(raw.get("expiration", 0)) / 1000.0 or time.time() + 1800
    with _creds_lock:
        _creds_cache[cache_key] = (creds, expires)
    return creds


def creds_expiry(cfg: dict[str, Any], env: str) -> str:
    ecfg = cfg["envs"][env]
    with _creds_lock:
        cached = _creds_cache.get(f"{ecfg['account_id']}:{env}")
    if not cached:
        return ""
    return datetime.fromtimestamp(cached[1], UTC).isoformat()


def _tool(path: str, what: str) -> str:
    """Resolve a configured program (a path, or a name on PATH)."""
    found = path if os.sep in path and Path(path).exists() else shutil.which(path)
    if not found:
        raise DbError(f"{what} was not found on this host ({path}). "
                      f"Install it or set its path in {CONFIG_FILE}.")
    return found


def _iam_token(cfg: dict[str, Any], env: str, creds: dict[str, str]) -> str:
    """Mint the 15-minute RDS IAM token. Local presigning — no network call."""
    aws_cli = _tool(cfg["aws"]["cli"], "The AWS CLI")
    ecfg = cfg["envs"][env]
    env_vars = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(_aws_home(cfg)),
        "AWS_ACCESS_KEY_ID": creds["access_key_id"],
        "AWS_SECRET_ACCESS_KEY": creds["secret_access_key"],
        "AWS_SESSION_TOKEN": creds["session_token"],
        "AWS_DEFAULT_REGION": cfg["aws"]["region"],
    }
    try:
        proc = subprocess.run(
            [aws_cli, "rds", "generate-db-auth-token",
             "--hostname", ecfg["endpoint"], "--port", str(ecfg["port"]),
             "--region", cfg["aws"]["region"], "--username", cfg["db_user"]],
            capture_output=True, text=True, timeout=30, env=env_vars)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DbError(f"Could not generate the database login token ({exc}).") from exc
    token = proc.stdout.strip()
    if proc.returncode != 0 or not token:
        raise DbError("Could not generate the database login token. "
                      "The SSO role may have expired — re-login to AWS SSO and retry.")
    return token


def _password(cfg: dict[str, Any], env: str) -> str:
    if cfg["auth"] == "rds_iam":
        return _iam_token(cfg, env, role_credentials(cfg, env))
    from oapw.project import secrets
    value = secrets.get_secret(SECRET_SERVICE, env)
    if not value:
        raise DbError(f"No database password is saved for {cfg['envs'][env]['label']} "
                      f"(secret store: service {SECRET_SERVICE}, key {env}).")
    return value


# ── Tunnel + in-process forwarder (optional) ─────────────────────────────────

def _proxy_parts(cfg: dict[str, Any]) -> tuple[str, int, str | None]:
    """(host, port, Proxy-Authorization value) for the tunnel's CONNECT proxy.

    The host and credentials come from HTTPS_PROXY unless tunnel.proxy_host is
    set; the port is always tunnel.proxy_port."""
    raw = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    parsed = urllib.parse.urlparse(raw)
    host = cfg["tunnel"]["proxy_host"] or parsed.hostname or ""
    if not host:
        raise DbError("The database tunnel needs a proxy: set HTTPS_PROXY or tunnel.proxy_host.")
    auth = None
    if parsed.username:
        user = urllib.parse.unquote(parsed.username)
        password = urllib.parse.unquote(parsed.password or "")
        auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    return host, cfg["tunnel"]["proxy_port"], auth


def _tunnel_connect(cfg: dict[str, Any], target_port: int, timeout: float = 20) -> Any:
    """Open a TCP connection to the tunnel host through the CONNECT proxy."""
    target_host = cfg["tunnel"]["host"]
    host, port, auth = _proxy_parts(cfg)
    sock = socket.create_connection((host, port), timeout=timeout)
    req = (f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
           f"Host: {target_host}:{target_port}\r\n")
    if auth:
        req += f"Proxy-Authorization: {auth}\r\n"
    sock.sendall((req + "\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            sock.close()
            raise DbError("The database tunnel closed the connection.")
        buf += chunk
    status = buf.split(b"\r\n", 1)[0]
    if b" 200 " not in status:
        sock.close()
        raise DbError(f"The database tunnel refused the connection ({status.decode('utf-8', 'replace')}).")
    rest = buf.split(b"\r\n\r\n", 1)[1]
    out: Any = sock
    if rest:  # bytes already read past the CONNECT headers belong to the stream
        out = _PreloadedSocket(sock, rest)
    out.settimeout(None)
    return out


class _PreloadedSocket:
    """Socket wrapper that replays bytes read past the CONNECT response first."""

    def __init__(self, sock: socket.socket, preloaded: bytes) -> None:
        self._sock, self._buf = sock, preloaded

    def recv(self, n: int) -> bytes:
        if self._buf:
            out, self._buf = self._buf[:n], self._buf[n:]
            return out
        return self._sock.recv(n)

    def sendall(self, data: bytes) -> None:
        self._sock.sendall(data)

    def settimeout(self, value: float | None) -> None:
        self._sock.settimeout(value)

    def close(self) -> None:
        self._sock.close()


def _pipe(src: Any, dst: Any) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.close()
        except OSError:
            pass


_forwarders: dict[int, str] = {}   # local port -> "running" | "external"
_fwd_lock = threading.Lock()


def ensure_forwarder(cfg: dict[str, Any], env: str) -> None:
    """Start this process's localhost forwarder for an env (lazily, once).

    If something already listens on the port (e.g. a helper started outside
    the app), probe it and reuse it instead of fighting over the bind."""
    ecfg = cfg["envs"][env]
    local_port, tunnel_port = ecfg["local_port"], ecfg["tunnel_port"]
    with _fwd_lock:
        if local_port in _forwarders:
            return
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind(("127.0.0.1", local_port))
        except OSError as exc:
            server.close()
            if _probe_local(local_port):
                _forwarders[local_port] = "external"
                return
            raise DbError(
                f"Port {local_port} is already in use but does not answer as "
                "the database bridge — the app may need a restart.") from exc
        server.listen(20)
        _forwarders[local_port] = "running"

    def serve() -> None:
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=_forward_conn, args=(cfg, tunnel_port, client),
                             daemon=True).start()

    threading.Thread(target=serve, daemon=True, name=f"db-fwd-{env}").start()


def _forward_conn(cfg: dict[str, Any], tunnel_port: int, client: socket.socket) -> None:
    try:
        upstream = _tunnel_connect(cfg, tunnel_port)
    except Exception:  # noqa: BLE001 — a failed connection just closes this socket
        try:
            client.close()
        except OSError:
            pass
        return
    threading.Thread(target=_pipe, args=(client, upstream), daemon=True).start()
    threading.Thread(target=_pipe, args=(upstream, client), daemon=True).start()


# ── Reachability probe (PostgreSQL SSLRequest) ───────────────────────────────

_SSL_REQUEST = b"\x00\x00\x00\x08\x04\xd2\x16\x2f"   # length 8, code 80877103


def probe_env(cfg: dict[str, Any], env: str, timeout: float = 8) -> tuple[bool, str]:
    """(reachable, detail): ask PostgreSQL whether it speaks SSL, through the
    tunnel when there is one. An 'S' or 'N' reply means the whole path is up.
    No credentials are involved."""
    ecfg = cfg["envs"][env]
    started = time.monotonic()
    try:
        if cfg["tunnel"]["host"]:
            sock: Any = _tunnel_connect(cfg, ecfg["tunnel_port"], timeout=timeout)
        else:
            sock = socket.create_connection((ecfg["endpoint"], ecfg["port"]), timeout=timeout)
        try:
            sock.settimeout(timeout)
            sock.sendall(_SSL_REQUEST)
            reply = sock.recv(1)
        finally:
            sock.close()
    except DbError as exc:
        return False, str(exc)
    except OSError as exc:
        return False, f"connection failed ({exc})"
    ms = int((time.monotonic() - started) * 1000)
    if reply in (b"S", b"N"):
        return True, f"PostgreSQL answered in {ms} ms"
    return False, "the server answered, but not with a PostgreSQL greeting"


def _probe_local(port: int, timeout: float = 8) -> bool:
    """Does something on this localhost port already answer as the database?"""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.sendall(_SSL_REQUEST)
            return sock.recv(1) in (b"S", b"N")
    except OSError:
        return False


# ── Query execution ──────────────────────────────────────────────────────────

_NULL = "\x01NULL\x01"


def run_query(env: str, database: str, sql: str) -> dict[str, Any]:
    cfg = _config()
    ecfg = cfg["envs"].get(env or "")
    if ecfg is None:
        raise ValueError("Unknown environment")
    if not ecfg["enabled"]:
        raise ValueError(ecfg["note"] or f"The {ecfg['label']} database is not enabled.")
    database = database or cfg["default_database"]
    if database not in cfg["databases"]:
        raise ValueError("Unknown database")
    stmt = validate_sql(sql)
    psql = _tool(cfg["psql"]["bin"], "psql")
    if cfg["tunnel"]["host"]:
        ensure_forwarder(cfg, env)
        host, port = "127.0.0.1", ecfg["local_port"]
    else:
        host, port = ecfg["endpoint"], ecfg["port"]
    secret = _password(cfg, env)
    env_vars = dict(os.environ)
    env_vars["PGPASSWORD"] = secret  # in-memory only; never logged or stored
    env_vars["PGOPTIONS"] = "-c default_transaction_read_only=on -c statement_timeout=30000"
    if cfg["psql"]["lib"]:
        env_vars["LD_LIBRARY_PATH"] = cfg["psql"]["lib"] + os.pathsep + env_vars.get("LD_LIBRARY_PATH", "")
    conn = (f"host={host} port={port} dbname={database} "
            f"user={cfg['db_user']} sslmode=require connect_timeout=20")
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [psql, conn, "--csv", "-P", f"null={_NULL}", "-v", "ON_ERROR_STOP=1", "-c", stmt],
            capture_output=True, text=True, timeout=45, env=env_vars)
    except subprocess.TimeoutExpired as exc:
        raise DbError("The query ran past 45 seconds and was stopped. "
                      "Narrow it down (add filters or a LIMIT).") from exc
    except OSError as exc:
        raise DbError(f"Could not start psql ({exc}).") from exc
    elapsed = int((time.monotonic() - started) * 1000)
    if proc.returncode != 0:
        raise DbError(_friendly_psql_error(cfg, proc.stderr or ""))
    rows = list(csv.reader(io.StringIO(proc.stdout)))
    if not rows:
        return {"columns": [], "rows": [], "rowCount": 0, "truncated": False,
                "elapsedMs": elapsed}
    columns, data = rows[0], rows[1:]
    truncated = len(data) > ROW_CAP
    data = [[None if cell == _NULL else cell for cell in row] for row in data[:ROW_CAP]]
    return {"columns": columns, "rows": data, "rowCount": len(data),
            "truncated": truncated, "elapsedMs": elapsed}


def _friendly_psql_error(cfg: dict[str, Any], stderr: str) -> str:
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    first = lines[0] if lines else "The database returned an error."
    if "PAM authentication failed" in stderr:
        return ("Database login failed — the IAM token was rejected. Your SSO role "
                "credentials may have expired; re-login to AWS SSO and try again.")
    if "password authentication failed" in stderr:
        return "Database login failed — check the saved password for this environment."
    if "could not connect" in stderr or "timeout expired" in stderr or \
            "Connection refused" in stderr:
        if cfg["tunnel"]["host"]:
            return ("Could not reach the database through the tunnel. Check that the "
                    "tunnel host and its forwarder are up, then retry.")
        return "Could not reach the database. Check the endpoint and your network, then retry."
    # SQL errors are genuinely useful verbatim (syntax, unknown table, …).
    return re.sub(r"^psql:\s*error:\s*", "", first)


# ── Status ───────────────────────────────────────────────────────────────────

def status() -> dict[str, Any]:
    path = config_path()
    try:
        cfg = load_config()
    except DbError as exc:
        return {"configured": False, "config_path": str(path or ""), "error": str(exc),
                "envs": [], "databases": [], "samples": [], "auth": ""}
    if cfg is None:
        return {"configured": False, "config_path": str(path or ""), "error": "",
                "envs": [], "databases": [], "samples": [], "auth": ""}
    probes: dict[str, tuple[bool, str]] = {}

    def run(env: str) -> None:
        probes[env] = probe_env(cfg, env)

    threads = [threading.Thread(target=run, args=(e,)) for e, c in cfg["envs"].items() if c["enabled"]]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    envs = []
    for key, ecfg in cfg["envs"].items():
        if ecfg["enabled"]:
            ok, detail = probes.get(key, (None, "probe did not complete"))
        else:
            ok, detail = None, ecfg["note"]
        envs.append({"id": key, "label": ecfg["label"], "enabled": ecfg["enabled"],
                     "note": ecfg["note"], "reachable": ok, "detail": detail,
                     "creds_expires_at": creds_expiry(cfg, key)
                     if ecfg["enabled"] and cfg["auth"] == "rds_iam" else ""})
    return {"configured": True, "config_path": str(path or ""), "error": "",
            "auth": cfg["auth"], "db_user": cfg["db_user"],
            "sso": sso_session(cfg) if cfg["auth"] == "rds_iam" else None,
            "envs": envs, "databases": cfg["databases"],
            "default_database": cfg["default_database"], "samples": cfg["samples"]}


# ── SSO device-code re-login (rds_iam only) ──────────────────────────────────

_login_lock = threading.Lock()
_login: dict[str, Any] = {"proc": None, "started_at": 0.0}
_LOGIN_LOG = Path(tempfile.gettempdir()) / "oapw-sso-login.log"
_URL_RE = re.compile(r"https://\S+signin\.aws\S*")
_CODE_RE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4})\b")


def _login_output() -> tuple[str, str]:
    try:
        text = _LOGIN_LOG.read_text(errors="replace")
    except OSError:
        return "", ""
    url = _URL_RE.search(text)
    # The CLI prints "Then enter the code:" right before the code; search from
    # there first so a look-alike fragment inside the long URL cannot win.
    tail = text.lower().rfind("enter the code")
    code = _CODE_RE.search(text[tail:] if tail >= 0 else text) or _CODE_RE.search(text)
    return (url.group(0) if url else "", code.group(1) if code else "")


def _login_env(cfg: dict[str, Any]) -> dict[str, str]:
    """Environment for the `aws sso login` child: the service's own (proxy
    variables included, which some hosts need to reach AWS) with HOME pinned
    to the AWS home."""
    env_vars = dict(os.environ)
    env_vars["HOME"] = str(_aws_home(cfg))
    return env_vars


def _login_error() -> str:
    """Last meaningful line of the login log, for surfacing failures."""
    try:
        tail = [ln.strip() for ln in _LOGIN_LOG.read_text(errors="replace")
                .splitlines() if ln.strip()]
    except OSError:
        return ""
    return tail[-1] if tail else ""


def sso_login_start() -> dict[str, Any]:
    """Start (or report) the detached `aws sso login` device-code flow.

    The CLI prints a verification URL and a short code, which the page shows
    to the owner. The process polls AWS until the device is approved or the
    code expires. If the CLI exits before printing a code, the failure is
    returned in "error" immediately."""
    cfg = _config()
    if cfg["auth"] != "rds_iam":
        raise DbError("This project's databases do not sign in through AWS SSO.")
    with _login_lock:
        proc = _login["proc"]
        if proc is not None and proc.poll() is None:
            url, code = _login_output()
            return {"running": True, "url": url, "code": code, "error": ""}
        aws_cli = _tool(cfg["aws"]["cli"], "The AWS CLI")
        args = [aws_cli, "sso", "login", "--use-device-code"]
        if cfg["aws"]["profile"]:
            args[3:3] = ["--profile", cfg["aws"]["profile"]]
        with open(_LOGIN_LOG, "w") as log:
            _login["proc"] = subprocess.Popen(
                args, stdout=log, stderr=subprocess.STDOUT, env=_login_env(cfg),
                start_new_session=True)
        _login["started_at"] = time.time()
    # The URL + code usually appear within a few seconds; wait briefly for them.
    url = code = ""
    for _ in range(40):
        url, code = _login_output()
        if url and code:
            break
        if _login["proc"].poll() is not None:
            break
        time.sleep(0.5)
    running = _login["proc"].poll() is None
    error = ""
    if not running and not (url and code):
        error = _login_error() or "The AWS SSO login did not start."
    return {"running": running, "url": url, "code": code, "error": error}


def sso_login_status() -> dict[str, Any]:
    try:
        cfg = load_config()
    except DbError:
        cfg = None
    with _login_lock:
        proc, started = _login["proc"], _login["started_at"]
    url, code = _login_output()
    session = sso_session(cfg)
    if proc is None:
        return {"running": False, "done": False, "url": "", "code": "",
                "sso": session, "error": ""}
    rc = proc.poll()
    if rc is None:
        return {"running": True, "done": False, "url": url, "code": code,
                "sso": session, "error": ""}
    done = rc == 0 and session["present"] and not session["expired"]
    error = ""
    if rc != 0:
        error = _login_error() or "The login did not complete."
        if started and time.time() - started > 900 and "expired" not in error.lower():
            error = "The device code expired before it was approved — start the login again."
    return {"running": False, "done": done, "url": url, "code": code,
            "sso": session, "error": error}
