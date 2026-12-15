"""Playwright trace and video for browser work items — a step-by-step replay developers can open.

Every browser item records a trace (DOM snapshots, network, console, screenshots per action) and a
video while it runs. By default both are kept only when the item does not pass (``on_failure``), so
disk use stays small; the System page can switch each to ``always`` or ``off``.

Files, next to the item's evidence:

    trace.zip          open in the built-in trace viewer (/trace/index.html?trace=…)
    video/*.webm       plays in the browser
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext

MODES = ("on_failure", "always", "off")
VIDEO_SIZE = {"width": 960, "height": 540}      # small: an 8 GB machine also runs the model


def _settings() -> dict[str, Any]:
    from oapw.project import home
    path = home() / "settings.json"
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return {}


def mode(kind: str) -> str:
    value = _settings().get(kind, "on_failure")
    return value if value in MODES else "on_failure"


def context_options(evidence_dir: Path) -> dict[str, Any]:
    """Extra ``browser.new_context`` options: a video folder when video is on."""
    if mode("video") == "off":
        return {}
    return {"record_video_dir": str(evidence_dir / "video"), "record_video_size": VIDEO_SIZE}


async def start(context: "BrowserContext") -> bool:
    if mode("trace") == "off":
        return False
    try:
        await context.tracing.start(screenshots=True, snapshots=True, sources=False)
        return True
    except Exception:
        return False


async def stop(context: "BrowserContext", evidence_dir: Path, started: bool) -> None:
    if not started:
        return
    try:
        await context.tracing.stop(path=str(evidence_dir / "trace.zip"))
    except Exception:
        pass


def files(evidence_dir: str | Path | None) -> dict[str, Path]:
    """The recordings an item has: {'trace': path, 'video': path}."""
    if not evidence_dir:
        return {}
    d = Path(evidence_dir)
    out: dict[str, Path] = {}
    if (d / "trace.zip").is_file():
        out["trace"] = d / "trace.zip"
    videos = sorted((d / "video").glob("*.webm")) if (d / "video").is_dir() else []
    videos = [v for v in videos if v.stat().st_size > 0]
    if videos:
        out["video"] = videos[-1]
    return out


def prune(evidence_dir: str | Path | None, verdict: str) -> None:
    """Drop recordings of a passed item unless the owner keeps them always."""
    if not evidence_dir or verdict != "passed":
        return
    d = Path(evidence_dir)
    if mode("trace") == "on_failure":
        (d / "trace.zip").unlink(missing_ok=True)
    if mode("video") == "on_failure":
        shutil.rmtree(d / "video", ignore_errors=True)
