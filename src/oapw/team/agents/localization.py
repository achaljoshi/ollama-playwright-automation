"""Localization — the key pages in each of the project's languages (Setup → Locales).

Each locale gets its own browser context with that language (navigator.language and the
Accept-Language header), signed in like a user, and is compared with the default language:

  * untranslated: most of the visible text is identical to the default language;
  * raw keys and placeholders on screen: ``common.button.save``, ``{{name}}``, ``%s``, ``[missing …]``;
  * cut-off text: labels and buttons whose text does not fit (ellipsis / overflow);
  * the page declares a matching ``<html lang>``.

Works for applications that follow the browser's language. Apps that only switch language from a user
setting need a test user per language (a role per language on Users & roles).
"""

from __future__ import annotations

import re
from typing import Any

from oapw.project import current
from oapw.team.agents import register
from oapw.team.agents.base import AgentContext, AgentResult, QaAgent
from oapw.team.agents.common import page_urls, sign_in_if_possible

UNTRANSLATED_SHARE = 0.4
_RAW_KEY = re.compile(r"(?<![\w/@.])([a-z][a-z0-9]+(?:[._][a-z0-9]+){2,})(?![\w/@])|\{\{\s*\w+\s*\}\}|%[sd]\b|\[missing[^\]]*\]|MISSING_TRANSLATION",
                      re.I)
_TEXT_JS = """() => {
  const lines = (document.body.innerText || '').split('\\n').map(s => s.trim()).filter(s => /[A-Za-zÀ-ÿ]{2}/.test(s) && s.length >= 4);
  const cut = [];
  for (const el of document.querySelectorAll('button, a, label, th, td, span, p, h1, h2, h3, li')) {
    const s = getComputedStyle(el);
    if (!el.innerText || el.children.length > 2) continue;
    if ((s.textOverflow === 'ellipsis' || s.overflow === 'hidden' || s.overflowX === 'hidden') && el.scrollWidth > el.clientWidth + 1) {
      cut.push(el.innerText.trim().slice(0, 40));
      if (cut.length >= 10) break;
    }
  }
  return { lines: lines.slice(0, 400), cut, lang: document.documentElement.lang || '' };
}"""


def raw_keys(lines: list[str]) -> list[str]:
    found = []
    for line in lines:
        for m in _RAW_KEY.finditer(line):
            token = m.group(0)
            if "." in token and re.search(r"\.(com|net|org|io|js|css|png|jpg|pdf)$", token, re.I):
                continue                               # a host or a file name, not a key
            found.append(token)
    return list(dict.fromkeys(found))[:10]


def same_share(base: list[str], other: list[str]) -> float:
    if not other:
        return 0.0
    base_set = {s.lower() for s in base}
    return sum(1 for s in other if s.lower() in base_set) / len(other)


@register
class Localization(QaAgent):
    name = "localization"
    description = "Key pages in each language: untranslated text, raw keys and placeholders, cut-off labels"
    needs_browser = True

    async def _texts(self, ctx: AgentContext, locale: str | None) -> dict[str, dict]:
        browser = ctx.browser_context.browser  # type: ignore[union-attr]
        opts: dict[str, Any] = {"locale": locale, "extra_http_headers": {"Accept-Language": locale}} if locale else {}
        context = await browser.new_context(**opts)  # type: ignore[union-attr]
        saved = ctx.browser_context, ctx.page
        out: dict[str, dict] = {}
        try:
            await ctx.policy.install(context)
            ctx.browser_context, ctx.page = context, await context.new_page()
            await sign_in_if_possible(ctx)
            for label, url in page_urls(ctx):
                try:
                    await ctx.page.goto(url, wait_until="load", timeout=30000)
                    try:
                        await ctx.page.wait_for_load_state("networkidle", timeout=8000)
                    except Exception:
                        pass
                    data = await ctx.page.evaluate(_TEXT_JS)
                    if locale:
                        data["shot"] = await ctx.evidence.screenshot(ctx.page, f"{locale}_{label}")
                    out[label] = data
                except Exception as exc:
                    out[label] = {"error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        finally:
            await context.close()
            ctx.browser_context, ctx.page = saved
        return out

    async def run(self, ctx: AgentContext) -> AgentResult:
        project = current()
        locales = ctx.item.spec.get("locales") or (project.locales if project else [])
        if not locales:
            ctx.evidence.record("languages to check", "unverified", method="deterministic",
                                explanation="no locales configured (Setup → Locales, e.g. fr-FR, es-ES)")
            return AgentResult(verdict="unverified", summary="no locales configured")
        base = await self._texts(ctx, None)
        for locale in locales:
            pages = await self._texts(ctx, locale)
            for label, data in pages.items():
                if data.get("error"):
                    ref = ctx.evidence.text(f"{locale}_{label}_error", data["error"])
                    ctx.evidence.record(f"[{locale}] {label} loads", "failed", [ref], data["error"], method="deterministic")
                    continue
                ref = ctx.evidence.json(f"text_{locale}_{label}", data)
                refs = [r for r in (data.get("shot"), ref) if r]
                share = same_share(base.get(label, {}).get("lines", []), data["lines"])
                ctx.evidence.record(f"[{locale}] {label} is translated", "failed" if share > UNTRANSLATED_SHARE else "passed", refs,
                                    f"{round(share * 100)}% of the text is the same as the default language", method="deterministic")
                keys = raw_keys(data["lines"])
                ctx.evidence.record(f"[{locale}] {label} shows no raw keys or placeholders", "failed" if keys else "passed", refs,
                                    ", ".join(keys) or "none", method="deterministic")
                ctx.evidence.record(f"[{locale}] {label} has no cut-off text", "failed" if len(data["cut"]) > 2 else "passed",
                                    refs, ", ".join(data["cut"][:5]) or "none", method="deterministic")
                lang_ok = not data["lang"] or data["lang"].lower().split("-")[0] == locale.lower().split("-")[0]
                ctx.evidence.record(f"[{locale}] {label} declares its language", "passed" if lang_ok else "failed", refs,
                                    f'<html lang="{data["lang"] or "—"}">', method="deterministic")
        return AgentResult(verdict=ctx.evidence.overall, summary=f"{len(page_urls(ctx))} page(s) in {', '.join(locales)}")
