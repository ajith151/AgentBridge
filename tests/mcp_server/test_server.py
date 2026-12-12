"""MCP server tests: real MCP sessions against the server, in-process and over stdio."""

import asyncio
import sys
import textwrap
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, StdioServerParameters

from agentbridge import AgentBridge, AuthenticationError, ConfigurationError, Principal
from agentbridge.connectors import MemoryConnector
from agentbridge.mcp_server import SyncRunner, create_server, load_config, parse_config
from agentbridge.mcp_server.cli import main
from agentbridge.retrieval import VectorSearchStore
from tests.sample_data import T1, crm_records

AGENT = Principal(id="sales-agent-india")
US_AGENT = Principal(id="sales-agent-us", tags=frozenset({"sales-us"}))


async def call(client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return result.structured_content


async def call_error(client: Client, tool: str, **arguments: Any) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error
    return str(result.content[0].text)  # type: ignore[union-attr]


@pytest.fixture
def connect(bridge: AgentBridge) -> Callable[..., Any]:
    def build(principal: Any = AGENT, **options: Any) -> Client:
        return Client(create_server(bridge, principal=principal, **options))

    return build


# What agents are offered


async def test_offers_five_read_only_tools(connect: Callable[..., Client]) -> None:
    async with connect() as client:
        tools = (await client.list_tools()).tools

        assert {t.name for t in tools} == {
            "search_records",
            "get_records",
            "get_record",
            "get_related_records",
            "describe_data",
        }
        for tool in tools:
            assert tool.annotations is not None and tool.annotations.read_only_hint
            assert tool.description


async def test_tool_parameters_are_described_for_the_agent(connect: Callable[..., Client]) -> None:
    async with connect() as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}

        search = tools["search_records"].input_schema
        assert search["required"] == ["query"]
        assert "description" in search["properties"]["filters"]
        assert search["properties"]["limit"]["maximum"] == 100


# Searching and listing


async def test_search_finds_records_by_their_words(connect: Callable[..., Client]) -> None:
    async with connect() as client:
        result = await call(client, "search_records", query="enterprise subscription")

        assert [r["id"] for r in result["records"]][0] == "crm:contact:p1"
        contact = result["records"][0]
        assert contact["data"]["first_name"] == "Asha"
        assert contact["links"] == [{"kind": "works_at", "target_id": "crm:company:c1"}]
        assert "raw_data" not in contact


async def test_get_records_filters_on_exact_values(connect: Callable[..., Client]) -> None:
    async with connect() as client:
        result = await call(
            client, "get_records", entity_type="company", filters={"country": ["India", "Japan"]}
        )

        assert {r["id"] for r in result["records"]} == {"crm:company:c1", "crm:company:c2"}
        assert result["count"] == 2


async def test_tagged_records_are_hidden_from_agents_without_the_tag(
    connect: Callable[..., Client],
) -> None:
    async with connect(AGENT) as india, connect(US_AGENT) as us:
        india_view = await call(india, "get_records", entity_type="company")
        us_view = await call(us, "get_records", entity_type="company")
        hidden = await call_error(india, "get_record", record_id="crm:company:c3")
        hidden_search = await call(india, "search_records", query="Globex")

    assert "crm:company:c3" not in {r["id"] for r in india_view["records"]}
    assert "crm:company:c3" in {r["id"] for r in us_view["records"]}
    assert hidden == "Error executing tool get_record: no record 'crm:company:c3' that you can read"
    assert hidden_search["records"] == []


async def test_results_are_capped(connect: Callable[..., Client]) -> None:
    async with connect(US_AGENT, max_results=2) as session:
        result = await call(session, "get_records", limit=100)

    assert result["count"] == 2


async def test_unknown_entity_types_and_sources_are_explained(
    connect: Callable[..., Client],
) -> None:
    async with connect() as client:
        wrong_type = await call_error(client, "get_records", entity_type="companies")
        wrong_source = await call_error(client, "search_records", query="x", source="sap")

        assert "use one of: company, contact, deal" in wrong_type
        assert "unknown source 'sap'; use one of: memory" in wrong_source


async def test_out_of_range_arguments_are_rejected(connect: Callable[..., Client]) -> None:
    async with connect() as client:
        message = await call_error(client, "get_records", limit=0)

        assert "greater than or equal to 1" in message


