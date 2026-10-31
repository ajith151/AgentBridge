import pytest

from agentbridge import AgentBridge
from agentbridge.connectors import MemoryConnector
from tests.sample_data import crm_records


@pytest.fixture
def connector() -> MemoryConnector:
    return MemoryConnector(crm_records(), name="crm")


@pytest.fixture
async def bridge(connector: MemoryConnector) -> AgentBridge:
    bridge = AgentBridge(tenant_id="acme")
    bridge.register(connector)
    await bridge.sync()
    return bridge
