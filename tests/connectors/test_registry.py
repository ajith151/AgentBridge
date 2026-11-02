import pytest

from agentbridge import ConfigurationError, ConnectorNotFoundError
from agentbridge.connectors import (
    BaseConnector,
    MemoryConnector,
    available_connectors,
    get_connector_class,
    register_connector,
)
from tests.sample_data import T0, T1


def test_builtin_memory_connector_is_registered() -> None:
    assert get_connector_class("memory") is MemoryConnector
    assert "memory" in available_connectors()


def test_hubspot_connector_is_found_by_name() -> None:
    from agentbridge.connectors.hubspot import HubSpotConnector

    assert get_connector_class("hubspot") is HubSpotConnector
    assert "hubspot" in available_connectors()


def test_unknown_connector_raises() -> None:
    with pytest.raises(ConnectorNotFoundError, match="no connector named 'nope'"):
        get_connector_class("nope")


def test_a_source_name_cannot_be_registered_twice() -> None:
    with pytest.raises(ConfigurationError, match="already registered"):

        @register_connector
        class Impostor(MemoryConnector):
            pass


def test_connectors_must_implement_the_interface() -> None:
    class Incomplete(BaseConnector):
        source = "incomplete"

    with pytest.raises(TypeError):
        Incomplete()  # type: ignore[abstract]


def test_name_defaults_to_source() -> None:
    assert MemoryConnector({}).name == "memory"
    assert MemoryConnector({}, name="crm").name == "crm"


async def test_memory_connector_fetches_by_id_and_since(connector: MemoryConnector) -> None:
    found = await connector.fetch_one("company", "c1")
    assert found is not None and found["name"] == "ABC Technologies"
    assert await connector.fetch_one("company", "missing") is None

    connector.put("company", {"id": "c1", "name": "ABC Tech", "updated_at": T1})
    changed = [raw["id"] async for raw in connector.fetch("company", since=T0)]
    assert changed == ["c1"]
