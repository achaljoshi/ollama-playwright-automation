"""OpenAI-style providers: Azure OpenAI and GitHub Models, through the official ``openai`` SDK.

Structured answers use ``chat.completions.parse`` with the Pydantic model (strict JSON schema). Models
or schemas that do not take a strict schema fall back to JSON mode with the schema in the instructions,
validated here. Tool loops use function calling; the final answer is asked for without tools.
"""

from __future__ import annotations

import json
from typing import Any

from oapw.llm.base import (
    CallOptions,
    Completion,
    ProviderError,
    Refused,
    Tool,
    ToolHook,
    Usage,
    schema_text,
    validate,
)
from oapw.llm.registry import CLOUD
from pydantic import BaseModel

_REASONING = ("o1", "o3", "o4", "gpt-5")


def is_reasoning(model: str) -> bool:
    name = model.split("/")[-1].lower()
    return name.startswith(_REASONING)


def _usage(u: Any) -> Usage:
    if u is None:
        return Usage()
    details = getattr(u, "prompt_tokens_details", None)
    cached = int(getattr(details, "cached_tokens", 0) or 0) if details else 0
    return Usage(input=int(getattr(u, "prompt_tokens", 0) or 0) - cached,
                 output=int(getattr(u, "completion_tokens", 0) or 0), cache_read=cached)


