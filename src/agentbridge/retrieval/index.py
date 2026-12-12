"""Where record vectors are kept, and how the nearest ones are found."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import Collection, Sequence
from dataclasses import dataclass

try:  # Optional: makes comparing many vectors much faster.
    import numpy as np
except ModuleNotFoundError:  # pragma: no cover - exercised by forcing use_numpy=False
    np = None  # type: ignore[assignment]


@dataclass(frozen=True)
class IndexEntry:
    tenant_id: str
    record_id: str
    vector: Sequence[float]
    """Of length 1, so a dot product is the cosine similarity."""
    model: str
    """The embedder that made it; vectors from different models aren't compared."""
    fingerprint: str
    """Identifies the text that was embedded, to skip re-embedding unchanged records."""


class VectorIndex(ABC):
    """Keeps one vector per record and finds those nearest to a query vector."""

    @abstractmethod
    async def upsert(self, entries: Sequence[IndexEntry]) -> None: ...

    @abstractmethod
    async def delete(self, record_ids: Sequence[str], *, tenant_id: str) -> None: ...

    @abstractmethod
    async def fingerprints(self, record_ids: Sequence[str], *, tenant_id: str) -> dict[str, str]:
        """The fingerprint stored for each of these records that has one."""

    @abstractmethod
    async def search(
        self,
        vector: Sequence[float],
        *,
        tenant_id: str,
        model: str,
        candidates: Collection[str] | None = None,
        min_similarity: float = 0.0,
        limit: int = 100,
    ) -> list[tuple[str, float]]:
        """``(record_id, similarity)`` pairs, most similar first.

        Args:
            candidates: Only consider these record ids, e.g. those passing filters and
                access checks. ``None`` considers every record of the tenant.
        """

    async def close(self) -> None:
        """Release connections and other resources."""


class InMemoryVectorIndex(VectorIndex):
    """Keeps vectors in process memory and compares the query with every candidate.

    Exact, and fast enough for tens of thousands of records, especially with numpy
    installed. Like ``InMemoryStore``, it's lost when the process exits.

    Args:
        use_numpy: Compare with numpy when it's installed. Off, it uses plain Python.
    """

    def __init__(self, *, use_numpy: bool = True) -> None:
        self._entries: dict[tuple[str, str], IndexEntry] = {}
        self._use_numpy = use_numpy and np is not None
        self._arrays: dict[tuple[str, str], np.ndarray] = {}  # numpy copies, made once

    async def upsert(self, entries: Sequence[IndexEntry]) -> None:
        for entry in entries:
            key = (entry.tenant_id, entry.record_id)
            self._entries[key] = entry
            if self._use_numpy:
                self._arrays[key] = np.asarray(entry.vector, dtype=np.float32)

    async def delete(self, record_ids: Sequence[str], *, tenant_id: str) -> None:
        for record_id in record_ids:
            self._entries.pop((tenant_id, record_id), None)
            self._arrays.pop((tenant_id, record_id), None)

    async def fingerprints(self, record_ids: Sequence[str], *, tenant_id: str) -> dict[str, str]:
        found = {}
        for record_id in record_ids:
            entry = self._entries.get((tenant_id, record_id))
            if entry is not None:
                found[record_id] = entry.fingerprint
        return found

    async def search(
        self,
        vector: Sequence[float],
        *,
        tenant_id: str,
        model: str,
        candidates: Collection[str] | None = None,
        min_similarity: float = 0.0,
        limit: int = 100,
    ) -> list[tuple[str, float]]:
        if candidates is not None:
            entries = [
                entry
                for record_id in candidates
                if (entry := self._entries.get((tenant_id, record_id))) is not None
            ]
        else:
            entries = [e for (tenant, _), e in self._entries.items() if tenant == tenant_id]
        entries = [e for e in entries if e.model == model and len(e.vector) == len(vector)]
        if not entries:
            return []
        scores = self._similarities(vector, entries)
        ranked = sorted(
            ((e.record_id, s) for e, s in zip(entries, scores, strict=True) if s >= min_similarity),
            key=lambda pair: pair[1],
            reverse=True,
        )
        return ranked[:limit]

    def __len__(self) -> int:
        return len(self._entries)

    def _similarities(self, vector: Sequence[float], entries: list[IndexEntry]) -> list[float]:
        if self._use_numpy:
            matrix = np.stack([self._arrays[(e.tenant_id, e.record_id)] for e in entries])
            return [float(s) for s in matrix @ np.asarray(vector, dtype=np.float32)]
        return [math.fsum(a * b for a, b in zip(e.vector, vector, strict=True)) for e in entries]