async def test_long_texts_are_shortened_in_lists_but_not_in_get_record(
    bridge: AgentBridge,
) -> None:
    long_note = "Wants the enterprise plan. " + "x" * 2000
    connector = bridge.connectors["crm"]
    assert isinstance(connector, MemoryConnector)
    connector.put(
        "contact", {"id": "p2", "first_name": "Ravi", "notes": long_note, "updated_at": T1}
    )
    await bridge.sync()

    async with Client(create_server(bridge, principal=AGENT)) as session:
        listed = await call(
            session, "search_records", query="enterprise plan", entity_type="contact"
        )
        full = await call(session, "get_record", record_id="crm:contact:p2")

    shortened = next(r for r in listed["records"] if r["id"] == "crm:contact:p2")
    notes = shortened["data"]["custom_fields"]["notes"]
    assert len(notes) < 600 and notes.endswith("call get_record for the full text]")
    assert full["record"]["data"]["custom_fields"]["notes"] == long_note


# Following links


async def test_related_records_are_followed_both_ways(connect: Callable[..., Client]) -> None:
    async with connect() as client:
        from_company = await call(client, "get_related_records", record_id="crm:company:c1")
        from_contact = await call(client, "get_related_records", record_id="crm:contact:p1")

        assert [
            (r["direction"], r["kind"], r["record"]["id"]) for r in from_company["related"]
        ] == [("linked_from", "works_at", "crm:contact:p1")]
        assert [(r["direction"], r["record"]["id"]) for r in from_contact["related"]] == [
            ("links_to", "crm:company:c1")
        ]


async def test_related_records_respect_access_tags(bridge: AgentBridge) -> None:
    connector = bridge.connectors["crm"]
    assert isinstance(connector, MemoryConnector)
    connector.put(
        "contact",
        {
            "id": "p9",
            "first_name": "Sam",
            "relationships": [{"kind": "works_at", "entity_type": "company", "id": "c3"}],
            "updated_at": T1,
        },
    )
    await bridge.sync()

    async with Client(create_server(bridge, principal=AGENT)) as session:
        related = await call(session, "get_related_records", record_id="crm:contact:p9")
        hidden = await call_error(session, "get_related_records", record_id="crm:company:c3")

    assert related["related"] == []
    assert "no record 'crm:company:c3'" in hidden


async def test_related_records_can_be_narrowed_by_type(connect: Callable[..., Client]) -> None:
    async with connect() as client:
        result = await call(
            client, "get_related_records", record_id="crm:company:c1", entity_type="deal"
        )

        assert result["related"] == []


# Describing the data


async def test_describe_data_lists_types_fields_and_freshness(bridge: AgentBridge) -> None:
    sync = SyncRunner(bridge, interval=None)
    await sync.run_once()

    async with Client(create_server(bridge, principal=AGENT, sync=sync)) as session:
        described = await call(session, "describe_data")

    assert described["principal"] == "sales-agent-india"
    assert described["connections"] == [
        {"name": "crm", "source": "memory", "entity_types": ["company", "contact", "deal"]}
    ]
    assert "industry" in described["entity_types"]["company"]["fields"]
    assert "status" in described["entity_types"]["deal"]["fields"]
    status = described["sync"]
    assert status["running"] is False and status["last_finished"] is not None
    assert status["connections"][0]["ok"] is True


# Who is asking


async def test_a_resolver_can_refuse_a_request(bridge: AgentBridge) -> None:
    async with Client(create_server(bridge, principal=lambda ctx: None)) as session:
        message = await call_error(session, "describe_data")

    assert "not allowed to read AgentBridge records" in message


async def test_a_resolver_can_pick_the_principal_per_request(bridge: AgentBridge) -> None:
    seen: list[Any] = []

    def resolve(ctx: Any) -> Principal:
        seen.append(ctx)
        return US_AGENT

    async with Client(create_server(bridge, principal=resolve)) as session:
        result = await call(session, "get_record", record_id="crm:company:c3")

    assert result["record"]["data"]["name"] == "Globex"
    assert seen


# Background sync


class BrokenConnector(MemoryConnector):
    source = "broken"

    async def authenticate(self) -> None:
        raise AuthenticationError("Example GET /x returned 401: bad token")


