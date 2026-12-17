"""Async Ollama client — thin wrapper over the Ollama HTTP API with structured-output support."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel

from oapw.core.config import get_config

T = TypeVar("T", bound=BaseModel)

FIRST_TOKEN_TIMEOUT = 300      # s of silence allowed: loading the model and reading a long prompt
MAX_ANSWER_SECONDS = 20 * 60   # one answer, end to end

_LAST_MODEL: str | None = None  # the chat model this process used last (memory saver)


class OllamaError(RuntimeError):
    pass


class OllamaClient:
    # Set by the team layer: called after every successful generate with
    # (model, input_tokens, output_tokens) so legacy stepping calls are
    # recorded in the usage ledger like TeamLLM calls. ``suppress_record_hook``
    # is set while TeamLLM records the call itself.
    record_hook: Any = None

    def __init__(self, base_url: str | None = None, timeout: int | None = None) -> None:
        cfg = get_config()
        self._base_url = (base_url or cfg.ollama_base_url).rstrip("/")
        self._timeout = timeout or cfg.ollama_timeout
        self.last_usage: tuple[int, int] = (0, 0)
        self.suppress_record_hook = False

    # ── Health ────────────────────────────────────────────────────────────────

    async def is_running(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                r = await client.get(f"{self._base_url}/api/tags")
                return r.status_code == 200
        except Exception:
            return False

    async def list_models(self) -> list[str]:
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            r = await client.get(f"{self._base_url}/api/tags")
            r.raise_for_status()
            return [m["name"] for m in r.json().get("models", [])]

    async def model_exists(self, model: str) -> bool:
        models = await self.list_models()
        # Accept both "qwen2.5:3b" and "qwen2.5:3b-instruct-q4_0" style names
        return any(m == model or m.startswith(model.split(":")[0]) for m in models)

    # ── Generate ──────────────────────────────────────────────────────────────

    async def generate(
        self,
        prompt: str,
        model: str | None = None,
        system: str | None = None,
        temperature: float = 0.1,
        json_mode: bool = False,
        keep_alive: str | None = None,
        num_ctx: int | None = None,
        images: list[str] | None = None,
        schema: dict[str, Any] | None = None,
    ) -> str:
        """``images``: base64-encoded images, for vision models. ``schema``: a JSON schema the answer must
        fit (Ollama enforces it while the model writes); otherwise ``json_mode`` asks for any JSON."""
        cfg = get_config()
        options: dict[str, Any] = {"temperature": temperature}
        if num_ctx:
            options["num_ctx"] = num_ctx
        if keep_alive is None:
            from oapw.core import (
                model_router,  # callers that do not say: unload soon on small machines
            )
            keep_alive = model_router.route("act").keep_alive
        payload: dict[str, Any] = {
            "model": model or cfg.ollama_default_model,
            "prompt": prompt,
            "stream": True,
            "options": options,
        }
        if system:
            payload["system"] = system
        if schema is not None:
            payload["format"] = schema
        elif json_mode:
            payload["format"] = "json"
        if keep_alive is not None:
            payload["keep_alive"] = keep_alive
        if images:
            payload["images"] = images

        await self._make_room(payload["model"])
        # Streamed, so the timeout is the longest silence, not the whole answer: a slow machine writing a
        # long answer is fine; a stuck model is not. The first piece waits for the model to load and read
        # the prompt, which takes minutes on small machines. An overall cap stops a runaway answer.
        silence = max(self._timeout, FIRST_TOKEN_TIMEOUT)
        timeout = httpx.Timeout(connect=10, read=silence, write=60, pool=10)
        parts: list[str] = []
        try:
            async with asyncio.timeout(MAX_ANSWER_SECONDS), httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream("POST", f"{self._base_url}/api/generate", json=payload) as r:
                    if r.status_code != 200:
                        body = (await r.aread()).decode(errors="replace")
                        raise OllamaError(f"Ollama generate failed {r.status_code}: {body[:200]}")
                    async for line in r.aiter_lines():
                        if not line.strip():
                            continue
                        chunk = json.loads(line)
                        if chunk.get("error"):
                            raise OllamaError(f"Ollama generate failed: {chunk['error']}")
                        parts.append(chunk.get("response", ""))
                        if chunk.get("done"):
                            self.last_usage = (int(chunk.get("prompt_eval_count") or 0),
                                               int(chunk.get("eval_count") or 0))
                            break
        except httpx.ReadTimeout as exc:
            raise OllamaError(f"the model sent nothing for {silence} s (is Ollama overloaded?)") from exc
        except TimeoutError as exc:
            raise OllamaError(f"the model's answer took longer than {MAX_ANSWER_SECONDS // 60} minutes") from exc
        if self.record_hook is not None and not self.suppress_record_hook:
            try:
                self.record_hook(payload["model"], self.last_usage[0], self.last_usage[1])
            except Exception:
                pass        # recording must never break a model call
        return "".join(parts)

    # ── Memory saver ──────────────────────────────────────────────────────────

    async def loaded_models(self) -> list[str]:
        """Models Ollama holds in memory right now (``/api/ps``)."""
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                r = await client.get(f"{self._base_url}/api/ps")
                return [m["name"] for m in r.json().get("models", [])] if r.status_code == 200 else []
        except (httpx.HTTPError, ValueError):
            return []

    async def unload(self, model: str) -> None:
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                await client.post(f"{self._base_url}/api/generate", json={"model": model, "keep_alive": 0})
        except httpx.HTTPError:
            pass

    async def unload_chat_models(self, keep: str = "") -> list[str]:
        """Unload every chat model except ``keep`` (the small embedding model stays). Returns what went."""
        embed = get_config().ollama_embed_model
        gone = []
        for name in await self.loaded_models():
            if name in (keep, f"{keep}:latest") or name.split(":")[0] == embed.split(":")[0]:
                continue
            await self.unload(name)
            gone.append(name)
        return gone

    async def _make_room(self, model: str) -> None:
        """With the memory saver on, switching models first unloads the other one, so two chat models
        never sit in memory together next to the browser (an 8 GB machine starts swapping)."""
        global _LAST_MODEL
        from oapw.core.model_router import memory_saver
        if _LAST_MODEL != model and memory_saver():
            await self.unload_chat_models(keep=model)
        _LAST_MODEL = model

    async def generate_structured(
        self,
        prompt: str,
        schema: type[T],
        model: str | None = None,
        system: str | None = None,
        temperature: float = 0.1,
        keep_alive: str | None = None,
        num_ctx: int | None = None,
    ) -> T:
        raw = await self.generate(
            prompt=prompt,
            model=model,
            system=system,
            temperature=temperature,
            json_mode=True,
            keep_alive=keep_alive,
            num_ctx=num_ctx,
            schema=schema.model_json_schema(),
        )
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise OllamaError(f"LLM returned invalid JSON: {e}\nRaw: {raw[:300]}") from e
        return schema.model_validate(data)

    # ── Embeddings ────────────────────────────────────────────────────────────

    async def embed(self, text: str, model: str | None = None) -> list[float]:
        cfg = get_config()
        payload = {
            "model": model or cfg.ollama_embed_model,
            "prompt": text,
            "options": {"num_ctx": 8192},  # use full context window to avoid 500s on large chunks
        }
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            r = await client.post(f"{self._base_url}/api/embeddings", json=payload)
            if r.status_code != 200:
                raise OllamaError(f"Ollama embed failed {r.status_code}: {r.text[:200]}")
            return r.json()["embedding"]

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def prompt_hash(prompt: str, model: str, temperature: float) -> str:
        key = f"{model}:{temperature}:{prompt}"
        return hashlib.blake2b(key.encode(), digest_size=16).hexdigest()


_client: OllamaClient | None = None


def get_ollama_client() -> OllamaClient:
    global _client
    if _client is None:
        _client = OllamaClient()
    return _client