class OpenAICompatProvider:
    capability = CLOUD

    def __init__(self, name: str, label: str, settings: dict[str, Any], secret: str, client: Any = None) -> None:
        self.name, self.label = name, label
        self._settings, self._secret = settings, secret
        self._client = client

    def _sdk(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import openai
        except ImportError as exc:
            raise ProviderError("the OpenAI SDK is not installed (poetry install -E cloud)") from exc
        endpoint = (self._settings.get("endpoint") or "").rstrip("/")
        if not endpoint:
            raise ProviderError(f"{self.label}: set the endpoint on the System page")
        if not self._secret:
            raise ProviderError(f"{self.label}: save the {'token' if self.name == 'github_models' else 'API key'} "
                                "on the System page")
        if self.name == "azure_openai" and self._settings.get("api_version"):
            self._client = openai.AsyncAzureOpenAI(azure_endpoint=endpoint, api_key=self._secret,
                                                   api_version=self._settings["api_version"], max_retries=3)
        elif self.name == "azure_openai":   # the v1 API needs no api-version
            self._client = openai.AsyncOpenAI(base_url=f"{endpoint}/openai/v1/", api_key=self._secret, max_retries=3)
        else:
            self._client = openai.AsyncOpenAI(base_url=endpoint, api_key=self._secret, max_retries=3)
        return self._client

    def _params(self, opts: CallOptions) -> dict[str, Any]:
        params: dict[str, Any] = {"model": opts.model, "max_completion_tokens": opts.max_tokens}
        if is_reasoning(opts.model):
            params["reasoning_effort"] = opts.effort
        else:
            params["temperature"] = opts.temperature
        return params

    async def _call(self, method: str, params: dict[str, Any]) -> Any:
        import openai
        api = self._sdk().chat.completions
        try:
            return await getattr(api, method)(**params)
        except openai.AuthenticationError as exc:
            raise ProviderError(f"{self.label}: the key or token was refused") from exc
        except openai.NotFoundError as exc:
            raise ProviderError(f"{self.label}: model or deployment {params['model']} was not found") from exc
        except openai.RateLimitError as exc:
            raise ProviderError(f"{self.label}: still rate limited after retries; try again later") from exc
        except openai.APIConnectionError as exc:
            raise ProviderError(f"{self.label}: could not connect ({exc})") from exc

    @staticmethod
    def _check_choice(choice: Any) -> None:
        msg = choice.message
        if getattr(msg, "refusal", None):
            raise Refused(f"the model declined to answer: {msg.refusal[:200]}")
        if choice.finish_reason == "content_filter":
            raise Refused("the answer was blocked by the provider's content filter")
        if choice.finish_reason == "length":
            raise ProviderError("the answer was cut off at the output limit")

    async def _answer(self, messages: list[dict[str, Any]], schema: type[BaseModel] | None,
                      opts: CallOptions) -> tuple[str, Any, Usage]:
        import openai
        params = {**self._params(opts), "messages": messages}
        if schema is not None:
            try:
                done = await self._call("parse", {**params, "response_format": schema})
                choice = done.choices[0]
                self._check_choice(choice)
                if choice.message.parsed is not None:
                    return choice.message.content or "", choice.message.parsed, _usage(done.usage)
            except (openai.BadRequestError, TypeError, ValueError):
                pass  # no strict schema for this model or schema: JSON mode below
            shaped = [*messages, {"role": "user", "content":
                                  f"Answer with one JSON object that fits this JSON schema:\n{schema_text(schema)}"}]
            try:
                done = await self._call("create", {**params, "messages": shaped,
                                                   "response_format": {"type": "json_object"}})
            except openai.BadRequestError as exc:
                raise ProviderError(f"{self.label}: {exc.message}"[:400]) from exc
            choice = done.choices[0]
            self._check_choice(choice)
            text = choice.message.content or ""
            return text, validate(schema, text), _usage(done.usage)
        try:
            done = await self._call("create", params)
        except openai.BadRequestError as exc:
            raise ProviderError(f"{self.label}: {exc.message}"[:400]) from exc
        choice = done.choices[0]
        self._check_choice(choice)
        return choice.message.content or "", None, _usage(done.usage)

    async def complete(self, *, system: str, prompt: str, schema: type[BaseModel] | None,
                       opts: CallOptions) -> Completion:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        text, parsed, usage = await self._answer(messages, schema, opts)
        return Completion(text=text, parsed=parsed, usage=usage, model=opts.model)

    async def tool_loop(self, *, system: str, prompt: str, tools: list[Tool], schema: type[BaseModel] | None,
                        opts: CallOptions, max_turns: int = 12, on_tool: ToolHook | None = None) -> Completion:
        import openai
        by_name = {t.name: t for t in tools}
        defs = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                  "parameters": t.schema}} for t in tools]
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        total = Usage()
        calls: list[dict[str, Any]] = []
        for _ in range(max_turns):
            try:
                done = await self._call("create", {**self._params(opts), "messages": messages, "tools": defs})
            except openai.BadRequestError as exc:
                raise ProviderError(f"{self.label}: {exc.message}"[:400]) from exc
            total.add(_usage(done.usage))
            choice = done.choices[0]
            self._check_choice(choice)
            tool_calls = choice.message.tool_calls or []
            if not tool_calls:
                break
            messages.append(choice.message.model_dump(exclude_none=True))
            for call in tool_calls:
                try:
                    args = json.loads(call.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                tool = by_name.get(call.function.name)
                if tool is None:
                    out, error = f"unknown tool {call.function.name}", True
                else:
                    try:
                        out, error = await tool.run(args), False
                    except Exception as exc:  # told to the model, not raised
                        out, error = f"{type(exc).__name__}: {exc}", True
                calls.append({"name": call.function.name, "input": args, "chars": len(out), "error": error})
                if on_tool:
                    on_tool(call.function.name, args, out)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": out})
        messages.append({"role": "user", "content": "Give your final answer now."})
        text, parsed, usage = await self._answer(messages, schema, opts)
        total.add(usage)
        return Completion(text=text, parsed=parsed, usage=total, model=opts.model, tool_calls=calls)

    async def check(self, model: str) -> str:
        if not model:
            raise ProviderError(f"{self.label}: set the model (deployment) names first")
        opts = CallOptions(model=model, effort="low", max_tokens=256)
        result = await self.complete(system="Answer with one word.", prompt="Reply with OK.", schema=None, opts=opts)
        return f"{self.label} answered with {model}: {result.text.strip()[:40] or '(empty)'}"
