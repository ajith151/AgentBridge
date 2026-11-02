"""HubSpotMapper tests: raw HubSpot records through to validated ADM records."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from agentbridge import MappingError
from agentbridge.connectors.hubspot import HubSpotMapper
from agentbridge.normalization import (
    ActivityData,
    ActivityKind,
    CompanyData,
    ContactData,
    DealData,
    DealStatus,
    MappingContext,
    Record,
    Relationship,
    SourceRecord,
    to_record,
)

FIXTURES = Path(__file__).parent / "fixtures"
CTX = MappingContext(source="hubspot", connection="hubspot", tenant_id="acme")
MAPPER = HubSpotMapper()


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def raw(obj: dict[str, Any], object_type: str, **associations: list[Any]) -> dict[str, Any]:
    """The extra keys HubSpotResources adds to each object."""
    return {**obj, "objectType": object_type, "associations": associations}


def to_adm(entity_type: str, record: dict[str, Any]) -> Record:
    return to_record(MAPPER.map(entity_type, record), CTX)


def link(to_id: int) -> dict[str, Any]:
    return {"toObjectId": to_id, "associationTypes": [{"category": "HUBSPOT_DEFINED", "typeId": 1}]}


def test_company_fields_are_translated() -> None:
    record = to_adm("company", raw(load("companies.json")[0], "companies"))

    assert record.id == "hubspot:company:1001"
    assert record.data == CompanyData(
        name="ABC Technologies",
        domain="abc.example",
        industry="COMPUTER_SOFTWARE",
        employee_count=250,
        annual_revenue=Decimal("12000000"),
        city="Bengaluru",
        country="India",
        custom_fields={"tier__c": "Gold"},
    )


def test_metadata_comes_from_hubspots_timestamps() -> None:
    record = to_adm("company", raw(load("companies.json")[0], "companies"))

    assert record.metadata.source_created_at == datetime(2026, 1, 15, 9, 30, tzinfo=UTC)
    assert record.metadata.source_updated_at == datetime(2026, 10, 1, 10, tzinfo=UTC)
    assert record.metadata.tenant_id == "acme"


def test_raw_data_keeps_everything_hubspot_sent() -> None:
    original = load("companies.json")[0]

    record = to_adm("company", raw(original, "companies"))

    assert record.raw_data["properties"] == original["properties"]
    assert record.raw_data["url"] == original["url"]


def test_contact_fields_and_links_are_translated() -> None:
    contact = raw(load("contacts.json")[0], "contacts", companies=[link(1001)])

    record = to_adm("contact", contact)

    assert isinstance(record.data, ContactData)
    assert record.data.full_name == "Asha Rao"
    assert record.data.job_title == "CTO"
    assert record.data.lifecycle_stage == "customer"
    assert record.relationships == [Relationship(kind="works_at", target_id="hubspot:company:1001")]


def test_deal_fields_and_links_are_translated() -> None:
    deal = raw(load("deals.json")[0], "deals", companies=[link(1001)], contacts=[link(2001)])

    record = to_adm("deal", deal)

    assert record.data == DealData(
        name="ABC enterprise plan",
        amount=Decimal("120000"),
        currency="USD",
        stage="contractsent",
        status=DealStatus.OPEN,
        pipeline="default",
        close_date=date(2026, 12, 1),
    )
    assert {r.target_id for r in record.relationships} == {
        "hubspot:company:1001",
        "hubspot:contact:2001",
    }
    assert {r.kind for r in record.relationships} == {"associated_with"}


def test_a_close_date_with_a_time_of_day_is_accepted() -> None:
    deal = load("deals.json")[0]
    deal["properties"]["closedate"] = "2026-12-01T15:45:30.000Z"

    record = to_adm("deal", raw(deal, "deals"))

    assert isinstance(record.data, DealData)
    assert record.data.close_date == date(2026, 12, 1)


@pytest.mark.parametrize(
    ("closed", "won", "status"),
    [
        ("false", "false", DealStatus.OPEN),
        ("true", "true", DealStatus.WON),
        ("true", "false", DealStatus.LOST),
        ("True", "TRUE", DealStatus.WON),
        (None, None, None),
        ("", "", None),
    ],
)
def test_deal_status_comes_from_hubspots_closed_flags(
    closed: str | None, won: str | None, status: DealStatus | None
) -> None:
    deal = load("deals.json")[0]
    deal["properties"].update({"hs_is_closed": closed, "hs_is_closed_won": won})

    record = to_adm("deal", raw(deal, "deals"))

    assert isinstance(record.data, DealData)
    assert record.data.status == status
    assert "hs_is_closed" not in record.data.custom_fields


@pytest.mark.parametrize(
    ("object_type", "type_id", "kind", "subject", "body"),
    [
        ("calls", "0-48", ActivityKind.CALL, "Discovery call", "Discussed the enterprise plan."),
        ("emails", "0-49", ActivityKind.EMAIL, "Pricing", "Here is the pricing we discussed."),
        ("meetings", "0-47", ActivityKind.MEETING, "Contract review", None),
        ("notes", "0-46", ActivityKind.NOTE, None, "Budget approved."),
        ("tasks", "0-27", ActivityKind.TASK, "Send contract", None),
    ],
)
def test_all_five_activity_types_are_translated(
    object_type: str, type_id: str, kind: ActivityKind, subject: str | None, body: str | None
) -> None:
    obj = load("activities.json")[type_id][0]

    record = to_adm("activity", raw(obj, object_type, contacts=[link(2001)]))

    assert record.source_id == f"{object_type}:{obj['id']}"
    assert record.id == f"hubspot:activity:{object_type}:{obj['id']}"
    assert isinstance(record.data, ActivityData)
    assert record.data.kind == kind
    assert record.data.subject == subject
    assert record.data.body == body
    assert record.data.occurred_at is not None
    assert record.relationships == [
        Relationship(kind="associated_with", target_id="hubspot:contact:2001")
    ]


def test_activity_properties_without_a_standard_field_become_custom_fields() -> None:
    call = load("activities.json")["0-48"][0]

    record = to_adm("activity", raw(call, "calls"))

    assert record.data.custom_fields == {"hs_call_duration": "1800000"}


def test_unset_properties_are_left_out() -> None:
    company = load("companies.json")[0]
    company["properties"].update({"numberofemployees": "", "city": None, "my_custom": ""})

    record = to_adm("company", raw(company, "companies"))

    assert isinstance(record.data, CompanyData)
    assert record.data.employee_count is None
    assert record.data.city is None
    assert "my_custom" not in record.data.custom_fields


def test_system_properties_are_not_repeated_as_custom_fields() -> None:
    record = to_adm("company", raw(load("companies.json")[0], "companies"))

    assert record.data.custom_fields.keys() == {"tier__c"}


def test_a_custom_property_cannot_overwrite_a_standard_field() -> None:
    company = load("companies.json")[0]
    company["properties"]["employee_count"] = "not a number"

    record = to_adm("company", raw(company, "companies"))

    assert isinstance(record.data, CompanyData)
    assert record.data.employee_count == 250
    assert record.data.custom_fields["employee_count"] == "not a number"


def test_archived_records_are_marked_deleted_at_their_archive_time() -> None:
    company = {
        **load("companies.json")[0],
        "archived": True,
        "archivedAt": "2026-10-20T00:00:00.000Z",
    }

    source = MAPPER.map("company", raw(company, "companies"))

    assert isinstance(source, SourceRecord)
    assert source.deleted is True
    assert source.updated_at == datetime(2026, 10, 20, tzinfo=UTC)


def test_archived_records_need_no_properties_to_be_deleted() -> None:
    company = {"id": "9", "archived": True, "objectType": "companies", "associations": {}}

    source = MAPPER.map("company", company)

    assert source.deleted is True
    assert source.source_id == "9"


def test_live_records_are_not_marked_deleted() -> None:
    assert MAPPER.map("company", raw(load("companies.json")[0], "companies")).deleted is False


@pytest.mark.parametrize(
    ("entity_type", "record"),
    [
        ("activity", {"id": "1", "objectType": "chats", "properties": {}}),
        ("activity", {"id": "1", "properties": {}}),
        ("company", {"properties": {}}),
        ("company", {"id": "1", "properties": "unexpected"}),
        ("company", {"id": "1", "updatedAt": "yesterday", "properties": {}}),
        (
            "contact",
            {"id": "1", "properties": {}, "associations": {"companies": [{"wrong": 1}]}},
        ),
    ],
)
def test_unmappable_records_raise_mapping_errors(entity_type: str, record: dict[str, Any]) -> None:
    with pytest.raises(MappingError, match="cannot map"):
        MAPPER.map(entity_type, record)


def test_values_that_do_not_fit_the_schema_are_reported_by_id() -> None:
    company = load("companies.json")[0]
    company["properties"]["numberofemployees"] = "lots"

    with pytest.raises(MappingError, match="cannot map company '1001'"):
        to_adm("company", raw(company, "companies"))


def test_mapper_can_be_customised_by_subclassing() -> None:
    class PortalMapper(HubSpotMapper):
        def map_company(self, raw: dict[str, Any]) -> SourceRecord:
            source = super().map_company(raw)
            return source.model_copy(update={"access_tags": frozenset({"sales"})})

    source = PortalMapper().map("company", raw(load("companies.json")[0], "companies"))

    assert source.access_tags == {"sales"}
