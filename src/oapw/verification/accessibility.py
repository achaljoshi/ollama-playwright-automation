"""Accessibility checker — runs axe-core via Playwright and reports violations.

Injects the axe-core JS library into the current page and runs an audit.
Returns a list of :class:`AccessibilityViolation` objects grouped by impact
level (critical, serious, moderate, minor).

No external network calls — axe-core is injected from a bundled CDN-compatible
URL or optionally from a local path.

Usage::

    checker = AccessibilityChecker()
    report = await checker.check(page)
    print(f"Critical violations: {report.critical_count}")
    for v in report.critical:
        print(f"  [{v.id}] {v.description} — {v.help_url}")
    report.assert_no_critical()   # raises AssertionError if critical > 0
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from playwright.async_api import Page

# axe-core is bundled with the package (issue #16): the checker must work
# offline and under a page CSP of script-src 'self', so no CDN is contacted.
# Version pinned: axe-core 4.9.1 (MPL-2.0, (c) Deque Systems).
_AXE_BUNDLED = Path(__file__).parent / "assets" / "axe.min.js"
_AXE_CDN = "https://cdnjs.cloudflare.com/ajax/libs/axe-core/4.9.1/axe.min.js"

# WCAG levels actually audited (issue #16): 2.0 A/AA + 2.1 A/AA + 2.2 AA.
DEFAULT_TAGS = ("wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa")


def _run_axe_js(tags: tuple[str, ...]) -> str:
    import json as _json
    template = """
async () => {
    const result = await axe.run(document, {
        runOnly: { type: 'tag', values: __TAGS__ }
    });
    return JSON.stringify({violations: result.violations, incomplete: result.incomplete});
}
"""
    return template.replace("__TAGS__", _json.dumps(list(tags)))

ImpactLevel = Literal["critical", "serious", "moderate", "minor"]


@dataclass
class AccessibilityViolation:
    """A single axe-core violation."""

    id: str
    impact: ImpactLevel
    description: str
    help_url: str
    nodes_affected: int
    tags: list[str] = field(default_factory=list)
    target_selectors: list[str] = field(default_factory=list)

    @classmethod
    def from_axe(cls, data: dict[str, Any]) -> AccessibilityViolation:
        nodes = data.get("nodes", [])
        selectors = []
        for node in nodes[:5]:  # cap at first 5 nodes
            for t in node.get("target", []):
                if isinstance(t, str):
                    selectors.append(t)
        return cls(
            id=data.get("id", ""),
            impact=data.get("impact", "minor"),
            description=data.get("description", ""),
            help_url=data.get("helpUrl", ""),
            nodes_affected=len(nodes),
            tags=data.get("tags", []),
            target_selectors=selectors,
        )


@dataclass
class AccessibilityReport:
    """Aggregated accessibility audit results for a page."""

    url: str
    violations: list[AccessibilityViolation]
    # Checks axe could not complete (e.g. contrast on a background image):
    # surfaced, never silently dropped (issue #16). Callers treat a non-empty
    # incomplete list as unverified for those rules.
    incomplete: list[AccessibilityViolation] = field(default_factory=list)

    def wcag_failures(self, tags: tuple[str, ...] = DEFAULT_TAGS) -> list[AccessibilityViolation]:
        """Violations carrying any of the audited WCAG level tags — the
        pass/fail basis (issue #16), independent of axe impact labels."""
        wanted = {t.lower() for t in tags}
        return [v for v in self.violations if wanted & {t.lower() for t in v.tags}]

    def assert_no_wcag_failures(self, tags: tuple[str, ...] = DEFAULT_TAGS) -> None:
        failures = self.wcag_failures(tags)
        if failures:
            names = ", ".join(f"{v.id} ({v.impact})" for v in failures[:5])
            raise AssertionError(f"{len(failures)} WCAG violations on {self.url}: {names}")

    @property
    def critical(self) -> list[AccessibilityViolation]:
        return [v for v in self.violations if v.impact == "critical"]

    @property
    def serious(self) -> list[AccessibilityViolation]:
        return [v for v in self.violations if v.impact == "serious"]

    @property
    def moderate(self) -> list[AccessibilityViolation]:
        return [v for v in self.violations if v.impact == "moderate"]

    @property
    def minor(self) -> list[AccessibilityViolation]:
        return [v for v in self.violations if v.impact == "minor"]

    @property
    def critical_count(self) -> int:
        return len(self.critical)

    @property
    def total_count(self) -> int:
        return len(self.violations)

    def assert_no_critical(self) -> None:
        """Raise :class:`AssertionError` if there are critical violations."""
        if self.critical:
            ids = ", ".join(v.id for v in self.critical)
            raise AssertionError(
                f"{self.critical_count} critical accessibility violation(s) on {self.url}: {ids}"
            )

    def assert_no_serious(self) -> None:
        """Raise :class:`AssertionError` if there are serious+ violations."""
        bad = self.critical + self.serious
        if bad:
            ids = ", ".join(v.id for v in bad)
            raise AssertionError(
                f"{len(bad)} critical/serious accessibility violation(s) on {self.url}: {ids}"
            )

    def summary(self) -> str:
        parts = []
        for level, items in [
            ("critical", self.critical),
            ("serious", self.serious),
            ("moderate", self.moderate),
            ("minor", self.minor),
        ]:
            if items:
                parts.append(f"{len(items)} {level}")
        return f"{self.url}: " + (", ".join(parts) if parts else "no violations")


class AccessibilityChecker:
    """Runs axe-core on a Playwright page and returns an :class:`AccessibilityReport`.

    Parameters
    ----------
    axe_url:
        CDN or local path for the axe-core JS bundle.
    timeout_ms:
        Maximum time to wait for axe-core to run (default: 30s).
    """

    def __init__(
        self,
        axe_url: str = "",
        timeout_ms: int = 30_000,
        tags: tuple[str, ...] = DEFAULT_TAGS,
    ) -> None:
        self._axe_url = axe_url
        self._timeout_ms = timeout_ms
        self._tags = tags

    async def check(self, page: Page) -> AccessibilityReport:
        """Run an accessibility audit on *page* and return the results.

        axe-core comes from the bundled copy by default (no network, works
        under script-src 'self'); ``axe_url`` overrides it for tests. If the
        page already has axe loaded, the injection is skipped.
        """
        import json

        url = page.url

        already_loaded = await page.evaluate("typeof axe !== 'undefined'")
        if not already_loaded:
            if self._axe_url.startswith("http"):
                await page.add_script_tag(url=self._axe_url)
            elif self._axe_url:
                await page.add_script_tag(path=self._axe_url)
            else:
                await page.add_script_tag(content=_AXE_BUNDLED.read_text(encoding="utf-8"))
            await page.wait_for_function("typeof axe !== 'undefined'", timeout=self._timeout_ms)

        raw_json: str = await asyncio.wait_for(
            page.evaluate(_run_axe_js(self._tags)), timeout=self._timeout_ms / 1000)
        data = json.loads(raw_json)
        if isinstance(data, list):   # older payload shape
            data = {"violations": data, "incomplete": []}
        violations = [AccessibilityViolation.from_axe(v) for v in data.get("violations", [])]
        incomplete = [AccessibilityViolation.from_axe(v) for v in data.get("incomplete", [])]
        return AccessibilityReport(url=url, violations=violations, incomplete=incomplete)
