"""Embedders turn text into vectors, so records can be found by meaning.

AgentBridge doesn't choose a model: pass any object with ``name``, ``dimensions``
and an async ``embed`` method. ``HashingEmbedder`` needs nothing installed and no
network; ``OpenAICompatibleEmbedder`` (in ``http_embedder``) calls an embeddings API.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

_WORD = re.compile(r"\w+")
_STOPWORDS = frozenset(
    "a an and are as at be by for from in is of on or that the to with who what which "
    "their them they this those these it its was were has have had do does did".split()
)


@runtime_checkable
class Embedder(Protocol):
    """Turns texts into vectors of ``dimensions`` numbers, one per text, in order."""

    @property
    def name(self) -> str:
        """Identifies the model. Vectors from different models are never compared, so
        changing it makes records be embedded again."""
        ...

    @property
    def dimensions(self) -> int: ...

    async def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class HashingEmbedder:
    """Embeds text by hashing its words and their three-letter pieces into a vector.

    Needs no model, no network and no extra packages, and gives the same vectors on
    every machine. Because it hashes word pieces, it matches different forms of a
    word ("subscription" and "subscriptions", "integrate" and "integration") and
    survives small typos, which plain keyword search doesn't. It does not understand
    synonyms ("customer" and "client"): for that, use a real embedding model.

    Args:
        dimensions: Vector length. More means fewer unrelated words share a slot.
    """

    suggested_min_similarity = 0.12
    """Below this, texts share little more than common word pieces. It is low because
    a short query shares only a few of a long record's features even when it matches."""

    def __init__(self, dimensions: int = 512) -> None:
        if dimensions < 16:
            raise ValueError("dimensions must be at least 16")
        self._dimensions = dimensions

    @property
    def name(self) -> str:
        return f"hashing-{self._dimensions}"

    @property
    def dimensions(self) -> int:
        return self._dimensions

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed_one(text) for text in texts]

    def embed_one(self, text: str) -> list[float]:
        vector = [0.0] * self._dimensions
        for word in _WORD.findall(text.lower()):
            if word in _STOPWORDS:
                continue
            self._add(vector, f"w:{word}", 1.0)
            padded = f"#{word}#"
            for start in range(len(padded) - 2):
                self._add(vector, f"g:{padded[start : start + 3]}", 0.5)
        return normalize(vector)

    def _add(self, vector: list[float], feature: str, weight: float) -> None:
        # A stable hash (Python's own hash() changes between runs) picks the slot and sign.
        digest = int.from_bytes(hashlib.blake2b(feature.encode(), digest_size=8).digest())
        sign = 1.0 if digest & 1 else -1.0
        vector[(digest >> 1) % self._dimensions] += sign * weight


def normalize(vector: Sequence[float]) -> list[float]:
    """Scale to length 1, so a dot product is the cosine similarity."""
    length = math.sqrt(math.fsum(x * x for x in vector))
    if length == 0 or not math.isfinite(length):
        return [0.0] * len(vector)
    return [x / length for x in vector]
