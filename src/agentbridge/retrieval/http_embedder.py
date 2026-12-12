"""Embeddings from any service that speaks the OpenAI embeddings API.

That includes OpenAI itself, and also local and self-hosted servers such as
Ollama, vLLM and LM Studio, so text can stay on your own machines. Needs httpx:
``pip install agentbridge[vector]``.

https://platform.openai.com/docs/api-reference/embeddings/create
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from agentbridge.connectors.http import HttpClient, HttpConfig, StaticTokenAuth
from agentbridge.core.exceptions import ConfigurationError, ConnectorError
from agentbridge.retrieval.embedders import normalize

if TYPE_CHECKING:
    import httpx


class _NoAuth:
    """For local servers that need no key."""

    async def headers(self) -> Mapping[str, str]:
        return {}


class _EmbeddingsClient(HttpClient):
    vendor = "Embeddings API"


class OpenAICompatibleEmbedder:
    """Embeds texts by calling ``POST {base_url}/embeddings``.

    ::

        OpenAICompatibleEmbedder("text-embedding-3-small", api_key=os.environ["OPENAI_API_KEY"])
        OpenAICompatibleEmbedder("nomic-embed-text", base_url="http://localhost:11434/v1")

    Args:
        model: The embedding model's name at the service.
        api_key: Sent as a bearer token. Leave out for local servers that need none.
        base_url: The API's address, up to and including ``/v1``.
        dimensions: Ask for shorter vectors, for models that support it. Otherwise
            the length is learnt from the first answer.
        batch_size: Texts per request.
        config: Timeouts and retry settings; its ``base_url`` is ignored.
        transport: Replaces the network layer; tests pass an ``httpx.MockTransport``.
    """

    suggested_min_similarity = 0.25
    """A starting point for models like OpenAI's text-embedding-3; tune it for yours."""

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        base_url: str = "https://api.openai.com/v1",
        dimensions: int | None = None,
        batch_size: int = 64,
        config: HttpConfig | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not model.strip():
            raise ConfigurationError("embedding model name is empty")
        if batch_size < 1:
            raise ConfigurationError("batch_size must be at least 1")
        if dimensions is not None and dimensions < 1:
            raise ConfigurationError("dimensions must be at least 1")
        settings = {**_settings(config), "base_url": base_url}
        self.model = model.strip()
        self._requested_dimensions = dimensions
        self._dimensions = dimensions
        self._batch_size = batch_size
        self._client = _EmbeddingsClient(
            StaticTokenAuth(api_key) if api_key else _NoAuth(),
            config=HttpConfig(**settings),
            transport=transport,
        )

    @property
    def name(self) -> str:
        suffix = f"@{self._requested_dimensions}" if self._requested_dimensions else ""
        return f"{self.model}{suffix}"

    @property
    def dimensions(self) -> int:
        if self._dimensions is None:
            raise ConfigurationError(
                f"the length of {self.model}'s vectors is known after the first embedding"
            )
        return self._dimensions

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            vectors += await self._embed_batch(texts[start : start + self._batch_size])
        return vectors

    async def close(self) -> None:
        await self._client.close()

    async def _embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        body: dict[str, Any] = {
            "model": self.model,
            # Some servers reject empty strings; a space embeds as "nothing".
            "input": [text or " " for text in texts],
            "encoding_format": "float",
        }
        if self._requested_dimensions is not None:
            body["dimensions"] = self._requested_dimensions
        # Reading embeddings changes nothing, so it is safe to retry.
        answer = await self._client.post("/embeddings", json=body, idempotent=True)
        items = answer.get("data")
        if not isinstance(items, list) or len(items) != len(texts):
            raise ConnectorError(
                f"Embeddings API returned {len(items) if isinstance(items, list) else 'no'} "
                f"embeddings for {len(texts)} texts"
            )
        ordered = sorted(
            items, key=lambda item: item.get("index", 0) if isinstance(item, dict) else 0
        )
        vectors = []
        for item in ordered:
            vector = item.get("embedding") if isinstance(item, dict) else None
            if not isinstance(vector, list) or not vector:
                raise ConnectorError("Embeddings API returned an item without an embedding")
            if self._dimensions is None:
                self._dimensions = len(vector)
            elif len(vector) != self._dimensions:
                raise ConnectorError(
                    f"Embeddings API returned {len(vector)} numbers, expected {self._dimensions}"
                )
            vectors.append(normalize([float(x) for x in vector]))
        return vectors


def _settings(config: HttpConfig | None) -> dict[str, Any]:
    if config is None:
        return {}
    return {
        "timeout": config.timeout,
        "max_retries": config.max_retries,
        "backoff_base": config.backoff_base,
        "backoff_max": config.backoff_max,
        "rate_limit_wait": config.rate_limit_wait,
        "max_retry_wait": config.max_retry_wait,
    }
