"""The Database page — read-only SQL against the Freedom Aurora databases.

Achal asked for a page in this app where he can run queries himself instead
of asking Muse each time. The databases are AWS Aurora PostgreSQL in the
Freedom VPCs; there are no standing passwords — access is an RDS IAM token
(15 minutes) minted from AWS SSO role credentials, as DB user ``ajoshi``
(role ``fca_role_read_only``: SELECT only). The network path off this VM is
the one proven on 2026-12-22: a CONNECT tunnel through the runtime proxy
(only its port changed to 3130, per the Tailscale connector) to Achal's Mac
on his tailnet, whose local forwarder passes the connection through his
OpenVPN tunnel to the Aurora instance. A small threaded forwarder inside
this process exposes that as plain localhost ports for psql.

Read-only is enforced twice: this module only accepts a single
SELECT/WITH/EXPLAIN/SHOW statement (see :func:`validate_sql`), and psql runs
with ``default_transaction_read_only=on`` plus a 30s statement timeout.

Credentials and tokens are handled in memory only: the SSO access token is
read from the AWS CLI's own cache, role credentials are cached until they
expire, and the IAM token exists solely as psql's PGPASSWORD environment
variable for one subprocess call. Nothing secret is logged or stored here.

Environments: QA and RC are enabled. STG exists in the picker but stays
disabled — the DBA has not created the ``ajoshi`` DB user there yet
(Capability Matrix v10). Production is never involved.
"""

from __future__ import annotations

import base64
import csv
import io
import json
import os
import re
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

DB_USER = "ajoshi"
SSO_START_URL = "https://fcanalytics.awsapps.com/start"
SSO_REGION = "us-west-2"
SSO_PORTAL = "https://portal.sso.us-west-2.amazonaws.com"
MAC_HOST = "100.92.96.11"  # Achal's Mac on his tailnet (subnet/forwarder host)
ROW_CAP = 500
MAX_SQL_CHARS = 20_000

_DB_ACCESS = Path("/home/hatch/workspace/db-access")
AWS_CLI = _DB_ACCESS / "bin" / "aws"
PSQL = _DB_ACCESS / "pg" / "bin" / "psql"
PSQL_LIB = _DB_ACCESS / "pg" / "usr" / "lib" / "x86_64-linux-gnu"

ENVS: dict[str, dict[str, Any]] = {
    "qa": {
        "label": "QA",
        "account_id": "507222806522",
        "account_name": "Quality Assurance",
        "endpoint": "freedom-aurora-postgres-dbcluster-3k4vkgmmc579.cluster-cgyj1kp3uhz7"
                    ".us-west-2.rds.amazonaws.com",
        "mac_port": 15432,      # Mac forwarder port → QA Aurora instance
        "local_port": 25432,    # this process's forwarder → psql target
        "enabled": True,
        "note": "",
    },
    "rc": {
        "label": "RC",
        "account_id": "636329746542",
        "account_name": "Release",
        "endpoint": "freedom-aurora-postgres-dbcluster-mhofnrbvpjow.cluster-c9k3ppj93qom"
                    ".us-west-2.rds.amazonaws.com",
        "mac_port": 15433,
        "local_port": 25433,
        "enabled": True,
        "note": "",
    },
    "stg": {
        "label": "STG",
        "account_id": "",
        "account_name": "Staging",
        "endpoint": "",
        "mac_port": 15434,
        "local_port": 25434,
        "enabled": False,
        "note": "Disabled: the DBA has not created the ajoshi database user in STG yet.",
    },
}

DATABASES = ["freedom", "hangfire", "fca-migration-shared"]

