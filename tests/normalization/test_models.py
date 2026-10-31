from decimal import Decimal

import pytest
from pydantic import BaseModel, ValidationError

from agentbridge.normalization import (
    CompanyData,
    ContactData,
    DealData,
    EntityData,
    GenericData,
    Record,
    register_entity_type,
)


def company_record(**data: object) -> Record:
    return Record(
        id="crm:company:c1",
        source="memory",
        connection="crm",
        source_id="c1",
        entity_type="company",
        data=data,
    )


def test_dict_data_is_parsed_with_the_registered_schema() -> None:
    record = company_record(name="ABC Technologies", industry="Technology")

    assert isinstance(record.data, CompanyData)
    assert record.data.name == "ABC Technologies"


def test_json_round_trip_keeps_entity_fields() -> None:
    record = Record(
        id="crm:deal:d1",
        source="memory",
        connection="crm",
        source_id="d1",
        entity_type="deal",
        data=DealData(name="Big deal", amount=Decimal("10.50"), custom_fields={"region": "APAC"}),
    )

    restored = Record.model_validate_json(record.model_dump_json())

    assert restored == record
    assert isinstance(restored.data, DealData)
    assert restored.data.amount == Decimal("10.50")


def test_unknown_fields_are_rejected_instead_of_silently_dropped() -> None:
    with pytest.raises(ValidationError):
        company_record(name="ABC", not_a_field="x")


def test_data_must_match_entity_type() -> None:
    with pytest.raises(ValidationError, match="need CompanyData"):
        Record(
            id="x",
            source="memory",
            connection="crm",
            source_id="x",
            entity_type="company",
            data=ContactData(first_name="Asha"),
        )


def test_unregistered_entity_types_use_generic_data() -> None:
    record = Record(
        id="erp:invoice:1",
        source="erp",
        connection="erp",
        source_id="1",
        entity_type="invoice",
        data={"number": "INV-1", "total": 99},
    )

    assert isinstance(record.data, GenericData)
    assert record.model_dump()["data"]["number"] == "INV-1"


def test_custom_entity_types_can_be_registered() -> None:
    @register_entity_type("ticket")
    class TicketData(EntityData):
        title: str

    record = Record(
        id="desk:ticket:1",
        source="desk",
        connection="desk",
        source_id="1",
        entity_type="ticket",
        data={"title": "Login broken"},
    )
    assert isinstance(record.data, TicketData)


def test_an_entity_type_cannot_be_registered_twice() -> None:
    class OtherCompanyData(EntityData):
        pass

    with pytest.raises(ValueError, match="already registered"):
        register_entity_type("company")(OtherCompanyData)


def test_contact_full_name() -> None:
    assert ContactData(first_name="Asha", last_name="Rao").full_name == "Asha Rao"
    assert ContactData().full_name is None


def test_entity_data_subclasses_are_pydantic_models() -> None:
    assert issubclass(CompanyData, BaseModel)
