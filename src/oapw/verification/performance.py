"""Performance capture — collects Web Vitals and navigation timing from a Playwright page.

Uses the browser's built-in Performance API (``window.performance``) to collect:
- Navigation timing (TTFB, DOM interactive, DOM complete, load event)
- Web Vitals via PerformanceObserver (LCP, FID/FCP, CLS) where available
- Resource timing summary (JS/CSS/Image sizes and counts)

No external services required — all data comes from the page itself.

Usage::

    perf = PerformanceCapture()
    metrics = await perf.capture(page)
    print(f"TTFB: {metrics.ttfb_ms:.0f}ms")
    print(f"LCP:  {metrics.lcp_ms:.0f}ms")
    metrics.assert_lcp_under(2500)   # raises AssertionError if too slow
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.async_api import Page

_PERF_JS = """
() => {
    const nav = performance.getEntriesByType('navigation')[0] || {};
    const paint = {};
    for (const e of performance.getEntriesByType('paint')) {
        paint[e.name] = e.startTime;
    }

    // Resources: count and total sizes by type
    const resources = {js: {count:0, bytes:0}, css: {count:0, bytes:0}, img: {count:0, bytes:0}, other: {count:0, bytes:0}};
    for (const r of performance.getEntriesByType('resource')) {
        let kind = 'other';
        if (r.initiatorType === 'script') kind = 'js';
        else if (r.initiatorType === 'css' || r.name.includes('.css')) kind = 'css';
        else if (r.initiatorType === 'img' || /\\.(png|jpg|jpeg|gif|svg|webp)/.test(r.name)) kind = 'img';
        resources[kind].count++;
        resources[kind].bytes += r.transferSize || 0;
    }

    return {
        // Standard TTFB: fetchStart (time origin) → responseStart, so DNS,
        // connect, TLS, redirects and queueing are included (issue #16).
        ttfb_ms: nav.responseStart || 0,
        dom_interactive_ms: nav.domInteractive || 0,
        dom_complete_ms: nav.domComplete || 0,
        load_event_ms: nav.loadEventEnd || 0,
        fcp_ms: paint['first-contentful-paint'] || 0,
        resources: resources,
    };
}
"""


@dataclass
class ResourceSummary:
    """Byte and count breakdown for a resource type."""
    count: int = 0
    bytes: int = 0

    @property
    def kb(self) -> float:
        return self.bytes / 1024


@dataclass
class PerformanceMetrics:
    """Performance timing data captured from a page."""

    url: str
    ttfb_ms: float = 0.0
    dom_interactive_ms: float = 0.0
    dom_complete_ms: float = 0.0
    load_event_ms: float = 0.0
    fcp_ms: float = 0.0
    # None means NOT MEASURED (issue #16) — distinct from a genuine 0 and
    # never treated as "within budget" by the assert helpers.
    lcp_ms: float | None = None
    cls_score: float | None = None  # Cumulative Layout Shift
    js: ResourceSummary = field(default_factory=ResourceSummary)
    css: ResourceSummary = field(default_factory=ResourceSummary)
    img: ResourceSummary = field(default_factory=ResourceSummary)
    other: ResourceSummary = field(default_factory=ResourceSummary)

    def assert_ttfb_under(self, threshold_ms: float) -> None:
        if self.ttfb_ms > threshold_ms:
            raise AssertionError(
                f"TTFB {self.ttfb_ms:.0f}ms exceeds threshold {threshold_ms:.0f}ms on {self.url}"
            )

    def assert_lcp_under(self, threshold_ms: float) -> None:
        if self.lcp_ms is None:
            raise AssertionError(f"unverified: LCP was not measured on {self.url}")
        if self.lcp_ms > threshold_ms:
            raise AssertionError(
                f"LCP {self.lcp_ms:.0f}ms exceeds threshold {threshold_ms:.0f}ms on {self.url}"
            )

    def assert_cls_under(self, threshold: float) -> None:
        if self.cls_score is None:
            raise AssertionError(f"unverified: CLS was not measured on {self.url}")
        if self.cls_score > threshold:
            raise AssertionError(
                f"CLS {self.cls_score:.3f} exceeds threshold {threshold:.3f} on {self.url}"
            )

    def assert_fcp_under(self, threshold_ms: float) -> None:
        if self.fcp_ms > 0 and self.fcp_ms > threshold_ms:
            raise AssertionError(
                f"FCP {self.fcp_ms:.0f}ms exceeds threshold {threshold_ms:.0f}ms on {self.url}"
            )

    def summary(self) -> str:
        parts = [
            f"TTFB={self.ttfb_ms:.0f}ms",
            f"FCP={self.fcp_ms:.0f}ms",
            f"LCP={self.lcp_ms:.0f}ms" if self.lcp_ms is not None else "LCP=n/a",
            f"DOM={self.dom_complete_ms:.0f}ms",
            f"JS={self.js.kb:.0f}KB",
            f"CSS={self.css.kb:.0f}KB",
            f"IMG={self.img.kb:.0f}KB",
        ]
        return f"{self.url}: " + "  ".join(parts)


class PerformanceCapture:
    """Captures Web Vitals and navigation timing from a Playwright page.

    Parameters
    ----------
    observe_lcp:
        Whether to install a PerformanceObserver for LCP. Adds a small delay
        (``lcp_wait_ms``) to wait for the LCP entry.
    lcp_wait_ms:
        How long to wait for an LCP event after the page loads (default 2s).
    """

    def __init__(
        self,
        observe_lcp: bool = True,
        lcp_wait_ms: int = 2000,
    ) -> None:
        self._observe_lcp = observe_lcp
        self._lcp_wait_ms = lcp_wait_ms

    async def capture(self, page: Page) -> PerformanceMetrics:
        """Capture performance metrics from *page*.

        The page must already be navigated to the target URL.
        """
        raw = await page.evaluate(_PERF_JS)
        resources = raw.get("resources", {})

        metrics = PerformanceMetrics(
            url=page.url,
            ttfb_ms=raw.get("ttfb_ms", 0.0),
            dom_interactive_ms=raw.get("dom_interactive_ms", 0.0),
            dom_complete_ms=raw.get("dom_complete_ms", 0.0),
            load_event_ms=raw.get("load_event_ms", 0.0),
            fcp_ms=raw.get("fcp_ms", 0.0),
            js=ResourceSummary(**resources.get("js", {})),
            css=ResourceSummary(**resources.get("css", {})),
            img=ResourceSummary(**resources.get("img", {})),
            other=ResourceSummary(**resources.get("other", {})),
        )

        if self._observe_lcp:
            metrics.lcp_ms = await self._measure_lcp(page)
        metrics.cls_score = await self._measure_cls(page)

        return metrics

    async def capture_median(self, page: Page, loads: int = 3) -> PerformanceMetrics:
        """Median of ``loads`` captures (issue #16): a single load is too
        noisy to budget against. Reloads between captures; the returned
        metrics carry the median of every numeric field."""
        import statistics
        runs = [await self.capture(page)]
        for _ in range(max(1, loads) - 1):
            await page.reload()
            runs.append(await self.capture(page))
        base = runs[-1]

        def med(attr: str) -> float:
            return float(statistics.median(getattr(r, attr) for r in runs))

        base.ttfb_ms, base.dom_interactive_ms = med("ttfb_ms"), med("dom_interactive_ms")
        base.dom_complete_ms, base.load_event_ms, base.fcp_ms = (
            med("dom_complete_ms"), med("load_event_ms"), med("fcp_ms"))
        lcps = [r.lcp_ms for r in runs if r.lcp_ms is not None]
        base.lcp_ms = float(statistics.median(lcps)) if lcps else None
        clss = [r.cls_score for r in runs if r.cls_score is not None]
        base.cls_score = float(statistics.median(clss)) if clss else None
        return base

    async def _measure_cls(self, page: Page) -> float | None:
        """CLS from buffered layout-shift entries (no observer pre-install
        needed); None when the browser exposes no layout-shift entries."""
        _cls_js = """
        () => new Promise((resolve) => {
            let cls = 0; let seen = false;
            const obs = new PerformanceObserver((list) => {
                for (const e of list.getEntries()) {
                    seen = true;
                    if (!e.hadRecentInput) cls += e.value;
                }
            });
            try { obs.observe({ type: 'layout-shift', buffered: true }); }
            catch (e) { resolve(null); return; }
            setTimeout(() => { obs.disconnect(); resolve(seen ? cls : null); }, 300);
        })
        """
        try:
            value = await asyncio.wait_for(page.evaluate(_cls_js), timeout=5)
            return None if value is None else float(value)
        except Exception:
            return None

    async def _measure_lcp(self, page: Page) -> float | None:
        """Install a PerformanceObserver and wait for LCP entry."""
        _lcp_js = """
        new Promise((resolve) => {
            let lcp = 0;
            const obs = new PerformanceObserver((list) => {
                const entries = list.getEntries();
                if (entries.length) {
                    lcp = entries[entries.length - 1].startTime;
                }
            });
            try {
                obs.observe({ type: 'largest-contentful-paint', buffered: true });
            } catch(e) {}
            setTimeout(() => { obs.disconnect(); resolve(lcp); }, %d);
        })
        """ % self._lcp_wait_ms

        try:
            lcp = await asyncio.wait_for(page.evaluate(_lcp_js), timeout=(self._lcp_wait_ms + 5000) / 1000)
            # No LCP entry observed → unmeasured (None), not a 0ms pass.
            return float(lcp) if lcp else None
        except Exception:
            return None
