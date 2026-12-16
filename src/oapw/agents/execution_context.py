"""ExecutionContext — scratchpad for values extracted during a goal run.

Steps can store extracted values here and reference them in later steps
using the ``{{extracted.key}}`` token syntax in target/value fields.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class ExecutionContext:
    """Shared state passed through all steps of a single goal execution."""

    goal: str
    env: str = ""
    base_url: str = ""
    extracted: dict[str, Any] = field(default_factory=dict)
    screenshots: list[Path] = field(default_factory=list)

    def store(self, key: str, value: Any) -> None:
        """Store an extracted value under *key* for use by later steps."""
        self.extracted[key] = value

    def resolve(self, text: str) -> str:
        """Replace ``{{extracted.key}}`` tokens in *text* with stored values."""
        if not text or "{{extracted." not in text:
            return text

        def _replace(m: re.Match) -> str:
            k = m.group(1)
            return str(self.extracted.get(k, m.group(0)))

        return re.sub(r"\{\{extracted\.([^}]+)\}\}", _replace, text)

    def add_screenshot(self, path: Path) -> None:
        self.screenshots.append(path)
