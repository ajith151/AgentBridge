from typing import Any

import pytest

from agentbridge import MappingError
from agentbridge.normalization import (
    CompanyData,
    ContactData,
    Mapper,
    MappingContext,
    PassthroughMapper,
    Relationship,
    SourceLink,
    SourceRecord,
    to_record,
)

CTX = MappingContext(source="salesforce", connection="sf-prod", tenant_id="acme")


class SalesforceLikeMapper(Mapper):
    def map_company(self, raw: dict[str, Any]) -> SourceRecord:
        return SourceRecord(
            entity_type="company",
            source_id=raw["AccountId"],
            fields={
                "name": raw["AccountName"],
                "industry": raw.get("Industry"),
                "custom_fields": {"Tier__c": raw.get("Tier__c")},
            },
            links=[
                SourceLink(kind="subsidiary_of", entity_type="company", source_id=raw["ParentId"])
            ],
            access_tags=frozenset({f"territory:{raw['Territory']}"}),
            payload=raw,
        )


RAW = {
    "AccountId": "SF1001",
    "AccountName": "ABC Technologies",
    "Industry": "Technology",
    "Tier__c": "Gold",
    "ParentId": "SF0001",
    "Territory": "south",
}


def test_raw_data_flows_through_the_mapper_to_a_full_record() -> None:
    source = SalesforceLikeMapper().map("company", RAW)

    record = to_record(source, CTX)

    assert record.id == "sf-prod:company:SF1001"
    assert record.source == "salesforce"
    assert record.data == CompanyData(
        name="ABC Technologies", industry="Technology", custom_fields={"Tier__c": "Gold"}
    )
    assert record.relationships == [
        Relationship(kind="subsidiary_of", target_id="sf-prod:company:SF0001")
    ]
    assert record.metadata.tenant_id == "acme"
    assert record.metadata.access_tags == {"territory:south"}
    assert record.raw_data == RAW


def test_missing_map_method_raises_mapping_error() -> None:
    with pytest.raises(MappingError, match="no map_deal method"):
        SalesforceLikeMapper().map("deal", {})


def test_mapper_errors_are_wrapped_in_mapping_error() -> None:
    with pytest.raises(MappingError, match="cannot map company 'x'"):
        SalesforceLikeMapper().map("company", {"id": "x", "Territory": "south"})


def test_transformer_puts_unknown_fields_into_custom_fields() -> None:
    source = SourceRecord(
        entity_type="contact",
        source_id="1",
        fields={"first_name": "Asha", "colour": "teal", "custom_fields": {"score": 7}},
    )

    assert to_record(source, CTX).data == ContactData(
        first_name="Asha", custom_fields={"colour": "teal", "score": 7}
    )


def test_transformer_reports_values_that_do_not_fit_the_schema() -> None:
    source = SourceRecord(entity_type="company", source_id="bad", fields={"employee_count": "lots"})

    with pytest.raises(MappingError, match="cannot map company 'bad'"):
        to_record(source, CTX)


def test_passthrough_mapper_reads_envelope_keys_and_keeps_the_rest_as_fields() -> None:
    raw = {
        "id": "p1",
        "first_name": "Asha",
        "favourite_colour": "teal",
        "custom_fields": {"score": 7},
        "access_tags": ["vip"],
        "relationships": [{"kind": "works_at", "entity_type": "company", "id": "c1"}],
    }

    record = to_record(PassthroughMapper().map("contact", raw), CTX)

    assert record.source_id == "p1"
    assert record.data == ContactData(
        first_name="Asha", custom_fields={"score": 7, "favourite_colour": "teal"}
    )
    assert record.metadata.access_tags == {"vip"}
    assert record.relationships == [Relationship(kind="works_at", target_id="sf-prod:company:c1")]
    assert record.raw_data == raw


def test_passthrough_mapper_needs_an_id() -> None:
    with pytest.raises(MappingError, match="cannot map company"):
        PassthroughMapper().map("company", {"name": "No id"})
