"""Agent registry: agent type name -> QaAgent class.

Agents register themselves with ``@register``. Built-in agents never replace a class that is
already registered under the same name, so a project can plug in its own agent (or a test its fake)
for any type; ``load_builtin()`` imports the shipped agents and restores any that were unregistered.
"""

from __future__ import annotations

import importlib

from oapw.team.agents.base import QaAgent

_REGISTRY: dict[str, type[QaAgent]] = {}
_BUILTIN: dict[str, type[QaAgent]] = {}
_PACKAGE = __name__ + "."

BUILTIN_MODULES: tuple[str, ...] = (
    "orchestrator", "test_designer", "smoke", "functional", "api", "reviewer",
    "curator", "bug_reporter", "exploratory", "quality", "cross_browser", "auditor", "access",
    "testdata", "data_access", "contract", "responsive",
    "automation", "story_reviewer", "bug_retester", "server_logs", "coverage", "email_check", "localization",
    "tms_sync", "load",
)


def register(cls: type[QaAgent]) -> type[QaAgent]:
    if not getattr(cls, "name", ""):
        raise ValueError(f"{cls.__name__} has no name")
    if cls.__module__.startswith(_PACKAGE):
        _BUILTIN[cls.name] = cls
        _REGISTRY.setdefault(cls.name, cls)
    else:
        _REGISTRY[cls.name] = cls
    return cls


def get(name: str) -> type[QaAgent] | None:
    return _REGISTRY.get(name)


def names() -> list[str]:
    return sorted(_REGISTRY)


def unregister(name: str) -> None:
    _REGISTRY.pop(name, None)


def load_builtin() -> None:
    for mod in BUILTIN_MODULES:
        importlib.import_module(_PACKAGE + mod)
    for name, cls in _BUILTIN.items():
        _REGISTRY.setdefault(name, cls)
