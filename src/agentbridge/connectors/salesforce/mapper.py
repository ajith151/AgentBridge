"""Translates raw Salesforce records into source-neutral SourceRecords."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from agentbridge.normalization.mapper import Mapper, domain_from_website
from agentbridge.normalization.models import (
    ActivityKind,
    DealStatus,
    EntityType,
    SourceLink,
    SourceRecord,
)

# Salesforce field name -> ADM field name. Other fields, such as an org's own custom
# ones, become custom fields.
_ACCOUNT_FIELDS = {
    "Name": "name",
    "Industry": "industry",
    "Description": "description",
    "Phone": "phone",
    "NumberOfEmployees": "employee_count",
    "AnnualRevenue": "annual_revenue",
    "BillingCity": "city",
    "BillingCountry": "country",
}
_CONTACT_FIELDS = {
    "FirstName": "first_name",
    "LastName": "last_name",
    "Email": "email",
    "Phone": "phone",
    "Title": "job_title",
    "MailingCity": "city",
    "MailingCountry": "country",
}
_LEAD_FIELDS = {
    "FirstName": "first_name",
    "LastName": "last_name",
    "Email": "email",
    "Phone": "phone",
    "Title": "job_title",
    "City": "city",
    "Country": "country",
}
_OPPORTUNITY_FIELDS = {
    "Name": "name",
    "Amount": "amount",
    "CurrencyIsoCode": "currency",  # Only in orgs with multiple currencies.
    "StageName": "stage",
    "CloseDate": "close_date",
}
_TASK_FIELDS = {"Subject": "subject", "Description": "body"}
_EVENT_FIELDS = {"Subject": "subject", "Description": "body"}

# Read into the envelope or links, so not repeated as custom fields.
_ENVELOPE_FIELDS = frozenset(
    {"attributes", "Id", "IsDeleted", "CreatedDate", "SystemModstamp", "LastModifiedDate"}
)
_LINK_FIELDS = frozenset({"AccountId", "ParentId", "WhoId", "WhatId"})

_TASK_KINDS = {
    "Call": ActivityKind.CALL,
    "Email": ActivityKind.EMAIL,
    "ListEmail": ActivityKind.EMAIL,
}

# The first three characters of a Salesforce id say which object it belongs to.
_KEY_PREFIX_ENTITY_TYPES = {
    "001": EntityType.COMPANY,
    "003": EntityType.CONTACT,
    "00Q": EntityType.CONTACT,
    "006": EntityType.DEAL,
}

# Salesforce writes offsets as +0000; ISO 8601 parsers want +00:00.
_COMPACT_OFFSET = re.compile(r"([+-]\d{2})(\d{2})$")


class SalesforceMapper(Mapper):
    """Maps raw records from ``SalesforceResources``.

    Contacts and leads both become ``contact`` records, with leads marked by
    ``lifecycle_stage="lead"``; tasks and events both become ``activity`` records.
    Salesforce ids are unique across objects, so they're used unchanged.

    Subclass to change how an entity is mapped, e.g. to turn ``OwnerId`` into access
    tags, and pass an instance as the connector's ``mapper``.
    """

    def map_company(self, raw: dict[str, Any]) -> SourceRecord:
        fields = _fields(raw, _ACCOUNT_FIELDS)
        domain = domain_from_website(raw.get("Website"))
        if domain:
            fields["domain"] = domain
        return _source_record(
            EntityType.COMPANY, raw, fields, _links(("subsidiary_of", raw.get("ParentId")))
        )

    def map_contact(self, raw: dict[str, Any]) -> SourceRecord:
        if _object_name(raw) == "Lead":
            fields = _fields(raw, _LEAD_FIELDS, ignore={"IsConverted"})
            fields["lifecycle_stage"] = "lead"
            # A converted lead is now a contact (and maybe an account and opportunity),
            # so its own record goes, to avoid counting the person twice.
            deleted = _is_true(raw.get("IsConverted"))
            return _source_record(EntityType.CONTACT, raw, fields, [], deleted=deleted)
        fields = _fields(raw, _CONTACT_FIELDS)
        return _source_record(
            EntityType.CONTACT, raw, fields, _links(("works_at", raw.get("AccountId")))
        )

    def map_deal(self, raw: dict[str, Any]) -> SourceRecord:
        fields = _fields(raw, _OPPORTUNITY_FIELDS, ignore={"IsClosed", "IsWon"})
        fields["status"] = _deal_status(raw)
        return _source_record(
            EntityType.DEAL, raw, fields, _links(("associated_with", raw.get("AccountId")))
        )

    def map_activity(self, raw: dict[str, Any]) -> SourceRecord:
        name = _object_name(raw)
        if name == "Task":
            fields = _fields(raw, _TASK_FIELDS)
            fields["kind"] = _TASK_KINDS.get(raw.get("TaskSubtype") or "", ActivityKind.TASK)
            # A task's date is a due date without a time; midnight UTC stands in for one.
            due = raw.get("ActivityDate")
            fields["occurred_at"] = (
                f"{due}T00:00:00+00:00" if due else _datetime(raw.get("CreatedDate"))
            )
        elif name == "Event":
            fields = _fields(raw, _EVENT_FIELDS)
            fields["kind"] = ActivityKind.MEETING
            fields["occurred_at"] = _datetime(raw.get("StartDateTime"))
        else:
            raise ValueError(f"Salesforce {name!r} records are not activities")
        links = _links(
            ("associated_with", raw.get("WhoId")),
            ("associated_with", raw.get("WhatId")),
            ("associated_with", raw.get("AccountId")),
        )
        return _source_record(EntityType.ACTIVITY, raw, fields, links)


def _object_name(raw: Mapping[str, Any]) -> str | None:
    attributes = raw.get("attributes")
    name = attributes.get("type") if isinstance(attributes, Mapping) else None
    return name if isinstance(name, str) else None


def _fields(
    raw: dict[str, Any], names: Mapping[str, str], *, ignore: Collection[str] = ()
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    custom: dict[str, Any] = {}
    for name, value in raw.items():
        if value is None or value == "":
            continue
        if name in names:
            fields[names[name]] = value
        elif name not in _ENVELOPE_FIELDS and name not in _LINK_FIELDS and name not in ignore:
            custom[name] = _without_attributes(value)
    fields["custom_fields"] = custom
    return fields


def _without_attributes(value: Any) -> Any:
    """Relationship fields such as ``Owner.Name`` come back as nested records."""
    if isinstance(value, Mapping):
        return {k: _without_attributes(v) for k, v in value.items() if k != "attributes"}
    return value


def _links(*candidates: tuple[str, Any]) -> list[SourceLink]:
    """Links to the ids given, skipping empty ones and objects the ADM doesn't hold."""
    links: list[SourceLink] = []
    for kind, record_id in candidates:
        if not isinstance(record_id, str) or not record_id:
            continue
        entity_type = _KEY_PREFIX_ENTITY_TYPES.get(record_id[:3])
        if entity_type is None:
            continue
        link = SourceLink(kind=kind, entity_type=entity_type, source_id=record_id)
        if link not in links:
            links.append(link)
    return links


