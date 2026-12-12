"""Search by meaning, added to any store.

``VectorSearchStore`` wraps a store. When records are saved it embeds them, and
when a query has text it ranks the records that pass the query's filters and
access checks by how close their meaning is to the text. Exact filtering and
permissions stay with the wrapped store, so vectors can never surface a record
the asker may not read.
"""

from __future__ import annotations

import hashlib
import logging
import sys
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from typing import Literal

from agentbridge.core.exceptions import AgentBridgeError, ConfigurationError
from agentbridge.normalization.models import Record
from agentbridge.retrieval.embedders import Embedder
from agentbridge.retrieval.index import IndexEntry, InMemoryVectorIndex, VectorIndex
from agentbridge.retrieval.text import record_text
from agentbridge.storage.base import BaseStore, RecordQuery

logger = logging.getLogger(__name__)

SearchMode = Literal["hybrid", "semantic", "keyword"]

_ALL = sys.maxsize
_RRF_K = 60  # The usual constant for reciprocal rank fusion; damps the top ranks' lead.
_QUERY_CACHE_SIZE = 256


class VectorSearchStore(BaseStore):
    """A store whose text search understands meaning, not just matching words.

    ::

        store = VectorSearchStore(InMemoryStore(), HashingEmbedder())
        bridge = AgentBridge(store=store)   # or AgentBridge(embedder=HashingEmbedder())

    Search modes:

    - ``hybrid`` (default): meaning and keywords combined by reciprocal rank fusion,
      so exact names and ids still win while paraphrases are found too.
    - ``semantic``: meaning only.
    - ``keyword``: the wrapped store's own keyword search, as without this wrapper.

    Records are embedded when saved, so a sync pays for embedding once, and records
    whose text hasn't changed since they were last embedded are skipped. If the
    embedder fails while saving, nothing is saved, so the sync reports the error and
    the next sync tries again. If it fails while searching, the search falls back to
    keywords rather than failing the agent.

    Args:
        store: Holds the records and does the filtering, access checks and keywords.
        embedder: Turns text into vectors.
        index: Holds the vectors. Defaults to an ``InMemoryVectorIndex``.
        mode: How text queries are ranked.
        min_similarity: Leave out records less similar than this to the query in
            meaning. Defaults to the embedder's ``suggested_min_similarity``, else 0.
        embed_batch_size: Records embedded per call to the embedder.
    """

    def __init__(
        self,
        store: BaseStore,
        embedder: Embedder,
        *,
        index: VectorIndex | None = None,
        mode: SearchMode = "hybrid",
        min_similarity: float | None = None,
        embed_batch_size: int = 64,
    ) -> None:
        if mode not in ("hybrid", "semantic", "keyword"):
            raise ConfigurationError(f"unknown search mode {mode!r}")
        if embed_batch_size < 1:
            raise ConfigurationError("embed_batch_size must be at least 1")
        self.store = store
        self.embedder = embedder
        self.index = index or InMemoryVectorIndex()
        self.mode: SearchMode = mode
        self.min_similarity = (
            min_similarity
            if min_similarity is not None
            else float(getattr(embedder, "suggested_min_similarity", 0.0))
        )
        self._batch_size = embed_batch_size
        self._query_vectors: OrderedDict[tuple[str, str], list[float]] = OrderedDict()

    # Writing

    async def upsert(self, records: Sequence[Record]) -> None:
        # Embed before saving anything, so a failure leaves store and index in step.
        entries = await self._entries_to_embed(records)
        await self.store.upsert(records)
        await self.index.upsert(entries)

    async def delete(self, record_ids: Sequence[str], *, tenant_id: str) -> None:
        await self.store.delete(record_ids, tenant_id=tenant_id)
        await self.index.delete(record_ids, tenant_id=tenant_id)

    async def reindex(self, *, tenant_id: str) -> int:
        """Embed every record of a tenant again, e.g. after changing the embedder.
        Returns how many were embedded."""
        records = await self.store.query(RecordQuery(tenant_id=tenant_id, limit=_ALL))
        entries = await self._entries_to_embed(records, force=True)
        await self.index.upsert(entries)
        return len(entries)

    # Reading

    async def get(self, record_id: str, *, tenant_id: str) -> Record | None:
        return await self.store.get(record_id, tenant_id=tenant_id)

    async def query(self, query: RecordQuery) -> list[Record]:
        if not query.text or self.mode == "keyword":
            return await self.store.query(query)
        try:
            vector = await self._query_vector(query.text)
        except AgentBridgeError as exc:
            logger.warning("searching by keywords only, as embedding the query failed: %s", exc)
            return await self.store.query(query)

        # Everything that passes the filters and access checks, in no particular order.
        candidates = {
            record.id: record
            for record in await self.store.query(replace(query, text=None, limit=_ALL))
        }
        by_meaning = await self.index.search(
            vector,
            tenant_id=query.tenant_id,
            model=self.embedder.name,
            candidates=candidates.keys(),
            min_similarity=self.min_similarity,
            limit=_ALL,
        )
        if self.mode == "semantic":
            return [candidates[record_id] for record_id, _ in by_meaning[: query.limit]]

        by_words = await self.store.query(replace(query, limit=_ALL))
        scores: dict[str, float] = {}
        for ranking in ([r.id for r in by_words], [record_id for record_id, _ in by_meaning]):
            for rank, record_id in enumerate(ranking):
                scores[record_id] = scores.get(record_id, 0.0) + 1.0 / (_RRF_K + rank + 1)
        ranked = sorted(scores, key=lambda record_id: scores[record_id], reverse=True)
        return [candidates[r] for r in ranked if r in candidates][: query.limit]

    async def get_cursor(self, key: str) -> datetime | None:
        return await self.store.get_cursor(key)

    async def set_cursor(self, key: str, value: datetime) -> None:
        await self.store.set_cursor(key, value)

    async def close(self) -> None:
        await self.store.close()
        await self.index.close()
        closer = getattr(self.embedder, "close", None)
        if closer is not None:
            await closer()

    # Helpers

    async def _entries_to_embed(
        self, records: Sequence[Record], *, force: bool = False
    ) -> list[IndexEntry]:
        model = self.embedder.name
        pending: list[tuple[Record, str, str]] = []
        by_tenant: dict[str, list[Record]] = {}
        for record in records:
            by_tenant.setdefault(record.metadata.tenant_id, []).append(record)
        for tenant_id, tenant_records in by_tenant.items():
            known = (
                {}
                if force
                else await self.index.fingerprints(
                    [r.id for r in tenant_records], tenant_id=tenant_id
                )
            )
            for record in tenant_records:
                text = record_text(record)
                fingerprint = _fingerprint(model, text)
                if known.get(record.id) != fingerprint:
                    pending.append((record, text, fingerprint))

        entries = []
        for start in range(0, len(pending), self._batch_size):
            batch = pending[start : start + self._batch_size]
            vectors = await self.embedder.embed([text for _, text, _ in batch])
            if len(vectors) != len(batch):
                raise ConfigurationError(
                    f"embedder {model} returned {len(vectors)} vectors for {len(batch)} texts"
                )
            entries += [
                IndexEntry(
                    tenant_id=record.metadata.tenant_id,
                    record_id=record.id,
                    vector=vector,
                    model=model,
                    fingerprint=fingerprint,
                )
                for (record, _, fingerprint), vector in zip(batch, vectors, strict=True)
            ]
        return entries

    async def _query_vector(self, text: str) -> list[float]:
        """Agents often repeat a question, so recent query vectors are kept."""
        key = (self.embedder.name, text)
        cached = self._query_vectors.get(key)
        if cached is not None:
            self._query_vectors.move_to_end(key)
            return cached
        vector = (await self.embedder.embed([text]))[0]
        self._query_vectors[key] = vector
        if len(self._query_vectors) > _QUERY_CACHE_SIZE:
            self._query_vectors.popitem(last=False)
        return vector


def _fingerprint(model: str, text: str) -> str:
    return hashlib.sha256(f"{model}\n{text}".encode()).hexdigest()
