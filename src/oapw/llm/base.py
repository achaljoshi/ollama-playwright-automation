"""What every model provider offers the team: one answer (text or a validated object), and a tool loop.

The team uses exactly one provider at a time (System page). The provider's models fill three tiers:
strong (plan, design, judge), fast (step through pages, drafts) and code (Playwright TypeScript).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


class ProviderError(RuntimeError):
    """The provider could not answer (not configured, unreachable, bad answer)."""


class Refused(ProviderError):
    """The model declined to answer (a safety refusal). Shown as an unverified result, never retried."""


class BudgetReached(ProviderError):
    """The run's or the month's model budget is used up; no more model calls until it is raised."""


class ModelUnavailable(ProviderError):
    """The model this work needs cannot be reached; the item is blocked up front with the reason."""


@dataclass
class Usage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    def add(self, other: Usage) -> None:
        self.input += other.input
        self.output += other.output
        self.cache_read += other.cache_read
        self.cache_write += other.cache_write

    def as_dict(self) -> dict[str, int]:
        return {"input": self.input, "output": self.output, "cache_read": self.cache_read,
                "cache_write": self.cache_write}


@dataclass(frozen=True)
class Capability:
    context_chars: int        # how much source text a design prompt may carry
    tools: bool               # can run a tool loop (search the knowledge base itself)
    parallel: bool            # calls may run at once (cloud); False = one at a time (local memory)
    local: bool               # runs on this machine


@dataclass
class CallOptions:
    model: str
    intent: str = "act"
    effort: str = "medium"    # low | medium | high (providers without effort ignore it)
    max_tokens: int = 16000
    temperature: float = 0.0  # only providers that still take it (Ollama, OpenAI-style)
    num_ctx: int = 8192       # Ollama context window
    keep_alive: str = ""      # Ollama only


@dataclass
class Tool:
    name: str
    description: str
    schema: dict[str, Any]                         # JSON schema of the input object
    run: Callable[[dict[str, Any]], Awaitable[str]]


@dataclass
class Completion:
    text: str = ""
    parsed: Any = None
    usage: Usage = field(default_factory=Usage)
    model: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)   # [{name, input, chars}] in order


ToolHook = Callable[[str, dict[str, Any], str], None]   # (tool name, input, result) after each call


class Provider(Protocol):
    name: str
    label: str
    capability: Capability

    async def complete(self, *, system: str, prompt: str, schema: type[BaseModel] | None,
                       opts: CallOptions) -> Completion: ...

    async def tool_loop(self, *, system: str, prompt: str, tools: list[Tool], schema: type[BaseModel] | None,
                        opts: CallOptions, max_turns: int = 12, on_tool: ToolHook | None = None) -> Completion: ...

    async def check(self, model: str) -> str: ...


def schema_text(schema: type[BaseModel]) -> str:
    """The JSON schema of a model, for providers that are told the shape in words."""
    import json
    return json.dumps(schema.model_json_schema(), separators=(",", ":"))


def validate(schema: type[T], raw: str) -> T:
    """Parse a JSON answer into the schema; a fenced or chatty answer is cut to its JSON object first."""
    import json
    text = (raw or "").strip()
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ProviderError(f"the model's answer was not JSON: {text[:200]}")
        text = text[start:end + 1]
    try:
        return schema.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValueError) as exc:
        raise ProviderError(f"the model's answer did not fit {schema.__name__}: {exc}"[:400]) from exc
