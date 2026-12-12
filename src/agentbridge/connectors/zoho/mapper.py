"""Translates raw Zoho CRM records into source-neutral SourceRecords."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Any

from agentbridge.connectors.zoho.resources import DELETED_KEY, MODULE_KEY
from agentbridge.normalization.mapper import Mapper, domain_from_website
from agentbridge.normalization.models import (
    ActivityKind,
    DealStatus,
    EntityType,
    SourceLink,
    SourceRecord,
)

# Zoho field API name -> ADM field name. Other fields, such as an organisation's own
# custom ones, become custom fields.
_ACCOUNT_FIELDS = {
    "Account_Name": "name",
    "Industry": "industry",
    "Description": "description",
    "Phone": "phone",
    "Employees": "employee_count",
    "Annual_Revenue": "annual_revenue",
    "Billing_City": "city",
    "Billing_Country": "country",
}
_CONTACT_FIELDS = {
    "First_Name": "first_name",
    "Last_Name": "last_name",
    "Email": "email",
    "Phone": "phone",
    "Title": "job_title",
    "Mailing_City": "city",
    "Mailing_Country": "country",
}
_LEAD_FIELDS = {
    "First_Name": "first_name",
    "Last_Name": "last_name",
    "Email": "email",
    "Phone": "phone",
    "Designation": "job_title",
    "City": "city",
    "Country": "country",
}
_DEAL_FIELDS = {
    "Deal_Name": "name",
    "Amount": "amount",
    "Currency": "currency",  # Only in organisations with multiple currencies.
    "Stage": "stage",
    "Closing_Date": "close_date",
}

# Module -> (kind, subject field, body field, time field)
_ACTIVITIES: dict[str, tuple[ActivityKind, str, str, str]] = {
    "Calls": (ActivityKind.CALL, "Subject", "Description", "Call_Start_Time"),
    "Events": (ActivityKind.MEETING, "Event_Title", "Description", "Start_DateTime"),
    "Tasks": (ActivityKind.TASK, "Subject", "Description", "Due_Date"),
    "Notes": (ActivityKind.NOTE, "Note_Title", "Note_Content", "Created_Time"),
}

# Read into the envelope or links, so not repeated as custom fields.
_ENVELOPE_FIELDS = frozenset({"id", "Created_Time", "Modified_Time", MODULE_KEY, DELETED_KEY})

# Where a linked record lives, by module: (entity type, id prefix). Leads share the
# contact entity type with contacts, so their ids carry a prefix.
_LINKED_MODULES: dict[str, tuple[str, str]] = {
    "Accounts": (EntityType.COMPANY, ""),
    "Contacts": (EntityType.CONTACT, ""),
    "Leads": (EntityType.CONTACT, "leads:"),
    "Deals": (EntityType.DEAL, ""),
}


class ZohoMapper(Mapper):
    """Maps raw records from ``ZohoResources``.

    Leads become ``contact`` records with ``lifecycle_stage="lead"`` and ids such as
    ``leads:123``, so they never collide with contacts. Calls, events (meetings),
    tasks and notes become ``activity`` records with ids such as ``calls:123``.

    Zoho stage names are set per organisation, so whether a deal is won or lost is
    read from its stage name: by default a stage containing "closed" and "won" (or
    "lost") counts. Pass your own stage names when they differ.

    Args:
        won_stages: Stage names that mean the deal was won.
        lost_stages: Stage names that mean the deal was lost.
    """

    def __init__(
        self,
        *,
        won_stages: Iterable[str] | None = None,
        lost_stages: Iterable[str] | None = None,
    ) -> None:
        self._won_stages = None if won_stages is None else frozenset(won_stages)
        self._lost_stages = None if lost_stages is None else frozenset(lost_stages)

    def map_company(self, raw: dict[str, Any]) -> SourceRecord:
        if raw.get(DELETED_KEY):
            return _deleted(EntityType.COMPANY, raw)
        fields = _fields(raw, _ACCOUNT_FIELDS, ignore={"Parent_Account"})
        domain = domain_from_website(raw.get("Website"))
        if domain:
            fields["domain"] = domain
        links = _links(("subsidiary_of", "Accounts", raw.get("Parent_Account")))
        return _source_record(EntityType.COMPANY, raw, fields, links)

    def map_contact(self, raw: dict[str, Any]) -> SourceRecord:
        if raw.get(DELETED_KEY):
            return _deleted(EntityType.CONTACT, raw)
        if raw.get(MODULE_KEY) == "Leads":
            fields = _fields(raw, _LEAD_FIELDS)
            fields["lifecycle_stage"] = "lead"
            return _source_record(EntityType.CONTACT, raw, fields, [])
        fields = _fields(raw, _CONTACT_FIELDS, ignore={"Account_Name"})
        links = _links(("works_at", "Accounts", raw.get("Account_Name")))
        return _source_record(EntityType.CONTACT, raw, fields, links)

    def map_deal(self, raw: dict[str, Any]) -> SourceRecord:
        if raw.get(DELETED_KEY):
            return _deleted(EntityType.DEAL, raw)
        fields = _fields(raw, _DEAL_FIELDS, ignore={"Account_Name", "Contact_Name", "Pipeline"})
        pipeline = _lookup_name(raw.get("Pipeline"))
        if pipeline:
            fields["pipeline"] = pipeline
        fields["status"] = self._deal_status(raw.get("Stage"))
        links = _links(
            ("associated_with", "Accounts", raw.get("Account_Name")),
            ("associated_with", "Contacts", raw.get("Contact_Name")),
        )
        return _source_record(EntityType.DEAL, raw, fields, links)

    def map_activity(self, raw: dict[str, Any]) -> SourceRecord:
        module = raw[MODULE_KEY]
        if module not in _ACTIVITIES:
            raise ValueError(f"Zoho CRM {module!r} records are not activities")
        if raw.get(DELETED_KEY):
            return _deleted(EntityType.ACTIVITY, raw)
        kind, subject, body, time = _ACTIVITIES[module]
        fields = _fields(
            raw,
            {subject: "subject", body: "body"},
            ignore={"Who_Id", "What_Id", "Parent_Id", "$se_module", time},
        )
        fields["kind"] = kind
        moment = raw.get(time)
        if isinstance(moment, str) and len(moment) == 10:
            # A task's due date has no time of day; midnight UTC stands in for one.
            moment = f"{moment}T00:00:00+00:00"
        fields["occurred_at"] = moment or raw.get("Created_Time")
        related_module = raw.get("$se_module") or _parent_module(raw.get("Parent_Id"))
        links = _links(
            ("associated_with", "Contacts", raw.get("Who_Id")),
            ("associated_with", related_module, raw.get("What_Id")),
            ("associated_with", related_module, raw.get("Parent_Id")),
        )
        return _source_record(EntityType.ACTIVITY, raw, fields, links)

    def _deal_status(self, stage: Any) -> DealStatus | None:
        if not isinstance(stage, str) or not stage:
            return None
        if self._won_stages is not None or self._lost_stages is not None:
            if stage in (self._won_stages or ()):
                return DealStatus.WON
            if stage in (self._lost_stages or ()):
                return DealStatus.LOST
            return DealStatus.OPEN
        words = stage.lower()
        if "closed" in words and "won" in words:
            return DealStatus.WON
        if "closed" in words and "lost" in words:
            return DealStatus.LOST
        return DealStatus.OPEN


PREFIXED_MODULES = frozenset({*_ACTIVITIES, "Leads"})
"""Modules whose records' source ids start with the module's name, e.g. ``leads:123``,
because they share an entity type with another module."""


def source_id(raw: Mapping[str, Any]) -> str:
    """A raw record's ADM source id, e.g. ``123``, ``leads:123`` or ``calls:456``."""
    module = raw[MODULE_KEY]
    record_id = str(raw["id"])
    return f"{module.lower()}:{record_id}" if module in PREFIXED_MODULES else record_id


