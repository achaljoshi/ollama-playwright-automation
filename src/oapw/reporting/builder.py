"""ReportBuilder — writes JSON, HTML, and JUnit XML after a goal run."""

from __future__ import annotations

import base64
import html
import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from oapw.core.config import get_config


@dataclass
class StepReport:
    action: str
    description: str
    passed: bool
    duration_ms: float = 0.0
    error: str = ""
    screenshot: str = ""          # relative path inside report dir
    kb_context_used: bool = False


@dataclass
class RunReport:
    goal: str
    env: str
    url: str
    mode: str                     # "step" | "script"
    status: str                   # "passed" | "failed"
    duration_seconds: float
    steps: list[StepReport] = field(default_factory=list)
    script_path: str = ""
    assertions_passed: int = 0
    assertions_failed: int = 0
    kb_docs_retrieved: int = 0


class ReportBuilder:
    """Builds a per-run report directory with JSON + HTML + optional JUnit XML."""

    def __init__(self, report_dir: Path | None = None) -> None:
        cfg = get_config()
        self._base = report_dir or (cfg.data_dir / "reports")

    def build(
        self,
        report: RunReport,
        junit: bool = False,
    ) -> Path:
        """Write report files and return the report directory path."""
        slug = re.sub(r"[^a-zA-Z0-9]", "_", report.goal)[:50]
        ts = int(time.time())
        out = self._base / f"{slug}_{ts}"
        out.mkdir(parents=True, exist_ok=True)
        (out / "screenshots").mkdir(exist_ok=True)

        # JSON
        (out / "report.json").write_text(
            json.dumps(asdict(report), indent=2, default=str),
            encoding="utf-8",
        )

        # HTML
        (out / "report.html").write_text(
            _render_html(report, out),
            encoding="utf-8",
        )

        # JUnit XML
        if junit:
            (out / "junit.xml").write_text(
                _render_junit(report),
                encoding="utf-8",
            )

        return out

    def copy_screenshot(self, src: Path, report_dir: Path) -> str:
        """Copy screenshot into the report and return a relative path."""
        if not src or not src.exists():
            return ""
        dest = report_dir / "screenshots" / src.name
        dest.write_bytes(src.read_bytes())
        return f"screenshots/{src.name}"


# ── HTML renderer ─────────────────────────────────────────────────────────────

def _render_html(report: RunReport, report_dir: Path) -> str:
    status_color = "#22c55e" if report.status == "passed" else "#ef4444"
    rows = ""
    for s in report.steps:
        icon = "✓" if s.passed else "✗"
        color = "#22c55e" if s.passed else "#ef4444"
        img = ""
        if s.screenshot:
            img_path = report_dir / s.screenshot
            if img_path.exists():
                b64 = base64.b64encode(img_path.read_bytes()).decode()
                img = (f'<img src="data:image/png;base64,{b64}" '
                       f'style="max-width:300px;border:1px solid #ddd;border-radius:4px;margin-top:6px;">')
        error_row = f'<div style="color:#ef4444;font-size:12px;margin-top:4px">{html.escape(s.error)}</div>' if s.error else ""
        rows += f"""
        <tr>
          <td style="color:{color};font-weight:bold;padding:8px 12px">{icon}</td>
          <td style="padding:8px 12px">{html.escape(s.action)}</td>
          <td style="padding:8px 12px">{html.escape(s.description)}{error_row}{img}</td>
          <td style="padding:8px 12px;text-align:right">{s.duration_ms:.0f} ms</td>
        </tr>"""

    # Issue #29: report fields are model/app-controlled text — escape them
    # (stored XSS in shared report files), and only allow http(s) hrefs.
    url = report.url or ""
    url_href = url if url.startswith(("http://", "https://")) else "#"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>oapw Report — {html.escape(report.goal[:60])}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; background: #f9fafb; margin: 0; padding: 24px; }}
    .card {{ background: #fff; border-radius: 8px; box-shadow: 0 1px 3px rgba(0,0,0,.1); padding: 24px; margin-bottom: 20px; }}
    h1 {{ font-size: 20px; margin: 0 0 8px; }}
    .badge {{ display: inline-block; padding: 3px 10px; border-radius: 9999px; font-size: 13px; font-weight: 600; color: #fff; background: {status_color}; }}
    table {{ width: 100%; border-collapse: collapse; }}
    th {{ text-align: left; padding: 8px 12px; background: #f3f4f6; font-size: 13px; }}
    tr:nth-child(even) {{ background: #f9fafb; }}
    .meta {{ color: #6b7280; font-size: 13px; margin-top: 8px; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{html.escape(report.goal)}</h1>
    <span class="badge">{html.escape(report.status.upper())}</span>
    <div class="meta">
      Env: {html.escape(report.env or "—")} &nbsp;|&nbsp;
      URL: <a href="{html.escape(url_href, quote=True)}">{html.escape(url)}</a> &nbsp;|&nbsp;
      Mode: {html.escape(report.mode)} &nbsp;|&nbsp;
      Duration: {report.duration_seconds:.1f}s &nbsp;|&nbsp;
      Assertions: {report.assertions_passed} passed / {report.assertions_failed} failed
    </div>
  </div>
  <div class="card">
    <table>
      <thead><tr><th></th><th>Action</th><th>Description</th><th>Duration</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>
</body>
</html>"""


# ── JUnit XML renderer ────────────────────────────────────────────────────────

def _render_junit(report: RunReport) -> str:
    total = len(report.steps)
    failures = sum(1 for s in report.steps if not s.passed)
    time_s = report.duration_seconds

    cases = ""
    for s in report.steps:
        name = f"{s.action}: {s.description}"[:120]
        t = s.duration_ms / 1000
        if s.passed:
            cases += f'    <testcase name="{_xml_esc(name)}" time="{t:.3f}"/>\n'
        else:
            cases += (f'    <testcase name="{_xml_esc(name)}" time="{t:.3f}">\n'
                      f'      <failure message="{_xml_esc(s.error)}">{_xml_esc(s.error)}</failure>\n'
                      f'    </testcase>\n')

    return (f'<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<testsuite name="{_xml_esc(report.goal[:100])}" '
            f'tests="{total}" failures="{failures}" time="{time_s:.3f}">\n'
            f'{cases}</testsuite>\n')


def _xml_esc(text: str) -> str:
    return (text
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;"))
