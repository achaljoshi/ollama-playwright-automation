"""Secret storage backends.

QA Agent Team keeps passwords and tokens out of project files. Where they live
depends on where the tool runs:

- ``keyring`` (default): the OS keyring — right for a laptop with a desktop
  session (macOS Keychain, Windows Credential Manager, Linux Secret Service).
- ``env``: read-only, from environment variables. For hosts that inject secrets
  at process start (containers, CI, Muse's secure secret store). A secret
  stored under service ``S`` and key ``K`` is read from
  ``OAPW_SECRET__<S>__<K>`` with the service and key upper-cased and every
  non-alphanumeric character replaced by ``_`` (e.g. service ``oapw:persona``,
  key ``shop:qa:qa-admin`` → ``OAPW_SECRET__OAPW_PERSONA__SHOP_QA_QA_ADMIN``).
  Writing raises :class:`SecretBackendError`: change the variable where the
  host defines it.
- ``file``: a JSON file at ``$OAPW_HOME/secrets.json`` (mode 0600, atomic
  writes). For headless hosts without a Secret Service backend (e.g. Muse's
  Linux workspace), where the host's own secret manager owns and protects the
  file. The file is never part of a project bundle or the repository.
- ``env+file``: both. Reads the environment variable first, then the file;
  writes go to the file. For hosts whose secret manager injects some secrets
  at start (e.g. Azure Key Vault on the VM) while the app still stores its own
  (the web login's password hash, keys typed on the System page). A secret
  that comes from the environment cannot be changed or removed from the app.

Select with ``OAPW_SECRET_BACKEND=keyring|env|file|env+file``. Service names and keys
are identical across backends, so existing keyring entries keep working when
the backend is left at the default.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

BACKEND_ENV = "OAPW_SECRET_BACKEND"
_BACKENDS = ("keyring", "env", "file", "env+file")


class SecretBackendError(RuntimeError):
    pass


def backend_name() -> str:
    name = os.environ.get(BACKEND_ENV, "keyring").strip().lower() or "keyring"
    if name not in _BACKENDS:
        raise SecretBackendError(
            f"{BACKEND_ENV} must be one of {', '.join(_BACKENDS)} (got {name!r})"
        )
    return name


def env_var_name(service: str, key: str) -> str:
    """The environment variable an env-backend secret is read from."""
    clean = lambda s: re.sub(r"[^A-Z0-9]+", "_", s.upper()).strip("_")  # noqa: E731
    return f"OAPW_SECRET__{clean(service)}__{clean(key)}"


def get_secret(service: str, key: str) -> str:
    """The secret for (service, key), or "" when absent. Never raises for a missing secret."""
    name = backend_name()
    if name == "env":
        return os.environ.get(env_var_name(service, key), "")
    if name == "file":
        return _file_read().get(_file_key(service, key), "")
    if name == "env+file":
        return os.environ.get(env_var_name(service, key), "") or _file_read().get(_file_key(service, key), "")
    try:
        import keyring

        return keyring.get_password(service, key) or ""
    except Exception:
        return ""


def set_secret(service: str, key: str, value: str) -> None:
    """Store a secret; an empty value deletes it."""
    if not value:
        delete_secret(service, key)
        return
    name = backend_name()
    if name == "env":
        raise SecretBackendError(
            f"the env secret backend is read-only: set {env_var_name(service, key)} "
            "in the host's secret store instead"
        )
    if name == "env+file":
        _refuse_if_from_env(service, key)
    if name in ("file", "env+file"):
        data = _file_read()
        data[_file_key(service, key)] = value
        _file_write(data)
        return
    import keyring

    keyring.set_password(service, key, value)


def delete_secret(service: str, key: str) -> None:
    name = backend_name()
    if name == "env":
        raise SecretBackendError(
            f"the env secret backend is read-only: remove {env_var_name(service, key)} "
            "from the host's secret store instead"
        )
    if name == "env+file":
        _refuse_if_from_env(service, key)
    if name in ("file", "env+file"):
        data = _file_read()
        if data.pop(_file_key(service, key), None) is not None:
            _file_write(data)
        return
    try:
        import keyring

        keyring.delete_password(service, key)
    except Exception:
        pass


def _refuse_if_from_env(service: str, key: str) -> None:
    var = env_var_name(service, key)
    if os.environ.get(var):
        raise SecretBackendError(
            f"this secret comes from the host's secret store ({var}): change it there instead"
        )


# ── File backend ──────────────────────────────────────────────────────────────

def _file_key(service: str, key: str) -> str:
    return f"{service}\x00{key}"


def _file_path() -> Path:
    from oapw.project.profile import home

    return home() / "secrets.json"


def _file_read() -> dict[str, str]:
    path = _file_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise SecretBackendError(f"cannot read secret file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SecretBackendError(f"secret file {path} does not hold a JSON object")
    return {str(k): str(v) for k, v in data.items()}


def _file_write(data: dict[str, str]) -> None:
    path = _file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".secrets-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