SAMPLES: list[dict[str, str]] = [
    {"name": "Counts: workers / projects / companies",
     "sql": "SELECT (SELECT count(*) FROM fca.\"Workers\") AS workers,\n"
            "       (SELECT count(*) FROM fca.\"Projects\") AS projects,\n"
            "       (SELECT count(*) FROM fca.\"Companies\") AS companies"},
    {"name": "Tonight's projects — workers by status",
     "sql": "SELECT p.\"Name\" AS project, wp.\"WorkerProjectStatus\" AS status, count(*) AS workers\n"
            "FROM fca.\"WorkerProjects\" wp\n"
            "JOIN fca.\"Projects\" p ON p.\"Id\" = wp.\"ProjectId\"\n"
            "WHERE p.\"Id\" IN ('3105211d-fa6b-4d84-9e11-7020853ef769',\n"
            "                  'e7daf3cb-eccf-4c99-aa81-ef774d363909')\n"
            "GROUP BY p.\"Name\", wp.\"WorkerProjectStatus\""},
    {"name": "Top tables by estimated rows",
     "sql": "SELECT schemaname AS schema, relname AS table, n_live_tup AS est_rows\n"
            "FROM pg_stat_user_tables ORDER BY n_live_tup DESC LIMIT 15"},
]


class DbError(Exception):
    """A query could not be run; the message is written for Achal, not a log."""


class SsoExpiredError(DbError):
    """No usable AWS SSO session — the page offers the re-login flow."""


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


# ── AWS home / SSO session ───────────────────────────────────────────────────

def _aws_home() -> Path:
    """The home directory holding the AWS CLI config + SSO cache.

    The app service runs as root, so Path.home() may not be Achal's home;
    prefer whichever candidate actually has the SSO cache/config."""
    candidates: list[Path] = []
    for base in (Path.home(), Path("/home/hatch")):
        if base not in candidates:
            candidates.append(base)
    for base in candidates:
        if (base / ".aws" / "sso" / "cache").is_dir() or (base / ".aws" / "config").exists():
            return base
    return candidates[0]


def _parse_ts(value: str) -> float | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def _sso_token() -> tuple[str, float] | None:
    """(accessToken, expires epoch) from the AWS CLI cache, newest valid file."""
    cache = _aws_home() / ".aws" / "sso" / "cache"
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


def sso_session() -> dict[str, Any]:
    """Public view of the SSO session: present / expired / expiry time."""
    found = _sso_token()
    if not found:
        return {"present": False, "expired": True, "expires_at": ""}
    _, expires = found
    return {"present": True, "expired": expires <= time.time(),
            "expires_at": datetime.fromtimestamp(expires, UTC).isoformat()}


def _require_token() -> str:
    found = _sso_token()
    if not found or found[1] <= time.time():
        raise SsoExpiredError(
            "Your AWS SSO session has expired. Use “Re-login to AWS SSO” on this "
            "page, approve the device in your browser, then run the query again.")
    return found[0]


# ── SSO REST API (botocore cannot use this VM's proxies; plain HTTPS can) ───

def _sso_get(path: str, token: str) -> dict[str, Any]:
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    ctx = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or None)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": proxy, "http": proxy}) if proxy
        else urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx))
    req = urllib.request.Request(SSO_PORTAL + path,
                                 headers={"x-amz-sso_bearer_token": token})
    # The VM's egress proxy intermittently drops connections ("Remote end
    # closed connection without response" — seen repeatedly on 2026-12-22,
    # roughly half of attempts); a fresh attempt usually lands, so retry
    # transport failures a few times before surfacing an error. An HTTPError
    # is a real answer from AWS (e.g. 401) — surfaced at once, never retried.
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


def role_credentials(env: str) -> dict[str, str]:
    """SSO role credentials for an env's account, cached until ~1 min before expiry."""
    cfg = ENVS[env]
    with _creds_lock:
        cached = _creds_cache.get(env)
        if cached and cached[1] > time.time() + 60:
            return cached[0]
    token = _require_token()
    roles = _sso_get(f"/assignment/roles?account_id={cfg['account_id']}&max_result=100",
                     token).get("roleList") or []
    if not roles:
        raise DbError(f"No SSO role is assigned to this account ({cfg['account_name']}).")
    role = next((r["roleName"] for r in roles if r.get("roleName") == "freedom-tester"),
                roles[0].get("roleName", ""))
    data = _sso_get(f"/federation/credentials?account_id={cfg['account_id']}"
                    f"&role_name={urllib.parse.quote(role)}", token)
    raw = data.get("roleCredentials") or {}
    if not raw.get("accessKeyId"):
        raise DbError("AWS did not return role credentials for this account.")
    creds = {"access_key_id": raw["accessKeyId"],
             "secret_access_key": raw["secretAccessKey"],
             "session_token": raw.get("sessionToken", "")}
    expires = float(raw.get("expiration", 0)) / 1000.0 or time.time() + 1800
    with _creds_lock:
        _creds_cache[env] = (creds, expires)
    return creds