def _deal_status(raw: Mapping[str, Any]) -> DealStatus | None:
    """Stage names differ per org, so this relies on Salesforce's own closed flags."""
    if _is_true(raw.get("IsWon")):
        return DealStatus.WON
    closed = raw.get("IsClosed")
    if closed is None:
        return None
    return DealStatus.LOST if _is_true(closed) else DealStatus.OPEN


def _is_true(value: Any) -> bool:
    return value is True or str(value).lower() == "true"


def _datetime(value: Any) -> Any:
    """Salesforce's ``2026-10-01T10:00:00.000+0000`` as ISO 8601, which Pydantic reads."""
    if isinstance(value, str):
        return _COMPACT_OFFSET.sub(r"\1:\2", value)
    return value


def _source_record(
    entity_type: str,
    raw: dict[str, Any],
    fields: dict[str, Any],
    links: Iterable[SourceLink],
    *,
    deleted: bool = False,
) -> SourceRecord:
    return SourceRecord(
        entity_type=entity_type,
        source_id=str(raw["Id"]),
        fields=fields,
        links=list(links),
        payload=raw,
        created_at=_datetime(raw.get("CreatedDate")),
        updated_at=_datetime(raw.get("SystemModstamp") or raw.get("LastModifiedDate")),
        deleted=deleted or _is_true(raw.get("IsDeleted")),
    )