def _fields(
    raw: dict[str, Any], names: Mapping[str, str], *, ignore: Collection[str] = ()
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    custom: dict[str, Any] = {}
    for name, value in raw.items():
        if value is None or value == "" or value == []:
            continue
        if name in names:
            fields[names[name]] = value
        elif name not in _ENVELOPE_FIELDS and name not in ignore and not name.startswith("$"):
            # Keys starting with $ are Zoho's own bookkeeping, e.g. $approved.
            custom[name] = value
    fields["custom_fields"] = custom
    return fields


def _lookup_id(value: Any) -> str | None:
    """Zoho lookup fields look like ``{"name": "ABC Technologies", "id": "4150868000001"}``."""
    if isinstance(value, Mapping):
        value = value.get("id")
    return str(value) if isinstance(value, str | int) and str(value) else None


def _lookup_name(value: Any) -> str | None:
    if isinstance(value, Mapping):
        value = value.get("name")
    return value if isinstance(value, str) and value else None


def _parent_module(parent: Any) -> str | None:
    """The module of a note's parent record: ``{"module": {"api_name": "Deals"}, "id": ...}``."""
    module = parent.get("module") if isinstance(parent, Mapping) else None
    if isinstance(module, Mapping):
        module = module.get("api_name")
    return module if isinstance(module, str) else None


def _links(*candidates: tuple[str, str | None, Any]) -> list[SourceLink]:
    """Links to the lookups given, skipping empty ones and modules the ADM doesn't hold."""
    links: list[SourceLink] = []
    for kind, module, value in candidates:
        target = _LINKED_MODULES.get(module or "")
        record_id = _lookup_id(value)
        if target is None or record_id is None:
            continue
        entity_type, prefix = target
        link = SourceLink(kind=kind, entity_type=entity_type, source_id=f"{prefix}{record_id}")
        if link not in links:
            links.append(link)
    return links


def _deleted(entity_type: str, raw: dict[str, Any]) -> SourceRecord:
    return SourceRecord(
        entity_type=entity_type,
        source_id=source_id(raw),
        payload=raw,
        updated_at=raw.get("deleted_time"),
        deleted=True,
    )


def _source_record(
    entity_type: str, raw: dict[str, Any], fields: dict[str, Any], links: list[SourceLink]
) -> SourceRecord:
    return SourceRecord(
        entity_type=entity_type,
        source_id=source_id(raw),
        fields=fields,
        links=links,
        payload=raw,
        created_at=raw.get("Created_Time"),
        updated_at=raw.get("Modified_Time"),
    )