def creds_expiry(env: str) -> str:
    with _creds_lock:
        cached = _creds_cache.get(env)
    if not cached:
        return ""
    return datetime.fromtimestamp(cached[1], UTC).isoformat()


def _iam_token(env: str, creds: dict[str, str]) -> str:
    """Mint the 15-minute RDS IAM token. Local presigning — no network call."""
    if not AWS_CLI.exists():
        raise DbError("The AWS CLI is not installed on this host (expected in ~/workspace/db-access).")
    env_vars = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(_aws_home()),
        "AWS_ACCESS_KEY_ID": creds["access_key_id"],
        "AWS_SECRET_ACCESS_KEY": creds["secret_access_key"],
        "AWS_SESSION_TOKEN": creds["session_token"],
        "AWS_DEFAULT_REGION": SSO_REGION,
    }
    try:
        proc = subprocess.run(
            [str(AWS_CLI), "rds", "generate-db-auth-token",
             "--hostname", ENVS[env]["endpoint"], "--port", "5432",
             "--region", SSO_REGION, "--username", DB_USER],
            capture_output=True, text=True, timeout=30, env=env_vars)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DbError(f"Could not generate the database login token ({exc}).") from exc
    token = proc.stdout.strip()
    if proc.returncode != 0 or not token:
        raise DbError("Could not generate the database login token. "
                      "The SSO role may have expired — re-login to AWS SSO and retry.")
    return token


# ── Tunnel + in-process forwarder ────────────────────────────────────────────

def _proxy_parts() -> tuple[str, int, str | None]:
    """(host, 3130, Proxy-Authorization value) from the runtime proxy env.

    The Tailscale tunnel is the ordinary egress proxy with only its port
    changed to 3130 — see the Tailscale connector doc."""
    raw = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    parsed = urllib.parse.urlparse(raw)
    host = parsed.hostname or "hatch-egress-proxy"
    auth = None
    if parsed.username:
        user = urllib.parse.unquote(parsed.username)
        password = urllib.parse.unquote(parsed.password or "")
        auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    return host, 3130, auth


def _tunnel_connect(target_host: str, target_port: int, timeout: float = 20) -> socket.socket:
    """Open a TCP connection to a tailnet address through the 3130 proxy."""
    host, port, auth = _proxy_parts()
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
            raise DbError("The Tailscale tunnel closed the connection.")
        buf += chunk
    status = buf.split(b"\r\n", 1)[0]
    if b" 200 " not in status:
        sock.close()
        raise DbError(f"The Tailscale tunnel refused the connection ({status.decode('utf-8', 'replace')}).")
    rest = buf.split(b"\r\n\r\n", 1)[1]
    if rest:  # bytes already read past the CONNECT headers belong to the stream
        sock = _PreloadedSocket(sock, rest)
    sock.settimeout(None)
    return sock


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


_forwarders: dict[str, str] = {}   # env -> "running" | "external"
_fwd_lock = threading.Lock()


def ensure_forwarder(env: str) -> None:
    """Start this process's localhost forwarder for an env (lazily, once).

    If something already listens on the port (e.g. a helper started outside
    the app), probe it and reuse it instead of fighting over the bind."""
    cfg = ENVS[env]
    with _fwd_lock:
        if env in _forwarders:
            return
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind(("127.0.0.1", cfg["local_port"]))
        except OSError as exc:
            server.close()
            if _probe_local(env):
                _forwarders[env] = "external"
                return
            raise DbError(
                f"Port {cfg['local_port']} is already in use but does not answer as "
                "the database bridge — the app may need a restart.") from exc
        server.listen(20)
        _forwarders[env] = "running"

    def serve() -> None:
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=_forward_conn, args=(env, client), daemon=True).start()

    threading.Thread(target=serve, daemon=True, name=f"db-fwd-{env}").start()