async def test_a_failing_connector_is_reported_and_the_rest_still_sync() -> None:
    bridge = AgentBridge()
    bridge.register(MemoryConnector(crm_records(), name="crm"))
    bridge.register(BrokenConnector({}, name="broken"))
    sync = SyncRunner(bridge, interval=None)

    report = await sync.run_once()

    assert report is not None and not report.ok
    status = {c["connection"]: c for c in sync.status()["connections"]}
    assert status["crm"]["ok"] is True and status["crm"]["saved"] == 5
    assert status["broken"] == {
        **status["broken"],
        "ok": False,
        "error": "Example GET /x returned 401: bad token",
    }


async def test_unexpected_errors_are_not_shown_in_full() -> None:
    class Exploding(MemoryConnector):
        source = "exploding"

        async def authenticate(self) -> None:
            raise RuntimeError("password=hunter2 in an internal message")

    bridge = AgentBridge()
    bridge.register(Exploding({}, name="x"))
    sync = SyncRunner(bridge, interval=None)

    await sync.run_once()

    assert sync.status()["connections"][0]["error"] == "RuntimeError (see the server log)"


async def test_the_sync_loop_repeats_until_cancelled(bridge: AgentBridge) -> None:
    sync = SyncRunner(bridge, interval=timedelta(milliseconds=10))
    runs = 0
    original = sync.run_once

    async def counted(**options: Any) -> Any:
        nonlocal runs
        runs += 1
        return await original(**options)

    sync.run_once = counted  # type: ignore[method-assign]
    task = asyncio.create_task(sync.run_forever())
    await asyncio.sleep(0.1)
    task.cancel()

    assert runs >= 3


def test_sync_interval_must_be_positive(bridge: AgentBridge) -> None:
    with pytest.raises(ValueError, match="positive"):
        SyncRunner(bridge, interval=timedelta(0))


# Settings files


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "agentbridge.toml"
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


MEMORY_SETTINGS = """
    tenant_id = "acme"

    [principal]
    id = "support-agent"
    tags = ["sales-us"]

    [sync]
    interval_minutes = 0

    [[connectors]]
    type = "memory"
    name = "crm"
    records = { company = [{ id = "c1", name = "ABC Technologies", industry = "Technology" }] }
"""


def test_settings_build_a_bridge(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, MEMORY_SETTINGS))

    bridge = config.build_bridge()

    assert config.principal == Principal(id="support-agent", tags=frozenset({"sales-us"}))
    assert config.sync_interval is None
    assert bridge.tenant_id == "acme"
    assert list(bridge.connectors) == ["crm"]


def test_secrets_come_from_the_environment() -> None:
    raw = {
        "principal": {"id": "a"},
        "connectors": [{"type": "hubspot", "access_token": "${HUBSPOT_TOKEN}"}],
    }

    config = parse_config(raw, environ={"HUBSPOT_TOKEN": "pat-123"})

    assert config.connectors[0].options == {"access_token": "pat-123"}


def test_a_missing_environment_variable_is_named() -> None:
    raw = {
        "principal": {"id": "a"},
        "connectors": [{"type": "hubspot", "access_token": "Bearer ${HUBSPOT_TOKEN}"}],
    }

    with pytest.raises(ConfigurationError, match=r"connectors\[0\].access_token uses"):
        parse_config(raw, environ={})


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"connectors": [{"type": "memory"}]}, "needs a \\[principal\\]"),
        ({"principal": {"id": "a"}}, "at least one \\[\\[connectors\\]\\]"),
        ({"principal": {"id": "a"}, "connectors": [{"name": "x"}]}, "needs a type"),
        ({"principal": {"id": "a", "tags": "x"}, "connectors": [{"type": "m"}]}, "tags"),
        (
            {"principal": {"id": "a"}, "connectors": [{"type": "m"}], "sync": {"on_start": 1}},
            "on_start",
        ),
        ({"principal": {"id": "a"}, "connectors": [{"type": "m"}], "prinicpal": {}}, "prinicpal"),
    ],
)
def test_setting_mistakes_are_reported(raw: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        parse_config(raw, environ={})


def test_bad_connector_options_name_the_connector() -> None:
    raw = {
        "principal": {"id": "a"},
        "connectors": [{"type": "memory", "records": {}, "colour": "teal"}],
    }

    with pytest.raises(ConfigurationError, match=r"connectors\[0\] \(memory\).*colour"):
        parse_config(raw, environ={}).build_bridge()


# Searching by meaning

SEARCH_SETTINGS = MEMORY_SETTINGS.replace(
    "[[connectors]]",
    '[search]\n    embedder = "hashing"\n    mode = "semantic"\n    dimensions = 256\n\n'
    "    [[connectors]]",
    1,
)


async def test_settings_can_turn_on_search_by_meaning(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, SEARCH_SETTINGS))
    bridge = config.build_bridge()
    await bridge.sync()

    store = bridge.store
    assert isinstance(store, VectorSearchStore)
    assert store.mode == "semantic" and store.embedder.name == "hashing-256"
    assert [r.id for r in await bridge.search("tech company")] == ["crm:company:c1"]

    async with Client(create_server(bridge, principal=config.principal)) as session:
        described = await call(session, "describe_data")
    assert described["search"]["mode"] == "semantic"
    assert described["search"]["embedder"] == "hashing-256"


