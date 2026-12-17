"""Claude as the team's provider: the Anthropic API, Claude on AWS Bedrock, or Claude on Microsoft Foundry.

All three use the official ``anthropic`` SDK (one client class per platform) and the same request:
  * structured answers through ``output_format`` (the Pydantic models in team/agents/models.py), which
    the API enforces while the model writes, so the answer always fits the schema;
  * adaptive thinking (the models' default) with ``effort`` per intent: high for designing and reviewing,
    medium for judging and planning, low for browser steps and drafts;
  * streaming for every call, so long answers never hit a request timeout;
  * automatic prompt caching, which matters in tool loops where the conversation grows;
  * refusals: on the Anthropic API the server falls back to another model by itself
    (``fallbacks: "default"``); on Bedrock and Foundry a fallback model can be named in the settings.
    A refusal that remains is raised as ``Refused`` and the result is shown as unverified.
"""

from __future__ import annotations

from typing import Any

from oapw.llm.base import (
    CallOptions,
    Completion,
    ProviderError,
    Refused,
    Tool,
    ToolHook,
    Usage,
    validate,
)
from oapw.llm.registry import CLOUD
from pydantic import BaseModel

FALLBACK_BETA = "server-side-fallback-2026-07-01"
_NO_EFFORT = ("haiku-4-5", "claude-3", "sonnet-4-5", "opus-4-5", "opus-4-1", "opus-4-0", "sonnet-4-0")


def supports_effort(model: str) -> bool:
    return not any(old in model for old in _NO_EFFORT)


def _usage(u: Any) -> Usage:
    if u is None:
        return Usage()
    return Usage(input=int(getattr(u, "input_tokens", 0) or 0), output=int(getattr(u, "output_tokens", 0) or 0),
                 cache_read=int(getattr(u, "cache_read_input_tokens", 0) or 0),
                 cache_write=int(getattr(u, "cache_creation_input_tokens", 0) or 0))


def _text(msg: Any) -> str:
    return "".join(getattr(b, "text", "") for b in msg.content if getattr(b, "type", "") == "text")


