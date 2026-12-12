"""Search by meaning: embedders, the vector index and VectorSearchStore."""

import json
import math
from collections.abc import Sequence
from typing import Any

import httpx
import pytest

from agentbridge import AgentBridge, AuthenticationError, ConfigurationError, Principal, SyncError
from agentbridge.connectors import MemoryConnector
from agentbridge.connectors.http import HttpConfig
from agentbridge.core.exceptions import ConnectorError
from agentbridge.retrieval import (
    HashingEmbedder,
    IndexEntry,
    InMemoryVectorIndex,
    SearchMode,
    VectorSearchStore,
    record_text,
)
from agentbridge.retrieval.http_embedder import OpenAICompatibleEmbedder
from agentbridge.storage.base import RecordQuery
from agentbridge.storage.memory import InMemoryStore
from tests.sample_data import T1, crm_records

INDIA_REP = Principal(id="agent-india", tags=frozenset({"sales-india"}))


class CountingEmbedder(HashingEmbedder):
    """A HashingEmbedder that remembers what it was asked to embed, and can fail."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[list[str]] = []
        self.fail = False
        self.closed = False

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self.fail:
            raise ConnectorError("embedding service is down")
        self.calls.append(list(texts))
        return await super().embed(texts)

    async def close(self) -> None:
        self.closed = True

    @property
    def embedded(self) -> int:
        return sum(len(call) for call in self.calls)


async def make_bridge(
    embedder: HashingEmbedder | None = None, mode: SearchMode = "hybrid"
) -> tuple[AgentBridge, MemoryConnector]:
    bridge = AgentBridge(tenant_id="acme", embedder=embedder or HashingEmbedder(), search_mode=mode)
    connector = MemoryConnector(crm_records(), name="crm")
    bridge.register(connector)
    await bridge.sync()
    return bridge, connector


def ids(records: Sequence[Any]) -> list[str]:
    return [r.source_id for r in records]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return math.fsum(x * y for x, y in zip(a, b, strict=True))


# The hashing embedder


def test_hashing_vectors_are_stable_and_of_length_one() -> None:
    embedder = HashingEmbedder(dimensions=64)

    vector = embedder.embed_one("Enterprise subscription")

    assert len(vector) == embedder.dimensions == 64
    assert embedder.name == "hashing-64"
    assert math.isclose(cosine(vector, vector), 1.0)
    assert vector == HashingEmbedder(dimensions=64).embed_one("enterprise   SUBSCRIPTION")


def test_hashing_matches_word_forms_and_typos_better_than_unrelated_words() -> None:
    embedder = HashingEmbedder()
    subscription = embedder.embed_one("subscription")

    assert cosine(subscription, embedder.embed_one("subscriptions")) > 0.5
    assert cosine(subscription, embedder.embed_one("subscripton")) > 0.3
    assert cosine(subscription, embedder.embed_one("warehouse")) < 0.12


def test_text_with_no_words_embeds_as_zeros() -> None:
    assert HashingEmbedder(dimensions=16).embed_one("the of , !") == [0.0] * 16


def test_hashing_dimensions_must_be_sensible() -> None:
    with pytest.raises(ValueError, match="at least 16"):
        HashingEmbedder(dimensions=4)


# The text that is embedded


async def test_record_text_reads_like_labelled_lines() -> None:
    bridge, _ = await make_bridge()
    contact = await bridge.get("crm:contact:p1")
    assert contact is not None

    text = record_text(contact)

    assert text.splitlines()[0] == "type: contact"
    assert "first name: Asha" in text
    assert "notes: Interested in the enterprise subscription" in text
    assert "p1" not in text.split()  # ids are noise to an embedding model
    assert record_text(contact, max_length=10) == text[:10]


async def test_record_text_includes_custom_fields() -> None:
    bridge = AgentBridge()
    bridge.register(
        MemoryConnector({"company": [{"id": "1", "name": "Acme", "Tier__c": "Gold"}]}, name="m")
    )
    await bridge.sync()
    company = await bridge.get("m:company:1")
    assert company is not None

    assert "tier c: Gold" in record_text(company)


# The vector index


def entry(record_id: str, vector: list[float], **overrides: Any) -> IndexEntry:
    values: dict[str, Any] = {
        "tenant_id": "t",
        "record_id": record_id,
        "vector": vector,
        "model": "m",
        "fingerprint": f"fp-{record_id}",
    }
    return IndexEntry(**{**values, **overrides})


@pytest.mark.parametrize("use_numpy", [True, False])
async def test_index_ranks_by_similarity_within_candidates_tenant_and_model(
    use_numpy: bool,
) -> None:
    index = InMemoryVectorIndex(use_numpy=use_numpy)
    await index.upsert(
        [
            entry("a", [1.0, 0.0]),
            entry("b", [0.6, 0.8]),
            entry("c", [0.0, 1.0]),
            entry("other-tenant", [1.0, 0.0], tenant_id="u"),
            entry("other-model", [1.0, 0.0], model="n"),
        ]
    )

    found = await index.search([1.0, 0.0], tenant_id="t", model="m")
    narrowed = await index.search([1.0, 0.0], tenant_id="t", model="m", candidates=["b", "c"])
    close = await index.search([1.0, 0.0], tenant_id="t", model="m", min_similarity=0.5)

    assert [(r, round(s, 4)) for r, s in found] == [("a", 1.0), ("b", 0.6), ("c", 0.0)]
    assert [r for r, _ in narrowed] == ["b", "c"]
    assert [r for r, _ in close] == ["a", "b"]
    assert len(index) == 5


async def test_index_deletes_and_reports_fingerprints() -> None:
    index = InMemoryVectorIndex()
    await index.upsert([entry("a", [1.0, 0.0]), entry("b", [0.0, 1.0])])

    await index.delete(["a", "missing"], tenant_id="t")

    assert await index.fingerprints(["a", "b"], tenant_id="t") == {"b": "fp-b"}
    assert await index.search([1.0, 0.0], tenant_id="t", model="m") == [("b", 0.0)]


async def test_vectors_of_another_length_are_ignored() -> None:
    index = InMemoryVectorIndex()
    await index.upsert([entry("a", [1.0, 0.0, 0.0])])

    assert await index.search([1.0, 0.0], tenant_id="t", model="m") == []


# Searching


async def test_finds_records_by_word_forms_keyword_search_misses() -> None:
    keyword_bridge = AgentBridge(tenant_id="acme")
    keyword_bridge.register(MemoryConnector(crm_records(), name="crm"))
    await keyword_bridge.sync()
    bridge, _ = await make_bridge()

    assert await keyword_bridge.search("grocery retailer") == []
    assert ids(await bridge.search("grocery retailer")) == ["c2"]
    assert ids(await bridge.search("subscriptions")) == ["p1"]


async def test_hybrid_keeps_exact_word_matches_on_top() -> None:
    bridge, _ = await make_bridge()

    results = await bridge.search("Customers interested in enterprise subscription")

    assert ids(results)[:2] == ["p1", "d1"]


async def test_unrelated_queries_find_nothing() -> None:
    bridge, _ = await make_bridge()

    assert await bridge.search("zzzz qqqq") == []


async def test_semantic_mode_ranks_by_meaning_only() -> None:
    bridge, _ = await make_bridge(mode="semantic")

    results = await bridge.search("technology companies")

    assert ids(results) == ["c1", "c3"]


async def test_keyword_mode_searches_as_without_vectors() -> None:
    bridge, _ = await make_bridge(mode="keyword")

    assert await bridge.search("grocery retailer") == []
    assert ids(await bridge.search("enterprise subscription")) == ["p1", "d1"]


@pytest.mark.parametrize("mode", ["hybrid", "semantic"])
async def test_search_by_meaning_respects_access_tags(mode: SearchMode) -> None:
    bridge, _ = await make_bridge(mode=mode)

    everyone = await bridge.search("technology companies")
    india = await bridge.search("technology companies", principal=INDIA_REP)

    assert "c3" in ids(everyone)
    assert "c3" not in ids(india)
    assert "c1" in ids(india)


@pytest.mark.parametrize("mode", ["hybrid", "semantic"])
async def test_search_by_meaning_respects_filters_and_limit(mode: SearchMode) -> None:
    bridge, _ = await make_bridge(mode=mode)

    in_usa = await bridge.search("technology companies", filters={"country": "USA"})
    deals = await bridge.search("enterprise subscription", entity_type="deal")
    one = await bridge.search("technology companies", limit=1)

    assert ids(in_usa) == ["c3"]
    assert ids(deals) == ["d1"]
    assert len(one) == 1


async def test_listing_without_text_is_untouched() -> None:
    embedder = CountingEmbedder()
    bridge, _ = await make_bridge(embedder)
    embedded = embedder.embedded

    companies = await bridge.get_records("company", filters={"industry": "Technology"})

    assert set(ids(companies)) == {"c1", "c3"}
    assert embedder.embedded == embedded


async def test_a_failing_query_embedding_falls_back_to_keywords(
    caplog: pytest.LogCaptureFixture,
) -> None:
    embedder = CountingEmbedder()
    bridge, _ = await make_bridge(embedder)
    embedder.fail = True

    results = await bridge.search("enterprise subscription")

    assert ids(results) == ["p1", "d1"]
    assert "searching by keywords only" in caplog.text


async def test_repeated_queries_are_embedded_once() -> None:
    embedder = CountingEmbedder()
    bridge, _ = await make_bridge(embedder)
    before = len(embedder.calls)

    await bridge.search("technology companies")
    await bridge.search("technology companies")

    assert len(embedder.calls) == before + 1


# Keeping vectors in step with records


async def test_unchanged_records_are_not_embedded_again() -> None:
    embedder = CountingEmbedder()
    bridge, connector = await make_bridge(embedder)
    assert embedder.embedded == 5

    await bridge.sync(full=True)
    assert embedder.embedded == 5

    connector.put("company", {"id": "c2", "name": "Northwind Groceries", "updated_at": T1})
    await bridge.sync()
    assert embedder.embedded == 6
    assert ids(await bridge.search("groceries", entity_type="company")) == ["c2"]


async def test_nothing_is_saved_when_embedding_fails() -> None:
    embedder = CountingEmbedder()
    embedder.fail = True
    bridge = AgentBridge(tenant_id="acme", embedder=embedder)
    bridge.register(MemoryConnector(crm_records(), name="crm"))

    with pytest.raises(SyncError):
        await bridge.sync()

    assert await bridge.get_records() == []


async def test_deleted_records_leave_the_index() -> None:
    embedder = CountingEmbedder()
    bridge, connector = await make_bridge(embedder)
    store = bridge.store
    assert isinstance(store, VectorSearchStore)

    connector.put("company", {"id": "c2", "deleted": True, "updated_at": T1})
    await bridge.sync()

    assert await store.index.fingerprints(["crm:company:c2"], tenant_id="acme") == {}
    assert "c2" not in ids(await bridge.search("grocery retailer"))


async def test_reindex_embeds_everything_again() -> None:
    embedder = CountingEmbedder()
    bridge, _ = await make_bridge(embedder)
    store = bridge.store
    assert isinstance(store, VectorSearchStore)

    count = await store.reindex(tenant_id="acme")

    assert count == 5
    assert embedder.embedded == 10


async def test_records_saved_before_vectors_are_found_after_reindexing() -> None:
    plain = InMemoryStore()
    keyword_bridge = AgentBridge(tenant_id="acme", store=plain)
    keyword_bridge.register(MemoryConnector(crm_records(), name="crm"))
    await keyword_bridge.sync()
    store = VectorSearchStore(plain, HashingEmbedder())

    before = await store.query(RecordQuery(tenant_id="acme", text="grocery retailer"))
    await store.reindex(tenant_id="acme")
    after = await store.query(RecordQuery(tenant_id="acme", text="grocery retailer"))

    assert before == []
    assert ids(after) == ["c2"]


async def test_embedding_is_batched() -> None:
    embedder = CountingEmbedder()
    store = VectorSearchStore(InMemoryStore(), embedder, embed_batch_size=2)
    bridge = AgentBridge(tenant_id="acme", store=store)
    bridge.register(MemoryConnector(crm_records(), name="crm"))

    await bridge.sync()

    assert all(len(call) <= 2 for call in embedder.calls)
    assert embedder.embedded == 5


async def test_an_embedder_returning_the_wrong_number_of_vectors_is_caught() -> None:
    class Broken(HashingEmbedder):
        async def embed(self, texts: Sequence[str]) -> list[list[float]]:
            return []

    store = VectorSearchStore(InMemoryStore(), Broken())
    bridge, _ = await make_bridge()
    records = await bridge.get_records()

    with pytest.raises(ConfigurationError, match="returned 0 vectors for 5 texts"):
        await store.upsert(records)


async def test_closing_closes_the_embedder() -> None:
    embedder = CountingEmbedder()
    bridge, _ = await make_bridge(embedder)

    await bridge.close()

    assert embedder.closed


def test_settings_are_checked() -> None:
    with pytest.raises(ConfigurationError, match="search mode"):
        VectorSearchStore(InMemoryStore(), HashingEmbedder(), mode="fuzzy")  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="embed_batch_size"):
        VectorSearchStore(InMemoryStore(), HashingEmbedder(), embed_batch_size=0)


def test_min_similarity_defaults_to_the_embedders_suggestion() -> None:
    assert VectorSearchStore(InMemoryStore(), HashingEmbedder()).min_similarity == 0.12
    assert (
        VectorSearchStore(InMemoryStore(), HashingEmbedder(), min_similarity=0.5).min_similarity
        == 0.5
    )


# Embedding APIs


class FakeEmbeddingsAPI:
    """Answers like an OpenAI-style embeddings endpoint, in reverse order."""

    def __init__(self, status: int = 200, body: Any = None) -> None:
        self.requests: list[httpx.Request] = []
        self.status = status
        self.body = body

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200 or self.body is not None:
            return httpx.Response(self.status, json=self.body or {"error": {"message": "no"}})
        texts = json.loads(request.content)["input"]
        data = [
            {"object": "embedding", "index": i, "embedding": [float(len(text)), 1.0, 0.0]}
            for i, text in enumerate(texts)
        ]
        return httpx.Response(200, json={"object": "list", "data": list(reversed(data))})

    def sent(self, n: int = 0) -> dict[str, Any]:
        result: dict[str, Any] = json.loads(self.requests[n].content)
        return result


def api_embedder(api: FakeEmbeddingsAPI, **options: Any) -> OpenAICompatibleEmbedder:
    return OpenAICompatibleEmbedder(
        "text-embedding-3-small",
        api_key=options.pop("api_key", " sk-test\n"),
        transport=httpx.MockTransport(api),
        config=HttpConfig(max_retries=0),
        **options,
    )


async def test_api_embedder_sends_texts_and_reads_vectors_in_order() -> None:
    api = FakeEmbeddingsAPI()
    embedder = api_embedder(api)

    vectors = await embedder.embed(["abc", "", "abcdefg"])

    request = api.requests[0]
    assert str(request.url) == "https://api.openai.com/v1/embeddings"
    assert request.headers["Authorization"] == "Bearer sk-test"
    assert api.sent() == {
        "model": "text-embedding-3-small",
        "input": ["abc", " ", "abcdefg"],
        "encoding_format": "float",
    }
    assert [round(v[0] / v[1], 3) for v in vectors] == [3.0, 1.0, 7.0]  # in the asked order
    assert all(math.isclose(cosine(v, v), 1.0) for v in vectors)
    assert embedder.dimensions == 3
    assert embedder.name == "text-embedding-3-small"


async def test_api_embedder_batches_and_asks_for_shorter_vectors() -> None:
    api = FakeEmbeddingsAPI()
    embedder = api_embedder(api, batch_size=2, dimensions=3)

    vectors = await embedder.embed(["a", "b", "c"])

    assert len(vectors) == 3
    assert [len(api.sent(n)["input"]) for n in range(2)] == [2, 1]
    assert api.sent()["dimensions"] == 3
    assert embedder.name == "text-embedding-3-small@3"


async def test_local_servers_need_no_key() -> None:
    api = FakeEmbeddingsAPI()
    embedder = OpenAICompatibleEmbedder(
        "nomic-embed-text",
        base_url="http://localhost:11434/v1",
        transport=httpx.MockTransport(api),
    )

    await embedder.embed(["hello"])

    assert str(api.requests[0].url) == "http://localhost:11434/v1/embeddings"
    assert "Authorization" not in api.requests[0].headers


async def test_vector_length_is_known_after_the_first_answer() -> None:
    embedder = api_embedder(FakeEmbeddingsAPI())

    with pytest.raises(ConfigurationError, match="known after the first embedding"):
        _ = embedder.dimensions


@pytest.mark.parametrize(
    ("api", "error", "message"),
    [
        (FakeEmbeddingsAPI(status=401), AuthenticationError, "returned 401"),
        (FakeEmbeddingsAPI(body={"data": []}), ConnectorError, "0 embeddings for 1 texts"),
        (FakeEmbeddingsAPI(body={"data": [{"index": 0}]}), ConnectorError, "without an embedding"),
    ],
)
async def test_api_failures_are_reported(
    api: FakeEmbeddingsAPI, error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        await api_embedder(api).embed(["hello"])


async def test_vectors_of_a_changed_length_are_rejected() -> None:
    api = FakeEmbeddingsAPI()
    embedder = api_embedder(api)
    await embedder.embed(["one"])
    api.body = {"data": [{"index": 0, "embedding": [1.0, 0.0]}]}

    with pytest.raises(ConnectorError, match="returned 2 numbers, expected 3"):
        await embedder.embed(["two"])


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"model": " "}, "model name is empty"),
        ({"base_url": "http://embeddings.example.com/v1"}, "must use https"),
        ({"batch_size": 0}, "batch_size"),
        ({"dimensions": 0}, "dimensions"),
    ],
)
def test_api_embedder_settings_are_checked(options: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        OpenAICompatibleEmbedder(**{"model": "m", **options})


async def test_a_bridge_can_search_through_an_embeddings_api() -> None:
    api = FakeEmbeddingsAPI()
    embedder = api_embedder(api)
    bridge = AgentBridge(tenant_id="acme", embedder=embedder, search_mode="semantic")
    bridge.register(MemoryConnector(crm_records(), name="crm"))
    await bridge.sync()

    results = await bridge.search("anything")

    assert len(results) == 5  # the fake's vectors are all alike
    await bridge.close()
