"""Ollama as a provider: models on this machine, one at a time (memory saver), no tool loop."""

from __future__ import annotations

from oapw.llm.base import CallOptions, Completion, Provider, ProviderError, Tool, ToolHook, Usage
from oapw.llm.registry import LOCAL
from pydantic import BaseModel


class OllamaProvider:
    name = "ollama"
    label = "Ollama (models on this machine)"
    capability = LOCAL

    def __init__(self, client=None) -> None:
        self._client = client

    def _ollama(self):
        if self._client is None:
            from oapw.core.ollama_client import get_ollama_client
            self._client = get_ollama_client()
        return self._client

    async def complete(self, *, system: str, prompt: str, schema: type[BaseModel] | None,
                       opts: CallOptions) -> Completion:
        from oapw.core.ollama_client import OllamaError
        client = self._ollama()
        try:
            if schema is not None:
                parsed = await client.generate_structured(
                    prompt=prompt, schema=schema, model=opts.model, system=system, temperature=opts.temperature,
                    keep_alive=opts.keep_alive or None, num_ctx=opts.num_ctx)
                return Completion(parsed=parsed, model=opts.model, usage=self._usage(client))
            text = await client.generate(
                prompt=prompt, model=opts.model, system=system, temperature=opts.temperature,
                keep_alive=opts.keep_alive or None, num_ctx=opts.num_ctx)
            return Completion(text=text, model=opts.model, usage=self._usage(client))
        except OllamaError as exc:
            raise ProviderError(str(exc)) from exc

    @staticmethod
    def _usage(client) -> Usage:
        input_tokens, output_tokens = getattr(client, "last_usage", (0, 0))
        return Usage(input=int(input_tokens or 0), output=int(output_tokens or 0))

    async def tool_loop(self, *, system: str, prompt: str, tools: list[Tool], schema: type[BaseModel] | None,
                        opts: CallOptions, max_turns: int = 12, on_tool: ToolHook | None = None) -> Completion:
        # Small local models do not drive tools reliably: answer from the material in the prompt.
        return await self.complete(system=system, prompt=prompt, schema=schema, opts=opts)

    async def check(self, model: str) -> str:
        if not await self._ollama().is_running():
            raise ProviderError("Ollama is not running")
        if model and not await self._ollama().model_exists(model):
            raise ProviderError(f"{model} is not downloaded")
        return f"Ollama is running{f' and has {model}' if model else ''}"


_: type[Provider] = OllamaProvider  # type check: it is a Provider