def _forward_conn(env: str, client: socket.socket) -> None:
    cfg = ENVS[env]
    try:
        upstream = _tunnel_connect(MAC_HOST, cfg["mac_port"])
    except Exception:  # noqa: BLE001 — a failed connection just closes this socket
        try:
            client.close()
        except OSError:
            pass
        return
    threading.Thread(target=_pipe, args=(client, upstream), daemon=True).start()
    threading.Thread(target=_pipe, args=(upstream, client), daemon=True).start()


# ── Reachability probe (PostgreSQL SSLRequest — proves Aurora answers) ──────

def probe_env(env: str, timeout: float = 8) -> tuple[bool, str]:
    """(reachable, detail): tunnel to the Mac forwarder and ask PostgreSQL
    whether it speaks SSL. An 'S' reply means the whole chain — tunnel, Mac
    forwarder, VPN, Aurora — is up. No credentials are involved."""
    cfg = ENVS[env]
    started = time.monotonic()
    try:
        sock = _tunnel_connect(MAC_HOST, cfg["mac_port"], timeout=timeout)
        try:
            sock.settimeout(timeout)
            # SSLRequest: length 8, code 80877103. PostgreSQL replies 'S' or 'N'.
            sock.sendall(b"\x00\x00\x00\x08\x04\xd2\x16\x2f")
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
    return False, "the bridge answered, but not with a PostgreSQL greeting"


def _probe_local(env: str, timeout: float = 8) -> bool:
    """Does something on this env's localhost port already answer as the DB?
    Used when the port is taken — an external helper may already forward it."""
    cfg = ENVS[env]
    try:
        with socket.create_connection(("127.0.0.1", cfg["local_port"]), timeout=timeout) as sock:
            sock.sendall(b"\x00\x00\x00\x08\x04\xd2\x16\x2f")  # SSLRequest, as in probe_env
            return sock.recv(1) in (b"S", b"N")
    except OSError:
        return False


# ── Query execution ──────────────────────────────────────────────────────────

_NULL = "\x01NULL\x01"


def run_query(env: str, database: str, sql: str) -> dict[str, Any]:
    cfg = ENVS.get(env or "")
    if cfg is None:
        raise ValueError("Unknown environment")
    if not cfg["enabled"]:
        raise ValueError(cfg["note"] or f"The {cfg['label']} database is not enabled.")
    if database not in DATABASES:
        raise ValueError("Unknown database")
    stmt = validate_sql(sql)
    ensure_forwarder(env)
    token = _iam_token(env, role_credentials(env))
    if not PSQL.exists():
        raise DbError("psql is not installed on this host (expected in ~/workspace/db-access).")
    env_vars = dict(os.environ)
    env_vars["PGPASSWORD"] = token  # in-memory only; never logged or stored
    env_vars["PGOPTIONS"] = "-c default_transaction_read_only=on -c statement_timeout=30000"
    env_vars["LD_LIBRARY_PATH"] = str(PSQL_LIB) + os.pathsep + env_vars.get("LD_LIBRARY_PATH", "")
    conn = (f"host=127.0.0.1 port={cfg['local_port']} dbname={database} "
            f"user={DB_USER} sslmode=require connect_timeout=20")
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [str(PSQL), conn, "--csv", "-P", f"null={_NULL}", "-v", "ON_ERROR_STOP=1",
             "-c", stmt],
            capture_output=True, text=True, timeout=45, env=env_vars)
    except subprocess.TimeoutExpired as exc:
        raise DbError("The query ran past 45 seconds and was stopped. "
                      "Narrow it down (add filters or a LIMIT).") from exc
    except OSError as exc:
        raise DbError(f"Could not start psql ({exc}).") from exc
    elapsed = int((time.monotonic() - started) * 1000)
    if proc.returncode != 0:
        raise DbError(_friendly_psql_error(proc.stderr or ""))
    rows = list(csv.reader(io.StringIO(proc.stdout)))
    if not rows:
        return {"columns": [], "rows": [], "rowCount": 0, "truncated": False,
                "elapsedMs": elapsed}
    columns, data = rows[0], rows[1:]
    truncated = len(data) > ROW_CAP
    data = [[None if cell == _NULL else cell for cell in row] for row in data[:ROW_CAP]]
    return {"columns": columns, "rows": data, "rowCount": len(data),
            "truncated": truncated, "elapsedMs": elapsed}


