"""The one model provider the whole team uses, its settings, and its secret.

Settings live app-wide in $OAPW_HOME/settings.json (never per project):

    "provider": "anthropic",
    "providers": {"anthropic": {"models": {"strong": "...", "fast": "...", "code": "..."}},
                  "bedrock": {"region": "us-east-1", "profile": "", "models": {...}}, ...}

Secrets (API keys, tokens) go to the OS keyring only, service ``oapw:llm``, one entry per provider. They
are never written to settings.json, never returned by the web API, never logged.

``provider = "ollama"`` keeps the local behaviour (models in $OAPW_HOME settings "models"). Any other
provider means Ollama is not started, checked or called for chat.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

from oapw.llm.base import Capability, Provider, ProviderError

KEYRING_SERVICE = "oapw:llm"
TIERS = ("strong", "fast", "code")


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    default: str = ""
    hint: str = ""


@dataclass(frozen=True)
class ProviderInfo:
    name: str
    label: str
    fields: tuple[Field, ...]
    secret: str               # what the secret is called on the page ("" = none: credentials come from elsewhere)
    models: dict[str, str]    # default model per tier ("" = the owner names it: deployment names)
    capability: Capability
    models_hint: str = ""
    env_secret: str = ""      # environment variable that may hold the secret instead of the keyring


CLOUD = Capability(context_chars=150_000, tools=True, parallel=True, local=False)
LOCAL = Capability(context_chars=10_000, tools=False, parallel=False, local=True)

PROVIDERS: dict[str, ProviderInfo] = {p.name: p for p in (
    ProviderInfo("ollama", "Ollama (models on this machine)", (), "", {}, LOCAL,
                 "Models you downloaded on this page."),
    ProviderInfo("anthropic", "Claude (Anthropic API)", (), "API key",
                 {"strong": "claude-opus-5-5", "fast": "claude-haiku-5-5", "code": "claude-opus-5-5"}, CLOUD,
                 "Claude model ids, e.g. claude-opus-5-5, claude-sonnet-5-5, claude-haiku-5-5.",
                 env_secret="ANTHROPIC_API_KEY"),
    ProviderInfo("bedrock", "Claude on AWS Bedrock",
                 (Field("region", "AWS region", "us-east-1"),
                  Field("profile", "AWS profile", "", "blank = your default AWS credentials"),
                  Field("fallback_model", "Fallback model", "", "used when the model declines; blank = none")),
                 "", {"strong": "anthropic.claude-opus-5-5", "fast": "anthropic.claude-haiku-5-5",
                      "code": "anthropic.claude-opus-5-5"}, CLOUD,
                 "Bedrock model ids, e.g. anthropic.claude-opus-5-5."),
    ProviderInfo("foundry", "Claude on Microsoft Foundry",
                 (Field("resource", "Foundry resource name", "", "the <resource> in https://<resource>.services.ai.azure.com"),
                  Field("fallback_model", "Fallback deployment", "", "used when the model declines; blank = none")),
                 "API key", {"strong": "claude-opus-5-5", "fast": "claude-haiku-5-5", "code": "claude-opus-5-5"},
                 CLOUD, "Your Foundry deployment names."),
    ProviderInfo("azure_openai", "Azure OpenAI",
                 (Field("endpoint", "Endpoint", "", "https://<resource>.openai.azure.com"),
                  Field("api_version", "API version", "", "blank = the v1 API")),
                 "API key", {"strong": "", "fast": "", "code": ""}, CLOUD,
                 "Your Azure OpenAI deployment names."),
    ProviderInfo("github_models", "GitHub Models",
                 (Field("endpoint", "Endpoint", "https://models.github.ai/inference"),),
                 "GitHub token", {"strong": "", "fast": "", "code": ""}, CLOUD,
                 "Model ids from the GitHub Models catalog (publisher/model).", env_secret="GITHUB_TOKEN"),
)}


# ── Settings ──────────────────────────────────────────────────────────────────

def _settings() -> dict[str, Any]:
    from oapw.project import home
    try:
        return json.loads((home() / "settings.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def current() -> str:
    """The provider the team uses (OAPW_PROVIDER overrides, for tests and scripts)."""
    name = os.environ.get("OAPW_PROVIDER", "").strip() or str(_settings().get("provider") or "ollama")
    return name if name in PROVIDERS else "ollama"


def is_local() -> bool:
    return current() == "ollama"


def provider_settings(name: str | None = None) -> dict[str, Any]:
    """Non-secret settings of a provider, defaults filled in."""
    name = name or current()
    info = PROVIDERS[name]
    saved = (_settings().get("providers") or {}).get(name) or {}
    out: dict[str, Any] = {f.key: str(saved.get(f.key) or f.default) for f in info.fields}
    models = saved.get("models") or {}
    out["models"] = {t: str(models.get(t) or info.models.get(t, "")) for t in TIERS}
    return out


def tier_models_for(name: str) -> dict[str, str]:
    return dict(provider_settings(name)["models"])


def clean(name: str, values: dict[str, Any]) -> dict[str, Any]:
    """Validate a provider's settings from the web page (secrets are not accepted here)."""
    if name not in PROVIDERS:
        raise ValueError(f"unknown provider '{name}'")
    info = PROVIDERS[name]
    out: dict[str, Any] = {}
    for f in info.fields:
        if f.key in values:
            v = str(values[f.key] or "").strip()
            if len(v) > 300 or any(c in v for c in "\n\r\t"):
                raise ValueError(f"{f.label}: one line, at most 300 characters")
            out[f.key] = v
    models = values.get("models")
    if models is not None:
        if not isinstance(models, dict) or set(models) - set(TIERS) or not all(isinstance(v, str) for v in models.values()):
            raise ValueError(f"models: a model name for each of {', '.join(TIERS)}")
        out["models"] = {k: v.strip() for k, v in models.items() if v.strip()}
    return out


