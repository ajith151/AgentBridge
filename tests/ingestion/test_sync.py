from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from agentbridge import AgentBridge, AuthenticationError, ConfigurationError, SyncError
from agentbridge.connectors import BaseConnector, MemoryConnector
from agentbridge.normalization import Mapper
from tests.sample_data import T1, T2, crm_records


class BrokenConnector(BaseConnector):
    source = "broken"
    entity_types = ("company",)

    def default_mapper(self) -> Mapper:
        return Mapper()

    async def authenticate(self) -> None:
        raise AuthenticationError("token expired")

    async def fetch(
        self, entity_type: str, *, since: datetime | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        return
        yield

    async def fetch_one(self, entity_type: str, source_id: str) -> dict[str, Any] | None:
        return None


async def test_first_sync_loads_everything(bridge: AgentBridge) -> None:
    assert len(await bridge.get_records()) == 5
    record = await bridge.get("crm:company:c1")
    assert record is not None
    assert record.metadata.tenant_id == "acme"
    assert record.metadata.source_updated_at is not None


async def test_incremental_sync_only_fetches_changes(
    bridge: AgentBridge, connector: MemoryConnector
) -> None:
    connector.put("company", {"id": "c2", "name": "Northwind", "updated_at": T1})
    connector.put("company", {"id": "c4", "name": "Initech", "updated_at": T1})

    report = await bridge.sync()

    assert report.results[0].upserted == 2
    assert {r.data.name for r in await bridge.get_records("company")} >= {"Northwind", "Initech"}

    report = await bridge.sync()
    assert report.results[0].upserted == 0


async def test_changes_made_while_a_sync_is_running_are_not_missed() -> None:
    # "a" is read early on and then changes; "z" changes later still, before it is read.
    # If the cursor jumped to z's time, the next sync would never look for a's change.
    now = datetime.now(UTC)
    connector = MemoryConnector(
        {
            "company": [
                {"id": "a", "name": "Old name", "updated_at": now - timedelta(hours=1)},
                {"id": "z", "name": "Z", "updated_at": now + timedelta(hours=1)},
            ]
        }
    )
    bridge = AgentBridge()
    bridge.register(connector)
    await bridge.sync()

    connector.put(
        "company", {"id": "a", "name": "New name", "updated_at": now + timedelta(minutes=30)}
    )
    await bridge.sync()

    record = await bridge.get("memory:company:a")
    assert record is not None and record.data.name == "New name"


async def test_full_sync_refetches_everything(bridge: AgentBridge) -> None:
    report = await bridge.sync(full=True)
    assert report.results[0].upserted == 5


async def test_deleted_records_are_removed(bridge: AgentBridge, connector: MemoryConnector) -> None:
    connector.put("company", {"id": "c1", "deleted": True, "updated_at": T2})

    report = await bridge.sync()

    assert report.results[0].deleted == 1
    assert await bridge.get("crm:company:c1") is None


async def test_bad_records_are_skipped_and_reported() -> None:
    records = crm_records()
    records["company"].append({"id": "bad", "employee_count": "lots"})
    bridge = AgentBridge()
    bridge.register(MemoryConnector(records))

    report = await bridge.sync()

    result = report.results[0]
    assert result.ok
    assert result.skipped == 1
    assert "cannot map company 'bad'" in result.errors[0]
    assert len(await bridge.get_records()) == 5


async def test_one_failing_connector_does_not_block_others() -> None:
    bridge = AgentBridge()
    bridge.register(MemoryConnector(crm_records()))
    bridge.register(BrokenConnector())

    with pytest.raises(SyncError, match="sync failed for broken") as excinfo:
        await bridge.sync()

    report = excinfo.value.report
    assert isinstance(report.failed[0].error, AuthenticationError)
    assert len(await bridge.get_records()) == 5

    report = await bridge.sync(raise_on_error=False, full=True)
    assert not report.ok


async def test_sync_can_target_specific_connectors() -> None:
    bridge = AgentBridge()
    bridge.register(MemoryConnector(crm_records()))
    bridge.register(BrokenConnector())

    report = await bridge.sync(connectors=["memory"])

    assert [r.connection for r in report.results] == ["memory"]


async def test_sync_needs_a_connector() -> None:
    with pytest.raises(ConfigurationError, match="no connectors registered"):
        await AgentBridge().sync()
    with pytest.raises(ConfigurationError, match="no connector named 'x'"):
        await AgentBridge().sync(connectors=["x"])


def test_connector_names_must_be_unique() -> None:
    bridge = AgentBridge()
    bridge.register(MemoryConnector({}))
    with pytest.raises(ConfigurationError, match="already registered"):
        bridge.register(MemoryConnector({}))
    bridge.register(MemoryConnector({}, name="second"))
    assert set(bridge.connectors) == {"memory", "second"}


async def test_tenants_sharing_a_store_are_isolated() -> None:
    first = AgentBridge(tenant_id="one")
    second = AgentBridge(tenant_id="two", store=first.store)
    first.register(MemoryConnector(crm_records()))
    second.register(MemoryConnector({"company": [{"id": "c1", "name": "Other"}]}))

    await first.sync()
    await second.sync()

    assert len(await first.get_records()) == 5
    assert [r.data.name for r in await second.get_records()] == ["Other"]
