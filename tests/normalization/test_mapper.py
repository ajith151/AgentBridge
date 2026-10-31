import pytest

from agentbridge import MappingError
from agentbridge.normalization import (
    CompanyData,
    ContactData,
    Mapper,
    MappingContext,
    PassthroughMapper,
    Relationship,
    SourceRecord,
)

CTX = MappingContext(source="salesforce", connection="sf-prod", tenant_id="acme")


class SalesforceLikeMapper(Mapper):
    def map_company(self, record: SourceRecord) -> CompanyData:
        p = record.payload
        return CompanyData(
            name=p["AccountName"],
            industry=p.get("Industry"),
            custom_fields={"Tier__c": p.get("Tier__c")},
        )

    def relationships(self, record: SourceRecord, ctx: MappingContext) -> list[Relationship]:
        parent = record.payload.get("ParentId")
        return (
            [Relationship(kind="subsidiary_of", target_id=ctx.record_id("company", parent))]
            if parent
            else []
        )

    def access_tags(self, record: SourceRecord) -> frozenset[str]:
        return frozenset({f"territory:{record.payload['Territory']}"})


def test_custom_mapper_builds_a_full_record() -> None:
    payload = {
        "AccountId": "SF1001",
        "AccountName": "ABC Technologies",
        "Industry": "Technology",
        "Tier__c": "Gold",
        "ParentId": "SF0001",
        "Territory": "south",
    }
    source = SourceRecord(entity_type="company", source_id="SF1001", payload=payload)

    record = SalesforceLikeMapper().to_record(source, CTX)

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
    assert record.raw_data == payload


def test_missing_map_method_raises_mapping_error() -> None:
    source = SourceRecord(entity_type="deal", source_id="1", payload={})

    with pytest.raises(MappingError, match="no map_deal method"):
        SalesforceLikeMapper().to_record(source, CTX)


def test_mapper_errors_are_wrapped_in_mapping_error() -> None:
    source = SourceRecord(entity_type="company", source_id="1", payload={"Territory": "x"})

    with pytest.raises(MappingError, match="cannot map company '1'"):
        SalesforceLikeMapper().to_record(source, CTX)


def test_passthrough_mapper_keeps_unknown_keys_as_custom_fields() -> None:
    source = SourceRecord(
        entity_type="contact",
        source_id="p1",
        payload={
            "id": "p1",
            "first_name": "Asha",
            "favourite_colour": "teal",
            "custom_fields": {"score": 7},
            "access_tags": ["vip"],
            "relationships": [{"kind": "works_at", "entity_type": "company", "id": "c1"}],
        },
    )

    record = PassthroughMapper().to_record(source, CTX)

    assert record.data == ContactData(
        first_name="Asha", custom_fields={"score": 7, "favourite_colour": "teal"}
    )
    assert record.metadata.access_tags == {"vip"}
    assert record.relationships == [Relationship(kind="works_at", target_id="sf-prod:company:c1")]