# ── Secrets ───────────────────────────────────────────────────────────────────

def has_secret(name: str) -> bool:
    return bool(secret(name))


def secret(name: str) -> str:
    info = PROVIDERS.get(name)
    if not info or not info.secret:
        return ""
    try:
        import keyring
        value = keyring.get_password(KEYRING_SERVICE, name) or ""
    except Exception:
        value = ""
    return value or (os.environ.get(info.env_secret, "") if info.env_secret else "")


def set_secret(name: str, value: str) -> None:
    info = PROVIDERS.get(name)
    if not info or not info.secret:
        raise ValueError(f"{name} has no secret to store")
    import keyring
    value = (value or "").strip()
    if value:
        keyring.set_password(KEYRING_SERVICE, name, value)
    else:
        try:
            keyring.delete_password(KEYRING_SERVICE, name)
        except Exception:
            pass


# ── Providers ─────────────────────────────────────────────────────────────────

_CACHE: dict[str, Provider] = {}


def get(name: str | None = None) -> Provider:
    """The provider object (built once per settings change; ``reset()`` after a change)."""
    name = name or current()
    if name not in _CACHE:
        _CACHE[name] = _build(name)
    return _CACHE[name]


def reset() -> None:
    _CACHE.clear()


def _build(name: str) -> Provider:
    s = provider_settings(name)
    if name == "ollama":
        from oapw.llm.ollama import OllamaProvider
        return OllamaProvider()
    if name in ("anthropic", "bedrock", "foundry"):
        from oapw.llm.anthropic import AnthropicProvider
        return AnthropicProvider(name, PROVIDERS[name].label, s, secret(name))
    if name in ("azure_openai", "github_models"):
        from oapw.llm.openai_compat import OpenAICompatProvider
        return OpenAICompatProvider(name, PROVIDERS[name].label, s, secret(name))
    raise ProviderError(f"unknown provider '{name}'")


def capability(name: str | None = None) -> Capability:
    return PROVIDERS[name or current()].capability


def overview() -> dict[str, Any]:
    """What the System page shows: every provider, its settings, whether its secret is saved (never the value)."""
    now = current()
    return {
        "current": now,
        "providers": [{
            "name": p.name, "label": p.label, "secret": p.secret, "has_secret": has_secret(p.name),
            "fields": [{"key": f.key, "label": f.label, "hint": f.hint} for f in p.fields],
            "settings": provider_settings(p.name), "models_hint": p.models_hint, "local": p.capability.local,
        } for p in PROVIDERS.values()],
    }
