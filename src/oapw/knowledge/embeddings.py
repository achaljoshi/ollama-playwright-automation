"""Embeddings for the knowledge base: Voyage AI (cloud), or Ollama's nomic-embed-text (this machine).

Voyage (settings "embeddings": "voyage", key in the keyring as oapw:llm/voyage or VOYAGE_API_KEY):
  * two spaces, because code and prose retrieve best with different models:
      code  voyage-code-4     (source code chunks)
      text  voyage-4-large    (Jira, Confluence, documents, learned notes)
    Vectors of the two models are never compared with each other: each space has its own collection.
  * documents are embedded with input_type="document", searches with input_type="query";
  * batches stay under 1,000 texts and ~100k tokens per request; transient failures (connection
    errors, 429, 5xx) are retried with jittered exponential backoff honouring Retry-After, and a
    batch that keeps failing is split into halves (down to single texts) before giving up, so one
    bad moment at Voyage cannot sink a whole ingest batch;
  * an account without a payment method is held to 3 requests and 10,000 tokens a minute: when Voyage
    says so, requests shrink and are paced to fit (slow, but it finishes; a card lifts the limit);
  * only query vectors are cached (a small in-memory cache); document vectors live in the store.

Ollama (settings "embeddings": "ollama", the default until the knowledge base is rebuilt with Voyage):
  one space, nomic-embed-text, cached in the L2 cache as before.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from oapw.cache.manager import CacheManager
    from oapw.core.ollama_client import OllamaClient

_EMBED_MODEL = "nomic-embed-text"
VOYAGE_MODELS = {"code": "voyage-code-4", "text": "voyage-4-large"}
VOYAGE_SECRET = "voyage"            # keyring entry under oapw:llm
_MAX_TEXTS = 1000
_MAX_TOKENS = 100_000               # under the smallest per-request limit (120k), with room for estimates
_CHARS_PER_TOKEN = 3                # conservative estimate for code and prose
# Voyage's reduced limits for accounts without a payment method: 3 requests and 10K tokens a minute.
_SLOW_TOKENS = 8_000                # per request, estimated (a real count is lower)
_SLOW_TPM = 9_000                   # paced below the 10K limit
_SLOW_GAP = 21.0                    # seconds between requests (3 a minute)
# Transient-failure retries: bounded, jittered exponential backoff. Eight attempts
# at 2s doubling to a 60s cap spans roughly three minutes — long enough to ride
# out a Voyage/proxy hiccup instead of dropping the records being indexed.
_MAX_ATTEMPTS = 8
_BASE_DELAY = 2.0
_MAX_DELAY = 60.0
_MAX_RETRY_AFTER = 120.0            # a Retry-After beyond this is treated as 120s


class EmbeddingError(RuntimeError):
    pass


class _TransientExhausted(EmbeddingError):
    """Retries ran out on a transient failure: worth splitting the batch and trying smaller."""


def _retry_after(exc: Exception) -> float | None:
    """Seconds from a Retry-After response header (delta-seconds or HTTP-date), capped."""
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    try:
        items = list(headers.items())
    except AttributeError:
        return None
    for key, value in items:
        if str(key).lower() != "retry-after":
            continue
        try:
            return max(0.0, min(float(value), _MAX_RETRY_AFTER))
        except (TypeError, ValueError):
            pass
        try:
            import datetime
            from email.utils import parsedate_to_datetime
            when = parsedate_to_datetime(str(value))
            if when.tzinfo is None:
                when = when.replace(tzinfo=datetime.UTC)
            delta = (when - datetime.datetime.now(datetime.UTC)).total_seconds()
            return max(0.0, min(delta, _MAX_RETRY_AFTER))
        except Exception:
            return None
    return None


def backend() -> str:
    """'voyage' or 'ollama' (settings.json "embeddings"; OAPW_EMBEDDINGS overrides for tests and scripts)."""
    import os
    env = os.environ.get("OAPW_EMBEDDINGS", "").strip().lower()
    if env in ("voyage", "ollama"):
        return env
    from oapw.project import home
    try:
        value = json.loads((home() / "settings.json").read_text()).get("embeddings")
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        value = None
    return "voyage" if value == "voyage" else "ollama"


def space_for(source: str | None) -> str:
    return "code" if source == "code" else "text"


def voyage_key() -> str:
    import os

    from oapw.project import secrets
    return secrets.get_secret("oapw:llm", VOYAGE_SECRET) or os.environ.get("VOYAGE_API_KEY", "")


def set_voyage_key(value: str) -> None:
    from oapw.project import secrets
    secrets.set_secret("oapw:llm", VOYAGE_SECRET, (value or "").strip())


def batches(texts: list[str], max_tokens: int = _MAX_TOKENS) -> list[list[int]]:
    """Index groups that fit one Voyage request (contiguous, in order)."""
    out: list[list[int]] = []
    cur: list[int] = []
    tokens = 0
    for i, t in enumerate(texts):
        need = max(1, len(t) // _CHARS_PER_TOKEN)
        if cur and (len(cur) >= _MAX_TEXTS or tokens + need > max_tokens):
            out.append(cur)
            cur, tokens = [], 0
        cur.append(i)
        tokens += need
    if cur:
        out.append(cur)
    return out


def _reduced_limits(exc: Exception) -> bool:
    """Voyage's 429 for an account without a payment method (3 RPM / 10K TPM)."""
    text = str(exc).lower()
    return "payment method" in text or "reduced rate limit" in text


