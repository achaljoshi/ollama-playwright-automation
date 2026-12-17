"""Executor agent — runs a list of Steps against a live Playwright page.

Each step action maps to one or more Playwright calls via the LocatorResolver.
Results are collected into StepResult objects for downstream judgment / reporting.
"""

from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import oapw.prompts as prompts
from oapw.agents.locator_resolver import LocatorResolver
from oapw.agents.models import AssertionResult, ExtractionResult, Step, StepAction, StepResult
from oapw.cache.manager import get_cache
from oapw.core.config import get_config
from oapw.core.dom import get_page_text
from oapw.core.ollama_client import OllamaClient, get_ollama_client

if TYPE_CHECKING:
    from playwright.async_api import Page

    from oapw.agents.execution_context import ExecutionContext
    from oapw.knowledge.rag import RAGRetriever


def _assert_cache_disabled() -> bool:
    """Pilot safeguard for issue #3 (A1). With ``OAPW_DISABLE_LLM_ASSERT_CACHE=1``
    the cache is neither read nor written for assertions/extractions, so every
    verdict is evaluated against the live page. Kept as an operator kill-switch;
    the cache keys themselves are content-aware (see _page_content_hash)."""
    import os
    return os.environ.get("OAPW_DISABLE_LLM_ASSERT_CACHE", "").strip() in ("1", "true", "yes")


def _page_content_hash(page_text: str, dom_context: str = "") -> str:
    """Hash of everything about the live page an LLM verdict depends on.

    Issue #3 (A1): verdicts were cached by assertion + URL, so a page that
    regressed at the same URL kept passing from cache. The visible text and
    the DOM context are exactly what the assert/extract prompts consume, so
    hashing them makes the cache key input-complete: any content change at
    the same URL produces a different key and forces re-evaluation.
    """
    return hashlib.blake2b(
        f"{page_text}\n---\n{dom_context}".encode(), digest_size=16
    ).hexdigest()


