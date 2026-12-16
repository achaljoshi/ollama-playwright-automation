"""QaAgent — the contract every testing agent follows (one lane per agent).

An agent gets a fresh ``AgentContext`` per work item (no state carries over between runs: the board
and the evidence bundle are the memory) and returns an ``AgentResult``. It never moves board stages
itself; the dispatcher does that from the result.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from oapw.team import approvals
from oapw.team.board import Task, WorkItem
from oapw.team.config import AgentConfig
from oapw.team.envs import EnvProfile
from oapw.team.evidence import EvidenceBundle
from oapw.team.llm import TeamLLM, as_data
from oapw.team.policy import Policy

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page

    from oapw.knowledge.rag import KnowledgeSnippet, RAGRetriever


@dataclass
class FollowUp:
    """A new work item an agent asks for (e.g. the reviewer of a result, a bug draft, a KB observation)."""
    agent_type: str
    title: str
    spec: dict[str, Any] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)


@dataclass
class AgentResult:
    verdict: str                       # passed | failed | unverified
    summary: str = ""
    needs_answer: str = ""             # card id: the item waits until the owner answers
    data: dict[str, Any] = field(default_factory=dict)
    follow_ups: list[FollowUp] = field(default_factory=list)


@dataclass
class AgentContext:
    task: Task
    item: WorkItem
    env: EnvProfile
    policy: Policy
    evidence: EvidenceBundle
    llm: TeamLLM
    config: AgentConfig
    rag: RAGRetriever | None = None
    answers: list[approvals.Card] = field(default_factory=list)
    browser_context: BrowserContext | None = None
    page: Page | None = None
    kb_used: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)   # per-run scratch (captured auth header …)

    async def kb(self, query: str, top_k: int | None = None, source: str | None = None) -> str:
        """Bounded KB retrieval, returned wrapped as data. Titles are remembered for citations."""
        snippets = await self.kb_snippets(query, top_k=top_k, source=source)
        if not snippets:
            return ""
        assert self.rag is not None
        return as_data("knowledge-base", self.rag.format_context(snippets, max_chars=2500))

    async def kb_snippets(
        self, query: str, top_k: int | None = None, source: str | None = None, where: dict | None = None
    ) -> list[KnowledgeSnippet]:
        if self.rag is None:
            return []
        try:
            snippets = await self.rag.retrieve(query, source=source, top_k=top_k or self.config.kb_top_k, where=where)
        except Exception:
            return []
        self.kb_used.extend(s.title for s in snippets if s.title not in self.kb_used)
        return snippets

    def ask(self, title: str, body: str, options: list[str], rec: int = 1,
            kind: str = "question", payload: dict[str, Any] | None = None, dedupe_key: str = "") -> str:
        return approvals.ask(kind, self.item.agent_type, title, body, options, rec,
                             task_id=self.task.id, item_id=self.item.id,
                             payload=payload, dedupe_key=dedupe_key)

    def answer_for(self, card_id: str) -> approvals.Card | None:
        return next((c for c in self.answers if c.id == card_id), None)


class QaAgent(ABC):
    name: ClassVar[str] = ""
    description: ClassVar[str] = ""
    needs_browser: ClassVar[bool] = False
    reviewable: ClassVar[bool] = True       # results go to the Evidence Reviewer before they count

    @abstractmethod
    async def run(self, ctx: AgentContext) -> AgentResult:
        """Do the work item. Record every criterion in ``ctx.evidence``. Never move board stages."""