def _friendly_psql_error(stderr: str) -> str:
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    first = lines[0] if lines else "The database returned an error."
    if "PAM authentication failed" in stderr:
        return ("Database login failed — the IAM token was rejected. Your SSO role "
                "credentials may have expired; re-login to AWS SSO and try again.")
    if "could not connect" in stderr or "timeout expired" in stderr or \
            "Connection refused" in stderr:
        return ("Could not reach the database through the bridge. Check that Achal's "
                "Mac is awake, the OpenVPN connection is up and the forwarder window "
                "is still open, then retry.")
    # SQL errors are genuinely useful verbatim (syntax, unknown table, …).
    return re.sub(r"^psql:\s*error:\s*", "", first)


# ── Status ───────────────────────────────────────────────────────────────────

def status() -> dict[str, Any]:
    probes: dict[str, tuple[bool, str]] = {}

    def run(env: str) -> None:
        probes[env] = probe_env(env)

    threads = [threading.Thread(target=run, args=(e,)) for e, c in ENVS.items() if c["enabled"]]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    envs = []
    for key, cfg in ENVS.items():
        if cfg["enabled"]:
            ok, detail = probes.get(key, (None, "probe did not complete"))
        else:
            ok, detail = None, cfg["note"]
        envs.append({"id": key, "label": cfg["label"], "enabled": cfg["enabled"],
                     "note": cfg["note"], "reachable": ok, "detail": detail,
                     "creds_expires_at": creds_expiry(key) if cfg["enabled"] else ""})
    return {"sso": sso_session(), "envs": envs, "databases": DATABASES,
            "samples": SAMPLES}


# ── SSO device-code re-login ─────────────────────────────────────────────────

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


def _login_env() -> dict[str, str]:
    """Environment for the `aws sso login` child process.

    Keep the service environment as-is (only HOME is pinned): on this
    VM the AWS CLI can only reach AWS through the egress proxy in
    HTTPS_PROXY — verified 2026-12-22 by direct experiment (with the
    proxy variables the CLI prints a device code; without them it dies
    with an SSL WRONG_VERSION_NUMBER error because direct egress is
    intercepted). An earlier hypothesis that the proxy variables should
    be stripped was tested and disproven the same day."""
    env_vars = dict(os.environ)
    env_vars["HOME"] = str(_aws_home())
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

    The CLI prints a verification URL and a short code, which the page
    shows to Achal. The process polls AWS until he approves or the code
    expires. If the CLI exits before printing a code, the failure is
    returned in "error" immediately instead of leaving the page on a
    "waiting for the login link" panel."""
    with _login_lock:
        proc = _login["proc"]
        if proc is not None and proc.poll() is None:
            url, code = _login_output()
            return {"running": True, "url": url, "code": code, "error": ""}
        if not AWS_CLI.exists():
            raise DbError("The AWS CLI is not installed on this host "
                          "(expected in ~/workspace/db-access).")
        env_vars = _login_env()
        with open(_LOGIN_LOG, "w") as log:
            _login["proc"] = subprocess.Popen(
                [str(AWS_CLI), "sso", "login", "--profile", "qa", "--use-device-code"],
                stdout=log, stderr=subprocess.STDOUT, env=env_vars, start_new_session=True)
        _login["started_at"] = time.time()
    # The URL + code usually appear within a few seconds; wait briefly for them.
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
    with _login_lock:
        proc, started = _login["proc"], _login["started_at"]
    url, code = _login_output()
    session = sso_session()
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