class Executor:
    def __init__(
        self,
        ollama: OllamaClient | None = None,
        model: str | None = None,
        resolver: LocatorResolver | None = None,
        rag: RAGRetriever | None = None,
    ) -> None:
        self._ollama = ollama or get_ollama_client()
        self._model = model or get_config().ollama_default_model
        self._resolver = resolver or LocatorResolver(ollama=self._ollama, model=self._model)
        self._rag = rag
        self._cache = get_cache()

    async def execute_plan(
        self,
        steps: list[Step],
        page: Page,
        context: ExecutionContext | None = None,
    ) -> list[StepResult]:
        results: list[StepResult] = []
        for step in steps:
            # Resolve {{extracted.*}} tokens from the execution scratchpad
            if context is not None:
                if step.value:
                    step.value = context.resolve(step.value)
                if step.target:
                    step.target = context.resolve(step.target)
            result = await self.execute_step(step, page)
            # Store extracted values back into the context
            if context is not None and result.success and result.extracted_value is not None:
                key = step.description or step.target or f"step_{len(results)}"
                context.store(key, result.extracted_value)
                if hasattr(result, "screenshot") and result.screenshot:
                    context.add_screenshot(result.screenshot)
            results.append(result)
            if not result.success:
                break  # abort on first failure
        return results

    async def execute_step(self, step: Step, page: Page) -> StepResult:
        start = time.monotonic()
        try:
            extracted = await self._dispatch(step, page)
            result = StepResult(
                step=step,
                success=True,
                extracted_value=extracted,
                duration_ms=(time.monotonic() - start) * 1000,
            )
            # Issue #4: surface heal confidence/strategy in step evidence.
            resolution = getattr(self._resolver, "last_resolution", {}) or {}
            if resolution.get("healed"):
                result = result.model_copy(update={
                    "heal_confidence": resolution.get("confidence"),
                    "heal_strategy": resolution.get("strategy"),
                })
            # extracted_value is an AssertionResult for assert steps — carry screenshot
            if isinstance(extracted, AssertionResult) and hasattr(extracted, "screenshot"):
                result = result.model_copy(update={"screenshot": extracted.screenshot})
            return result
        except Exception as e:
            screenshot = await self._take_screenshot(page, f"fail_{step.action.value}")
            resolution = getattr(self._resolver, "last_resolution", {}) or {}
            return StepResult(
                step=step,
                success=False,
                error=str(e),
                duration_ms=(time.monotonic() - start) * 1000,
                screenshot=screenshot,
                heal_confidence=resolution.get("confidence") if resolution.get("healed") else None,
                heal_strategy=resolution.get("strategy") if resolution.get("healed") else None,
            )

    async def _dispatch(self, step: Step, page: Page) -> Any:
        cfg = get_config()
        timeout = cfg.browser_timeout

        match step.action:
            case StepAction.NAVIGATE:
                await page.goto(step.value or "", timeout=timeout)

            case StepAction.CLICK:
                loc = await self._resolver.resolve(step.target or "", page)
                await loc.click(timeout=timeout)

            case StepAction.FILL:
                loc = await self._resolver.resolve(step.target or "", page)
                await loc.fill(step.value or "", timeout=timeout)

            case StepAction.SELECT:
                loc = await self._resolver.resolve(step.target or "", page)
                await loc.select_option(step.value or "", timeout=timeout)

            case StepAction.HOVER:
                loc = await self._resolver.resolve(step.target or "", page)
                await loc.hover(timeout=timeout)

            case StepAction.PRESS:
                if step.target:
                    loc = await self._resolver.resolve(step.target, page)
                    await loc.press(step.value or "Enter", timeout=timeout)
                else:
                    await page.keyboard.press(step.value or "Enter")

            case StepAction.SCROLL:
                direction = (step.value or "down").lower()
                if direction == "to_bottom":
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                elif direction == "up":
                    await page.evaluate("window.scrollBy(0, -600)")
                else:
                    await page.evaluate("window.scrollBy(0, 600)")

            case StepAction.WAIT:
                if step.value:
                    await page.wait_for_url(step.value, timeout=timeout)
                else:
                    await page.wait_for_load_state("networkidle", timeout=timeout)

            case StepAction.ASSERT:
                result = await self._llm_assert(step.value or step.description, page)
                if not result.passed:
                    raise AssertionError(
                        f"Assertion failed (confidence={result.confidence:.2f}): "
                        f"{result.explanation}"
                    )
                return result

            case StepAction.EXTRACT:
                extracted = await self._llm_extract(step.value or step.description, page)
                return extracted.value

        return None

    # ── LLM-powered assert / extract ──────────────────────────────────────────

    async def _llm_assert(self, assertion: str, page: Page) -> AssertionResult:
        # Read the live page first: the cache key must cover the content the
        # verdict depends on (issue #3), so a changed page can never be
        # served a stale verdict from cache.
        kb_context = await self._fetch_kb_context(assertion)
        page_text = await get_page_text(page)
        dom_ctx = await _short_dom(page)
        kb_hash = hashlib.md5(kb_context.encode()).hexdigest()[:8] if kb_context else "no_kb"
        content_hash = _page_content_hash(page_text, dom_ctx)
        cache_key = self._ollama.prompt_hash(
            f"assert:{assertion}:{page.url}:{content_hash}:{kb_hash}", self._model, 0.0
        )
        cached = None if _assert_cache_disabled() else self._cache.get_llm(cache_key)
        if cached:
            result = AssertionResult.model_validate(cached)
        else:
            prompt = prompts.render(
                "assert.j2",
                assertion=assertion,
                page_text=prompts.fence("page-text", page_text),
                dom_context=prompts.fence("page-elements", dom_ctx),
                kb_context=prompts.fence("knowledge-base", kb_context) if kb_context else "",
            )
            result = await self._ollama.generate_structured(
                prompt=prompt,
                schema=AssertionResult,
                model=self._model,
                temperature=0.0,
                system=prompts.DATA_RULE,
            )
            if not _assert_cache_disabled():
                self._cache.set_llm(cache_key, result.model_dump())

        # Screenshot on every assertion (pass or fail, cache hit or not) so
        # the evidence always shows the page as it is now.
        if get_config().agent_screenshot_on_assert:
            screenshot = await self._take_screenshot(page, f"assert_{_slugify(assertion)}")
            result = result.model_copy(update={"screenshot": screenshot})
        return result

    async def _llm_extract(self, query: str, page: Page) -> ExtractionResult:
        page_text = await get_page_text(page)
        content_hash = _page_content_hash(page_text)
        cache_key = self._ollama.prompt_hash(
            f"extract:{query}:{page.url}:{content_hash}", self._model, 0.0
        )
        cached = None if _assert_cache_disabled() else self._cache.get_llm(cache_key)
        if cached:
            return ExtractionResult.model_validate(cached)

        prompt = prompts.render(
            "extract.j2",
            query=query,
            page_text=prompts.fence("page-text", page_text),
        )
        result = await self._ollama.generate_structured(
            prompt=prompt,
            schema=ExtractionResult,
            model=self._model,
            temperature=0.0,
            system=prompts.DATA_RULE,
        )
        if not _assert_cache_disabled():
            self._cache.set_llm(cache_key, result.model_dump())
        return result


    async def _fetch_kb_context(self, query: str) -> str:
        if self._rag is None:
            return ""
        try:
            snippets = await self._rag.retrieve(query, top_k=3)
            return self._rag.format_context(snippets, max_chars=1000)
        except Exception:
            return ""

    async def _take_screenshot(self, page: Page, name: str) -> Path | None:
        try:
            cfg = get_config()
            cfg.ensure_dirs()
            path = cfg.traces_dir / f"{name}_{int(time.monotonic() * 1000)}.png"
            await page.screenshot(path=str(path))
            return path
        except Exception:
            return None


async def _short_dom(page: Page, max_elements: int = 40) -> str:
    from oapw.core.dom import get_dom_context
    return await get_dom_context(page, max_elements=max_elements)


def _slugify(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]", "_", text)[:40]
