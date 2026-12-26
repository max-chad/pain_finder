import logging
import math
import re
import hashlib
import sys
from typing import Any

import httpx

from budget import BudgetCapReachedError, BudgetGuard, UsageAccountingError, admit_budget, model_rates, record_provider_usage
from openrouter import read_provider_payload

try:
    from sentence_transformers import SentenceTransformer  # type: ignore[import-untyped]
except Exception:  # ImportError or any init-time failure
    SentenceTransformer = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

_DEFAULT_EMBED_BASE_URLS = {
    "openrouter": "https://openrouter.ai/api/v1/embeddings",
    "codex": "https://api.openai.com/v1/embeddings",
    "openai": "https://api.openai.com/v1/embeddings",
}
_EMBED_DIM = 96  # bag-of-words fallback dimension (matches clusterer.py)
_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
MAX_EMBED_RESPONSE_BYTES = 2_000_000


def _coerce_embedding_vector(value: Any) -> list[float]:
    if not isinstance(value, list) or not value:
        raise ValueError("embedding must be a non-empty numeric list")
    vector: list[float] = []
    for item in value:
        if not isinstance(item, int | float):
            raise ValueError("embedding must contain only numeric values")
        parsed = float(item)
        if not math.isfinite(parsed):
            raise ValueError("embedding values must be finite")
        vector.append(parsed)
    norm = math.sqrt(sum(item * item for item in vector))
    if norm == 0:
        raise ValueError("embedding vector must not be zero")
    return [item / norm for item in vector]


def _embed_url_for_provider(provider: str, api_base: str) -> str:
    normalized = provider.strip().lower() or "openrouter"
    if api_base:
        normalized_base = api_base.rstrip("/")
        if normalized_base.endswith("/embeddings"):
            return normalized_base
        return f"{normalized_base}/embeddings"
    return _DEFAULT_EMBED_BASE_URLS.get(normalized, _DEFAULT_EMBED_BASE_URLS["openai"])


async def _provider_embed_raw(
    *,
    api_key: str,
    model: str,
    text: str,
    provider: str,
    api_base: str = "",
    max_response_bytes: int = MAX_EMBED_RESPONSE_BYTES,
    budget_guard: BudgetGuard | None = None,
    pricing_map: dict[str, dict[str, float]] | None = None,
) -> list[float]:
    """POST to the configured embeddings endpoint. Raises on non-200 or parse failure."""
    url = _embed_url_for_provider(provider, api_base)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if provider.strip().lower() == "openrouter":
        headers.update(
            {
                "HTTP-Referer": "https://github.com/max-chad/pain_finder",
                "X-Title": "pain_finder",
            }
        )

    max_response_bytes = max(1, max_response_bytes)
    rates = model_rates(budget_guard, pricing_map, model=model, provider=provider, embedding=True)
    async with await admit_budget(budget_guard, "embed"), httpx.AsyncClient(timeout=30) as client:
        async with client.stream(
            "POST",
            url,
            headers=headers,
            json={"model": model, "input": text},
        ) as response:
            payload = await read_provider_payload(response, max_response_bytes)
        if budget_guard is not None:
            usage = payload.get("usage") if isinstance(payload, dict) else None
            if not isinstance(usage, dict):
                usage = {}
            await record_provider_usage(
                budget_guard,
                rates=rates,
                prompt_tokens=usage.get("prompt_tokens", usage.get("input_tokens", usage.get("total_tokens"))),
                completion_tokens=0,
                prompt_text=text,
                completion_text="",
                model=model,
                operation="embed",
                provider=provider,
                request_path=url,
                prompt_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                candidate_stage="dedup",
            )
    if not isinstance(payload, dict):
        raise ValueError("Invalid embedding response")
    return _coerce_embedding_vector(payload["data"][0]["embedding"])


def _bow_embed(text: str) -> list[float]:
    """96-dim L2-normalised hash-based bag-of-words. Never raises."""
    vector = [0.0] * _EMBED_DIM
    for token in _TOKEN_RE.findall(text.lower()):
        vector[_stable_token_bucket(token, _EMBED_DIM)] += 1.0
    norm = math.sqrt(sum(v * v for v in vector))
    if norm == 0:
        return vector
    return [v / norm for v in vector]


def _stable_token_bucket(token: str, dim: int) -> int:
    digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") % dim


class Embedder:
    """Three-tier embedding with graceful fallback.

    Priority: configured API provider → sentence-transformers (local) → bag-of-words.
    A budget block leaves the row for a later backfill with the configured model.
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        provider: str = "openrouter",
        api_base: str = "",
        max_response_bytes: int = MAX_EMBED_RESPONSE_BYTES,
        budget_guard: BudgetGuard | None = None,
        pricing_map: dict[str, dict[str, float]] | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._provider = provider.strip().lower() or "openrouter"
        self._api_base = api_base.strip()
        self._max_response_bytes = max(1, max_response_bytes)
        self._budget_guard = budget_guard
        self._pricing_map = pricing_map
        self._st_model: Any = None  # lazy-loaded SentenceTransformer instance

    async def embed(self, text: str) -> list[float]:
        """Fall back on provider failures and propagate explicit budget blocks."""
        if self._provider in {"bow", "hash", "disabled", "none"}:
            return _bow_embed(text)

        try:
            return await _provider_embed_raw(
                api_key=self._api_key,
                model=self._model,
                text=text,
                provider=self._provider,
                api_base=self._api_base,
                max_response_bytes=self._max_response_bytes,
                budget_guard=self._budget_guard,
                pricing_map=self._pricing_map,
            )
        except (BudgetCapReachedError, UsageAccountingError):
            raise
        except Exception as exc:
            logger.warning("Provider embed failed (%s), trying sentence-transformers", type(exc).__name__)

        try:
            return self._st_embed(text)
        except Exception as exc:
            logger.warning("sentence-transformers embed failed (%s), using bag-of-words", type(exc).__name__)

        return _bow_embed(text)

    def _st_embed(self, text: str) -> list[float]:
        """Lazy-load SentenceTransformer and encode text. Raises if not installed."""
        if sys.modules.get("sentence_transformers") is None:
            raise ImportError("sentence-transformers is not installed")
        if SentenceTransformer is None:
            raise ImportError("sentence-transformers is not installed")
        if self._st_model is None:
            self._st_model = SentenceTransformer("all-MiniLM-L6-v2")
        return _coerce_embedding_vector(self._st_model.encode(text).tolist())
