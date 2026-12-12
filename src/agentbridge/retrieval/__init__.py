"""Search by meaning: embedders, vector indexes, and a store wrapper that uses them.

``OpenAICompatibleEmbedder`` needs httpx and lives in
``agentbridge.retrieval.http_embedder``, so importing this package needs nothing extra.
"""

from agentbridge.retrieval.embedders import Embedder, HashingEmbedder
from agentbridge.retrieval.index import IndexEntry, InMemoryVectorIndex, VectorIndex
from agentbridge.retrieval.store import SearchMode, VectorSearchStore
from agentbridge.retrieval.text import record_text

__all__ = [
    "Embedder",
    "HashingEmbedder",
    "InMemoryVectorIndex",
    "IndexEntry",
    "SearchMode",
    "VectorIndex",
    "VectorSearchStore",
    "record_text",
]
