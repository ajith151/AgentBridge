from agentbridge import AgentBridge, Principal


async def test_get_records_filters_on_data_fields(bridge: AgentBridge) -> None:
    records = await bridge.get_records("company", filters={"industry": "Technology"})

    assert {r.source_id for r in records} == {"c1", "c3"}


async def test_filters_accept_multiple_values_and_custom_fields(bridge: AgentBridge) -> None:
    companies = await bridge.get_records("company", filters={"country": ["India", "USA"]})
    contacts = await bridge.get_records(
        "contact", filters={"notes": "Interested in the enterprise subscription"}
    )

    assert len(companies) == 3
    assert [r.source_id for r in contacts] == ["p1"]


async def test_filters_by_source_and_limit(bridge: AgentBridge) -> None:
    assert len(await bridge.get_records(source="memory", limit=2)) == 2
    assert await bridge.get_records(source="hubspot") == []


async def test_search_ranks_by_matching_words(bridge: AgentBridge) -> None:
    results = await bridge.search("Customers interested in enterprise subscription")

    assert [r.source_id for r in results] == ["p1", "d1"]


async def test_search_can_be_narrowed_to_an_entity_type(bridge: AgentBridge) -> None:
    results = await bridge.search("enterprise", entity_type="deal")

    assert [r.source_id for r in results] == ["d1"]


async def test_tagged_records_need_a_matching_principal(bridge: AgentBridge) -> None:
    india_rep = Principal(id="agent-india", tags=frozenset({"sales-india"}))
    us_rep = Principal(id="agent-us", tags=frozenset({"sales-us"}))

    india_view = await bridge.get_records("company", principal=india_rep)
    us_view = await bridge.get_records("company", principal=us_rep)

    assert {r.source_id for r in india_view} == {"c1", "c2"}
    assert {r.source_id for r in us_view} == {"c1", "c2", "c3"}
    assert await bridge.get("crm:company:c3", principal=india_rep) is None
    assert await bridge.get("crm:company:c3", principal=us_rep) is not None


async def test_relationships_point_at_synced_records(bridge: AgentBridge) -> None:
    contact = await bridge.get("crm:contact:p1")

    assert contact is not None
    company = await bridge.get(contact.relationships[0].target_id)
    assert company is not None and company.data.name == "ABC Technologies"


async def test_records_linking_to_a_record_can_be_found(bridge: AgentBridge) -> None:
    at_abc = await bridge.get_records(related_to="crm:company:c1")
    at_northwind = await bridge.get_records(related_to="crm:company:c2")

    assert [r.id for r in at_abc] == ["crm:contact:p1"]
    assert at_northwind == []