class AnthropicProvider:
    capability = CLOUD

    def __init__(self, name: str, label: str, settings: dict[str, Any], secret: str, client: Any = None) -> None:
        self.name, self.label = name, label
        self._settings, self._secret = settings, secret
        self._client = client

    # ── Client ───────────────────────────────────────────────────────────────

    def _sdk(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import anthropic
        except ImportError as exc:
            raise ProviderError("the Claude SDK is not installed (poetry install -E cloud)") from exc
        middleware = self._fallback_middleware(anthropic)
        if self.name == "anthropic":
            # No key saved: the SDK finds ANTHROPIC_API_KEY or an `ant auth login` profile by itself.
            self._client = anthropic.AsyncAnthropic(api_key=self._secret or None, max_retries=3)
        elif self.name == "bedrock":
            self._client = anthropic.AsyncAnthropicBedrockMantle(
                aws_region=self._settings.get("region") or None, aws_profile=self._settings.get("profile") or None,
                max_retries=3, middleware=middleware)
        elif self.name == "foundry":
            if not self._settings.get("resource"):
                raise ProviderError("Foundry: set the resource name on the System page")
            if not self._secret:
                raise ProviderError("Foundry: save the API key on the System page")
            self._client = anthropic.AsyncAnthropicFoundry(resource=self._settings["resource"], api_key=self._secret,
                                                           max_retries=3, middleware=middleware)
        else:
            raise ProviderError(f"{self.name} is not a Claude platform")
        return self._client

    def _fallback_middleware(self, anthropic: Any) -> list[Any] | None:
        model = (self._settings.get("fallback_model") or "").strip()
        if self.name == "anthropic" or not model:
            return None
        return [anthropic.BetaRefusalFallbackMiddleware([{"model": model}])]

    def _params(self, opts: CallOptions, system: str) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": opts.model,
            "max_tokens": opts.max_tokens,
            "system": system,
            "cache_control": {"type": "ephemeral"},
        }
        if supports_effort(opts.model):
            params["output_config"] = {"effort": opts.effort}
        if self.name == "anthropic":
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        return params

    async def _send(self, params: dict[str, Any]) -> Any:
        import anthropic
        try:
            async with self._sdk().beta.messages.stream(**params) as stream:
                return await stream.get_final_message()
        except anthropic.AuthenticationError as exc:
            raise ProviderError(f"{self.label}: the key or sign-in was refused ({exc.message})") from exc
        except anthropic.PermissionDeniedError as exc:
            raise ProviderError(f"{self.label}: no access to {params['model']} ({exc.message})") from exc
        except anthropic.NotFoundError as exc:
            raise ProviderError(f"{self.label}: model {params['model']} was not found ({exc.message})") from exc
        except anthropic.RateLimitError as exc:
            raise ProviderError(f"{self.label}: still rate limited after retries; try again later") from exc
        except anthropic.APIStatusError as exc:
            raise ProviderError(f"{self.label}: error {exc.status_code}: {exc.message}"[:400]) from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderError(f"{self.label}: could not connect ({exc})") from exc

    @staticmethod
    def _stopped(msg: Any) -> None:
        reason = getattr(msg, "stop_reason", "")
        if reason == "refusal":
            details = getattr(msg, "stop_details", None)
            category = getattr(details, "category", None) or "unspecified"
            raise Refused(f"the model declined to answer (category: {category})")
        if reason == "max_tokens":
            raise ProviderError("the answer was cut off at the output limit")

    @staticmethod
    def _parsed(msg: Any, schema: type[BaseModel] | None) -> Any:
        if schema is None:
            return None
        parsed = getattr(msg, "parsed_output", None)
        if isinstance(parsed, schema):
            return parsed
        return validate(schema, _text(msg))

    # ── Provider ─────────────────────────────────────────────────────────────

    async def complete(self, *, system: str, prompt: str, schema: type[BaseModel] | None,
                       opts: CallOptions) -> Completion:
        params = self._params(opts, system)
        params["messages"] = [{"role": "user", "content": prompt}]
        if schema is not None:
            params["output_format"] = schema
        msg = await self._send(params)
        self._stopped(msg)
        return Completion(text=_text(msg), parsed=self._parsed(msg, schema), usage=_usage(msg.usage),
                          model=getattr(msg, "model", opts.model))

    async def tool_loop(self, *, system: str, prompt: str, tools: list[Tool], schema: type[BaseModel] | None,
                        opts: CallOptions, max_turns: int = 12, on_tool: ToolHook | None = None) -> Completion:
        by_name = {t.name: t for t in tools}
        defs = [{"name": t.name, "description": t.description, "input_schema": t.schema, "strict": True}
                for t in tools]
        messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
        total = Usage()
        calls: list[dict[str, Any]] = []
        for turn in range(max_turns + 1):
            params = self._params(opts, system)
            params["messages"] = messages
            if schema is not None:
                params["output_format"] = schema
            if turn < max_turns:
                params["tools"] = defs
            else:   # last turn: no more searching, answer from what was found
                messages.append({"role": "user", "content": "No more tool calls: give your final answer now."})
            msg = await self._send(params)
            total.add(_usage(msg.usage))
            self._stopped(msg)
            if msg.stop_reason == "pause_turn":
                messages.append({"role": "assistant", "content": msg.content})
                continue
            uses = [b for b in msg.content if getattr(b, "type", "") == "tool_use"]
            if msg.stop_reason != "tool_use" or not uses:
                return Completion(text=_text(msg), parsed=self._parsed(msg, schema), usage=total,
                                  model=getattr(msg, "model", opts.model), tool_calls=calls)
            messages.append({"role": "assistant", "content": msg.content})
            results = []
            for block in uses:
                tool = by_name.get(block.name)
                args = block.input if isinstance(block.input, dict) else {}
                if tool is None:
                    out, error = f"unknown tool {block.name}", True
                else:
                    try:
                        out, error = await tool.run(args), False
                    except Exception as exc:  # a tool failure is told to the model, not raised
                        out, error = f"{type(exc).__name__}: {exc}", True
                calls.append({"name": block.name, "input": args, "chars": len(out), "error": error})
                if on_tool:
                    on_tool(block.name, args, out)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": out, "is_error": error})
            messages.append({"role": "user", "content": results})   # all results in one message
        raise ProviderError("the model kept searching and gave no answer")

    async def check(self, model: str) -> str:
        opts = CallOptions(model=model, effort="low", max_tokens=512)
        result = await self.complete(system="Answer with one word.", prompt="Reply with OK.", schema=None, opts=opts)
        return f"{self.label} answered with {result.model or model}: {result.text.strip()[:40] or '(empty)'}"

