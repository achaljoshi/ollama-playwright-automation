"""ScriptPlanner — generates a complete Playwright Python script for a goal.

Inspired by Webwright (Microsoft Research, 2026): instead of step-by-step action
prediction, the LLM writes a reusable, inspectable Python file that can be run
independently, committed to tests/, and re-run without the agent.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import oapw.prompts as prompts
from oapw.core.config import get_config
from oapw.core.dom import get_dom_context
from oapw.core.ollama_client import OllamaClient, get_ollama_client

if TYPE_CHECKING:
    from playwright.async_api import Page
    from oapw.knowledge.rag import RAGRetriever


class ScriptPlanner:
    """Generates a self-contained Playwright Python script for a goal."""

    def __init__(
        self,
        ollama: OllamaClient | None = None,
        model: str | None = None,
        rag: "RAGRetriever | None" = None,
    ) -> None:
        cfg = get_config()
        self._ollama = ollama or get_ollama_client()
        self._model = model or (cfg.ollama_script_model or cfg.ollama_default_model)
        self._rag = rag

    async def plan(self, goal: str, page: "Page") -> str:
        """Return a complete Playwright Python script as a string."""
        kb_context = await self._fetch_kb_context(goal)
        dom_ctx = await get_dom_context(page)

        prompt = prompts.render(
            "script_planner.j2",
            goal=goal,
            url=page.url,
            dom_context=dom_ctx,
            kb_context=kb_context,
        )
        raw = await self._ollama.generate(
            prompt=prompt,
            model=self._model,
            temperature=0.1,
        )
        return self._extract_python(raw)

    async def fix(self, script: str, goal: str, error: str) -> str:
        """Ask the LLM to fix a failing script given the error output."""
        prompt = prompts.render(
            "script_fix.j2",
            goal=goal,
            script=script,
            error=error[:3000],
        )
        raw = await self._ollama.generate(
            prompt=prompt,
            model=self._model,
            temperature=0.1,
        )
        fixed = self._extract_python(raw)
        return fixed if fixed.strip() else script

    @staticmethod
    def _extract_python(text: str) -> str:
        """Strip markdown fences if the LLM wrapped the code."""
        # Try to extract from ```python ... ``` block
        match = re.search(r"```(?:python)?\s*\n(.*?)```", text, re.DOTALL)
        if match:
            return match.group(1).strip()
        # If no fences, return as-is (already raw Python)
        return text.strip()

    async def _fetch_kb_context(self, query: str) -> str:
        if self._rag is None:
            return ""
        try:
            snippets = await self._rag.retrieve(query, top_k=8)
            return self._rag.format_context(snippets, max_chars=3000)
        except Exception:
            return ""