async def test_describe_data_says_when_search_matches_words_only(
    connect: Callable[..., Client],
) -> None:
    async with connect() as client:
        described = await call(client, "describe_data")

    assert described["search"]["mode"] == "keyword"


def test_embedding_api_settings_reach_the_embedder() -> None:
    raw = {
        "principal": {"id": "a"},
        "connectors": [{"type": "memory", "records": {}}],
        "search": {
            "embedder": "openai-compatible",
            "model": "text-embedding-3-small",
            "api_key": "${OPENAI_API_KEY}",
            "min_similarity": 0.3,
        },
    }

    config = parse_config(raw, environ={"OPENAI_API_KEY": "sk-1"})
    store = config.build_bridge().store

    assert config.search is not None
    assert config.search.options == {"model": "text-embedding-3-small", "api_key": "sk-1"}
    assert isinstance(store, VectorSearchStore)
    assert store.mode == "hybrid" and store.min_similarity == 0.3
    assert store.embedder.name == "text-embedding-3-small"


@pytest.mark.parametrize(
    ("search", "message"),
    [
        ("hashing", r"\[search\] must be a table"),
        ({}, "search.embedder must be one of"),
        ({"embedder": "hashing", "mode": "fuzzy"}, "search.mode must be one of"),
        ({"embedder": "hashing", "min_similarity": 2}, "min_similarity"),
        ({"embedder": "openai-compatible", "api_key": "${MISSING}"}, r"search.api_key uses"),
    ],
)
def test_search_setting_mistakes_are_reported(search: Any, message: str) -> None:
    raw = {"principal": {"id": "a"}, "connectors": [{"type": "memory"}], "search": search}

    with pytest.raises(ConfigurationError, match=message):
        parse_config(raw, environ={})


@pytest.mark.parametrize(
    ("search", "message"),
    [
        ({"embedder": "hashing", "colour": "teal"}, r"search \(hashing\).*colour"),
        ({"embedder": "hashing", "dimensions": 2}, r"search \(hashing\).*at least 16"),
        ({"embedder": "openai-compatible"}, r"search \(openai-compatible\).*model"),
    ],
)
def test_bad_embedder_options_are_reported(search: dict[str, Any], message: str) -> None:
    raw = {"principal": {"id": "a"}, "connectors": [{"type": "memory"}], "search": search}

    with pytest.raises(ConfigurationError, match=message):
        parse_config(raw, environ={}).build_bridge()


# The command


def test_the_command_refuses_to_serve_the_network_without_permission(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write(tmp_path, MEMORY_SETTINGS)

    code = main([str(path), "--transport", "streamable-http", "--host", "0.0.0.0"])

    assert code == 2
    assert "refusing to listen on 0.0.0.0" in capsys.readouterr().err


def test_the_command_reports_bad_settings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main([str(tmp_path / "missing.toml")])

    assert code == 2
    assert "no settings file" in capsys.readouterr().err


async def test_end_to_end_over_stdio(tmp_path: Path) -> None:
    path = write(tmp_path, MEMORY_SETTINGS)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "agentbridge.mcp_server", str(path), "--log-level", "WARNING"],
        cwd=str(Path(__file__).parents[2]),
    )

    async with Client(params) as session:
        for _ in range(50):
            described = await call(session, "describe_data")
            if described["sync"]["last_finished"]:
                break
            await asyncio.sleep(0.1)
        found = await call(session, "get_records", filters={"industry": "Technology"})

    assert described["sync"]["connections"][0]["ok"] is True
    assert [r["id"] for r in found["records"]] == ["crm:company:c1"]
