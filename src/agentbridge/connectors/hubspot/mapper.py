"""Translates raw HubSpot records into source-neutral SourceRecords."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from agentbridge.normalization.mapper import Mapper
from agentbridge.normalization.models import (
    ActivityKind,
    DealStatus,
    EntityType,
    SourceLink,
    SourceRecord,
)

# HubSpot property name -> ADM field name. Other properties, such as an account's own
# custom ones, become custom fields.
_COMPANY_FIELDS = {
    "name": "name",
    "domain": "domain",
    "industry": "industry",
    "description": "description",
    "phone": "phone",
    "numberofemployees": "employee_count",
    "annualrevenue": "annual_revenue",
    "city": "city",
    "country": "country",
}
_CONTACT_FIELDS = {
    "firstname": "first_name",
    "lastname": "last_name",
    "email": "email",
    "phone": "phone",
    "jobtitle": "job_title",
    "lifecyclestage": "lifecycle_stage",
    "city": "city",
    "country": "country",
}
_DEAL_FIELDS = {
    "dealname": "name",
    "amount": "amount",
    "deal_currency_code": "currency",
    "dealstage": "stage",
    "pipeline": "pipeline",
    "closedate": "close_date",
}
_DEAL_STATUS_PROPERTIES = frozenset({"hs_is_closed", "hs_is_closed_won"})

# Five HubSpot object types all become activities.
_ACTIVITIES: dict[str, tuple[ActivityKind, dict[str, str]]] = {
    "calls": (ActivityKind.CALL, {"hs_call_title": "subject", "hs_call_body": "body"}),
    "emails": (ActivityKind.EMAIL, {"hs_email_subject": "subject", "hs_email_text": "body"}),
    "meetings": (ActivityKind.MEETING, {"hs_meeting_title": "subject", "hs_meeting_body": "body"}),
    "notes": (ActivityKind.NOTE, {"hs_note_body": "body"}),
    "tasks": (ActivityKind.TASK, {"hs_task_subject": "subject", "hs_task_body": "body"}),
}

# Already on the record's envelope, so not worth repeating as custom fields.
_ENVELOPE_PROPERTIES = frozenset(
    {"createdate", "hs_createdate", "hs_lastmodifieddate", "lastmodifieddate", "hs_object_id"}
)

_LINKED_ENTITY_TYPES = {
    "companies": EntityType.COMPANY,
    "contacts": EntityType.CONTACT,
    "deals": EntityType.DEAL,
}


class HubSpotMapper(Mapper):
    """Maps raw records from ``HubSpotResources``.

    Activity source ids include their type, e.g. ``calls:123``, because five HubSpot
    object types all become the ``activity`` entity type.

    Subclass to change how an entity is mapped, and pass an instance as the connector's
    ``mapper``.
    """

    def map_company(self, raw: dict[str, Any]) -> SourceRecord:
        return _source_record(EntityType.COMPANY, raw, _fields(raw, _COMPANY_FIELDS))

    def map_contact(self, raw: dict[str, Any]) -> SourceRecord:
        return _source_record(
            EntityType.CONTACT, raw, _fields(raw, _CONTACT_FIELDS), link_kind="works_at"
        )

    def map_deal(self, raw: dict[str, Any]) -> SourceRecord:
        fields = _fields(raw, _DEAL_FIELDS, ignore=_DEAL_STATUS_PROPERTIES)
        if "close_date" in fields:
            # HubSpot sends a date and time; the ADM's close_date is only the date.
            fields["close_date"] = str(fields["close_date"])[:10]
        fields["status"] = _deal_status(raw.get("properties") or {})
        return _source_record(EntityType.DEAL, raw, fields)

    def map_activity(self, raw: dict[str, Any]) -> SourceRecord:
        object_type = raw["objectType"]
        kind, names = _ACTIVITIES[object_type]
        fields = _fields(raw, {**names, "hs_timestamp": "occurred_at"})
        fields["kind"] = kind
        return _source_record(
            EntityType.ACTIVITY, raw, fields, source_id=f"{object_type}:{raw['id']}"
        )


def _fields(
    raw: dict[str, Any], names: Mapping[str, str], *, ignore: Collection[str] = ()
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    custom: dict[str, Any] = {}
    for name, value in (raw.get("properties") or {}).items():
        if value in (None, ""):  # HubSpot reports an unset property either way.
            continue
        if name in names:
            fields[names[name]] = value
        elif name not in _ENVELOPE_PROPERTIES and name not in ignore:
            custom[name] = value
    fields["custom_fields"] = custom
    return fields


def _deal_status(properties: Mapping[str, Any]) -> DealStatus | None:
    """Stage names differ per account, so this relies on HubSpot's own closed flags."""
    if _is_true(properties.get("hs_is_closed_won")):
        return DealStatus.WON
    closed = properties.get("hs_is_closed")
    if closed in (None, ""):
        return None
    return DealStatus.LOST if _is_true(closed) else DealStatus.OPEN


def _is_true(value: Any) -> bool:
    return str(value).lower() == "true"


def _source_record(
    entity_type: str,
    raw: dict[str, Any],
    fields: dict[str, Any],
    *,
    source_id: str | None = None,
    link_kind: str = "associated_with",
) -> SourceRecord:
    deleted = bool(raw.get("archived"))
    return SourceRecord(
        entity_type=entity_type,
        source_id=source_id or str(raw["id"]),
        fields=fields,
        links=[
            SourceLink(
                kind=link_kind,
                entity_type=_LINKED_ENTITY_TYPES[linked_type],
                source_id=str(entry["toObjectId"]),
            )
            for linked_type, entries in raw.get("associations", {}).items()
            for entry in entries
        ],
        payload=raw,
        created_at=raw.get("createdAt"),
        updated_at=(raw.get("archivedAt") if deleted else None) or raw.get("updatedAt"),
        deleted=deleted,
    )