class _Smaller(Exception):
    """The request is too big for the reduced limits: split the remaining texts again."""


class VoyageEmbeddings:
    """Voyage AI embeddings, one model per space."""

    def __init__(self, client: Any = None, api_key: str = "", sleep: Any = None,
                 clock: Any = None, rand: Any = None) -> None:
        import random
        import time
        self._client = client
        self._key = api_key
        self._queries: OrderedDict[str, list[float]] = OrderedDict()
        self.tokens = 0                 # tokens embedded by this process (shown by the rebuild job)
        self.slow = False               # True once Voyage reports the reduced (no payment method) limits
        self.on_notice: Any = None      # callable(str): the rebuild job logs the switch to slow mode
        self._sleep = sleep or asyncio.sleep
        self._clock = clock or time.monotonic
        self._rand = rand or random.random
        self._next = 0.0                # slow mode: the earliest time of the next request
        self._gate: asyncio.Lock | None = None

    def _go_slow(self) -> None:
        if self.slow:
            return
        self.slow = True
        if self.on_notice:
            self.on_notice("Voyage AI allows this account only 3 requests and 10,000 tokens a minute "
                           "(no payment method on the account), so the rest goes slowly, about 10,000 "
                           "tokens a minute. Adding a payment method at dashboard.voyageai.com lifts "
                           "the limit; the free tokens still apply.")

    async def _paced(self, texts: list[str], model: str, input_type: str) -> Any:
        """One request; in slow mode, one at a time and spaced to stay under 3 RPM / 10K TPM."""
        if not self.slow:
            return await self._sdk().embed(texts, model=model, input_type=input_type, truncation=True)
        if self._gate is None:
            self._gate = asyncio.Lock()
        async with self._gate:
            wait = self._next - self._clock()
            if wait > 0:
                await self._sleep(wait)
            try:
                got = await self._sdk().embed(texts, model=model, input_type=input_type, truncation=True)
            except Exception:
                self._next = self._clock() + 60.0          # let the minute's window empty
                raise
            used = int(getattr(got, "total_tokens", 0) or 0)
            self._next = self._clock() + max(_SLOW_GAP, used * 60.0 / _SLOW_TPM)
            return got

    def _sdk(self) -> Any:
        if self._client is None:
            try:
                import voyageai
            except ImportError as exc:
                raise EmbeddingError("the Voyage SDK is not installed (poetry install)") from exc
            key = self._key or voyage_key()
            if not key:
                raise EmbeddingError("save the Voyage AI key on the System page first")
            # The SDK (aiohttp underneath) never reads proxy environment
            # variables — it only honours the module-global voyageai.proxy.
            # Behind an egress proxy, direct connections fail at the TLS
            # handshake (SSL WRONG_VERSION_NUMBER), which surfaces as
            # APIConnectionError and no amount of retrying fixes. Mirror the
            # standard env vars into the SDK so its requests take the same
            # route as every other HTTPS client in the process.
            if not getattr(voyageai, "proxy", None):
                import os
                proxy = next((os.environ[name] for name in
                              ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
                              if os.environ.get(name)), None)
                if proxy:
                    setattr(voyageai, "proxy", proxy)   # SDK types it as None; it is read per request
            self._client = voyageai.AsyncClient(api_key=key, max_retries=0, timeout=120)
        return self._client

    async def _embed(self, texts: list[str], space: str, input_type: str) -> list[list[float]]:
        import voyageai.error as verr
        model = VOYAGE_MODELS[space]
        if self.slow:
            texts = [t[: _SLOW_TOKENS * _CHARS_PER_TOKEN] for t in texts]
        attempts = _MAX_ATTEMPTS
        attempt = 0
        while True:
            try:
                got = await self._paced(texts, model, input_type)
                self.tokens += int(getattr(got, "total_tokens", 0) or 0)
                return [list(map(float, v)) for v in got.embeddings]
            except verr.AuthenticationError as exc:
                raise EmbeddingError("Voyage AI refused the key; save a valid key on the System page") from exc
            except (verr.InvalidRequestError, verr.MalformedRequestError) as exc:
                raise EmbeddingError(f"Voyage AI rejected the request: {exc}"[:300]) from exc
            except (verr.RateLimitError, verr.ServiceUnavailableError, verr.ServerError, verr.TryAgain,
                    verr.Timeout, verr.APIConnectionError, verr.APIError,
                    ConnectionError, TimeoutError) as exc:
                if isinstance(exc, verr.RateLimitError) and _reduced_limits(exc) and not self.slow:
                    self._go_slow()
                    self._next = self._clock() + 60.0
                    attempts = attempt + 10     # paced from now on: allow more tries
                    if sum(len(t) // _CHARS_PER_TOKEN + 1 for t in texts) > _SLOW_TOKENS:
                        raise _Smaller() from exc
                    texts = [t[: _SLOW_TOKENS * _CHARS_PER_TOKEN] for t in texts]
                attempt += 1
                if attempt >= attempts:
                    raise _TransientExhausted(
                        f"Voyage AI is not answering: {type(exc).__name__}: {exc}"[:400]) from exc
                backoff = min(_BASE_DELAY * 2 ** (attempt - 1), _MAX_DELAY)
                wait = backoff * (0.5 + self._rand())       # jitter: 0.5x–1.5x, decorrelates retries
                retry_after = _retry_after(exc)
                if retry_after is not None:
                    wait = max(wait, retry_after)
                if self.slow:
                    # The pacing gate enforces the wait on the next request.
                    self._next = max(self._next, self._clock() + wait)
                else:
                    await self._sleep(wait)

    async def _embed_group(self, texts: list[str], space: str) -> list[list[float]]:
        """Embed one request-sized group; on transient exhaustion split it and retry smaller.

        A hiccup that outlasts one group's retry budget often clears during the
        next, smaller attempts — and if a single text is the problem, splitting
        isolates it instead of failing every record in the group. Fatal errors
        (bad key, rejected request) are not split: smaller requests would fail
        the same way.
        """
        try:
            return await self._embed(texts, space, "document")
        except _TransientExhausted:
            if len(texts) <= 1:
                raise
            mid = len(texts) // 2
            left = await self._embed_group(texts[:mid], space)
            right = await self._embed_group(texts[mid:], space)
            return left + right

    async def embed_documents(self, texts: list[str], space: str) -> list[list[float]]:
        vectors: list[list[float]] = [[] for _ in texts]
        todo = list(range(len(texts)))
        while todo:
            cap = _SLOW_TOKENS if self.slow else _MAX_TOKENS
            done = 0
            try:
                for group in batches([texts[i] for i in todo], cap):
                    idx = [todo[j] for j in group]
                    got = await self._embed_group([texts[i] or " " for i in idx], space)
                    for i, v in zip(idx, got, strict=True):
                        vectors[i] = v
                    done += len(idx)
            except _Smaller:
                pass                            # reduced limits found: split what is left smaller
            todo = todo[done:]
        return vectors

    async def embed_query(self, text: str, space: str) -> list[float]:
        key = f"{space}:{hashlib.blake2b(text.encode(), digest_size=16).hexdigest()}"
        if key in self._queries:
            self._queries.move_to_end(key)
            return self._queries[key]
        try:
            vector = (await self._embed([text or " "], space, "query"))[0]
        except _Smaller:
            vector = (await self._embed([text or " "], space, "query"))[0]
        self._queries[key] = vector
        if len(self._queries) > 512:
            self._queries.popitem(last=False)
        return vector


class EmbeddingService:
    """Generates and caches text embeddings via Ollama (the local, single-space backend)."""

    def __init__(
        self,
        ollama: OllamaClient | None = None,
        cache: CacheManager | None = None,
    ) -> None:
        self._ollama = ollama
        self._cache = cache

    def _get_ollama(self) -> OllamaClient:
        if self._ollama is None:
            from oapw.core.ollama_client import get_ollama_client
            self._ollama = get_ollama_client()
        return self._ollama

    def _get_cache(self) -> CacheManager:
        if self._cache is None:
            from oapw.cache.manager import get_cache
            self._cache = get_cache()
        return self._cache

    def _cache_key(self, text: str) -> str:
        h = hashlib.blake2b(text.encode(), digest_size=16).hexdigest()
        return f"embed:{_EMBED_MODEL}:{h}"

    async def embed(self, text: str) -> list[float]:
        """Return the embedding vector for text, using L2 cache."""
        key = self._cache_key(text)
        cached = self._get_cache().get_llm(key)
        if cached and isinstance(cached, list):
            return cached
        from oapw.core.ollama_client import OllamaError
        piece = text
        for _ in range(4):
            try:
                vector = await self._get_ollama().embed(piece, model=_EMBED_MODEL)
                break
            except OllamaError as exc:
                # Dense text (tables, minified code) can hold more tokens than the model takes:
                # embed the first half instead of losing the whole chunk.
                if "context length" not in str(exc) or len(piece) < 200:
                    raise
                piece = piece[: len(piece) // 2]
        else:
            raise OllamaError("text too long to embed, even after shortening it")
        self._get_cache().set_llm(key, vector)
        return vector

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Embed multiple texts, using per-item cache."""
        results: list[list[float]] = []
        for text in texts:
            results.append(await self.embed(text))
        return results

    # The same interface as VoyageEmbeddings (one space: the space argument is ignored).
    async def embed_documents(self, texts: list[str], space: str = "text") -> list[list[float]]:
        return await self.embed_batch(texts)

    async def embed_query(self, text: str, space: str = "text") -> list[float]:
        return await self.embed(text)


_svc: EmbeddingService | None = None
_voyage: VoyageEmbeddings | None = None


def get_embedding_service() -> EmbeddingService:
    global _svc
    if _svc is None:
        _svc = EmbeddingService()
    return _svc


def get_voyage() -> VoyageEmbeddings:
    global _voyage
    if _voyage is None:
        _voyage = VoyageEmbeddings()
    return _voyage


def reset_embedding_service() -> None:
    global _svc, _voyage
    _svc = None
    _voyage = None
