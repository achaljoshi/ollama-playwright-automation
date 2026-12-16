"""Responsive — the key pages on a phone and a tablet.

Each device is emulated in Chromium with its real screen size, pixel ratio, touch and user agent
(Playwright's device list), signed in like a real user. Checks, all by code:

  * the page loads and has a mobile viewport (``<meta name="viewport">``);
  * nothing is wider than the screen (no sideways scrolling);
  * tap targets are at least 24×24 CSS px (WCAG 2.2, 2.5.8) — a few small ones are tolerated;
  * body text is at least 12 px;
  * no script errors.

A screenshot per page and device is kept as evidence.
"""

from __future__ import annotations

from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import page_urls, sign_in_if_possible

DEVICES = ("iPhone 13", "Pixel 7", "iPad Mini")
SMALL_TARGETS_ALLOWED = 3

_LAYOUT_JS = """() => {
  const vw = document.documentElement.clientWidth || window.innerWidth;
  const wide = [];
  for (const el of document.querySelectorAll('body *')) {
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.right > vw + 2 && getComputedStyle(el).position !== 'fixed') {
      wide.push((el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') + (el.className && typeof el.className === 'string' ? '.' + el.className.trim().split(/\\s+/)[0] : '')).slice(0, 60));
      if (wide.length >= 5) break;
    }
  }
  const small = [];
  for (const el of document.querySelectorAll('a[href], button, input:not([type=hidden]), select, textarea, [role=button], [role=link]')) {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    if (!r.width || !r.height || s.visibility === 'hidden' || s.display === 'none') continue;
    if (r.width < 24 || r.height < 24) small.push(((el.innerText || el.getAttribute('aria-label') || el.tagName).trim().slice(0, 30)) + ` (${Math.round(r.width)}×${Math.round(r.height)})`);
  }
  let tiny = 0;
  for (const el of document.querySelectorAll('p, li, td, span, a, label')) {
    if (!el.innerText || !el.innerText.trim()) continue;
    const fs = parseFloat(getComputedStyle(el).fontSize);
    if (fs && fs < 12) tiny++;
  }
  return { vw, scrollWidth: document.documentElement.scrollWidth, wide, small: small.slice(0, 12), smallCount: small.length,
           tiny, viewportMeta: !!document.querySelector('meta[name=viewport]') };
}"""


@register
class Responsive(QaAgent):
    name = "responsive"
    description = "Key pages on phone and tablet: no sideways scrolling, tap targets, text size, script errors"
    needs_browser = True

    async def run(self, ctx: AgentContext) -> AgentResult:
        from playwright.async_api import async_playwright
        devices = ctx.item.spec.get("devices") or list(DEVICES)
        browser = ctx.browser_context.browser  # type: ignore[union-attr]
        main_context, main_page = ctx.browser_context, ctx.page
        async with async_playwright() as pw:
            catalog = pw.devices
        try:
            for name in devices:
                profile = catalog.get(name)
                if not profile:
                    ctx.evidence.note(f"unknown device '{name}'")
                    continue
                opts = {k: v for k, v in profile.items() if k != "default_browser_type"}
                context = await browser.new_context(**opts)  # type: ignore[union-attr]
                try:
                    await ctx.policy.install(context)
                    page = await context.new_page()
                    errors: list[str] = []

                    def on_error(exc: Exception, errs: list[str] = errors) -> None:
                        errs.append(str(exc)[:200])
                    page.on("pageerror", on_error)
                    ctx.browser_context, ctx.page = context, page
                    await sign_in_if_possible(ctx)
                    for label, url in page_urls(ctx):
                        await self._check(ctx, name, label, url, errors)
                finally:
                    await context.close()
        finally:
            ctx.browser_context, ctx.page = main_context, main_page
        return AgentResult(verdict=ctx.evidence.overall, summary=f"{len(page_urls(ctx))} page(s) on {', '.join(devices)}")

    async def _check(self, ctx: AgentContext, device: str, label: str, url: str, errors: list[str]) -> None:
        page = ctx.page
        errors.clear()
        try:
            resp = await page.goto(url, wait_until="load", timeout=30000)  # type: ignore[union-attr]
            try:
                await page.wait_for_load_state("networkidle", timeout=8000)  # type: ignore[union-attr]
            except Exception:
                pass
        except Exception as exc:
            ref = ctx.evidence.text(f"{device}_{label}_error", f"{url}: {type(exc).__name__}: {exc}")
            ctx.evidence.record(f"[{device}] {label} loads", "failed", [ref], f"{type(exc).__name__}: {str(exc)[:150]}",
                                method="deterministic")
            return
        status = resp.status if resp else 0
        shot = await ctx.evidence.screenshot(page, f"{device}_{label}", full_page=False)  # type: ignore[arg-type]
        if status >= 400:
            ctx.evidence.record(f"[{device}] {label} loads", "failed", [shot], f"HTTP {status}", method="deterministic")
            return
        m = await page.evaluate(_LAYOUT_JS)  # type: ignore[union-attr]
        ref = ctx.evidence.json(f"layout_{device}_{label}", m)
        refs = [shot, ref]
        fits = m["scrollWidth"] <= m["vw"] + 2
        ctx.evidence.record(f"[{device}] {label}: fits the screen (no sideways scrolling)", "passed" if fits else "failed", refs,
                            f"page is {m['scrollWidth']} px wide on a {m['vw']} px screen"
                            + (f"; too wide: {', '.join(m['wide'][:3])}" if m["wide"] else ""), method="deterministic")
        ok_targets = m["smallCount"] <= SMALL_TARGETS_ALLOWED
        ctx.evidence.record(f"[{device}] {label}: tap targets at least 24×24 px", "passed" if ok_targets else "failed", refs,
                            f"{m['smallCount']} smaller" + (f": {', '.join(m['small'][:5])}" if m["small"] else ""),
                            method="deterministic")
        ctx.evidence.record(f"[{device}] {label}: has a mobile viewport", "passed" if m["viewportMeta"] else "failed", refs,
                            "meta viewport present" if m["viewportMeta"] else "no <meta name=viewport>: the page renders zoomed out",
                            method="deterministic")
        ctx.evidence.record(f"[{device}] {label}: text is readable (≥ 12 px)", "passed" if m["tiny"] <= 5 else "failed", refs,
                            f"{m['tiny']} text element(s) under 12 px", method="deterministic")
        ctx.evidence.record(f"[{device}] {label}: no script errors", "failed" if errors else "passed", refs,
                            "; ".join(errors[:3]) or "none", method="deterministic")
