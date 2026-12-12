"""The resource layer: knows which Salesforce objects hold which data, and returns it raw.

Everything is read with SOQL through the ``queryAll`` resource, because unlike
``query`` it also returns deleted records (while they're in the Recycle Bin) and
archived activities:

- Everything: records that aren't deleted.
- Only changes: records whose ``SystemModstamp`` is at or after a time. Deleting a
  record updates its ``SystemModstamp``, so deletions arrive with ``IsDeleted`` set.

Salesforce pages query results itself, handing back a ``nextRecordsUrl`` until
``done`` is true.

https://developer.salesforce.com/docs/atlas.en-us.api_rest.meta/api_rest/resources_queryall.htm
https://developer.salesforce.com/docs/atlas.en-us.soql_sosl.meta/soql_sosl/sforce_api_calls_soql_select_dateformats.htm
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from agentbridge.connectors.salesforce.client import SalesforceClient
from agentbridge.core.exceptions import (
    ConfigurationError,
    ConnectorError,
    ResourceNotFoundError,
)

# Field names, including relationship paths such as Owner.Name. Checked because
# they're placed into SOQL text.
_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)*")
_RECORD_ID = re.compile(r"[A-Za-z0-9]{15}([A-Za-z0-9]{3})?")
_ENVELOPE_FIELDS = ("Id", "IsDeleted", "CreatedDate", "SystemModstamp")


@dataclass(frozen=True)
class SObject:
    name: str
    """The object's API name, e.g. ``Account``."""
    key_prefix: str
    """The first three characters of every id of this object, e.g. ``001``."""
    fields: tuple[str, ...]
    """Requested explicitly; SOQL has no ``SELECT *``. The envelope fields are added."""
    live_filter: str = "IsDeleted = false"
    """Which records a full sync reads."""


SOBJECTS = {
    sobject.name: sobject
    for sobject in (
        SObject(
            "Account",
            "001",
            (
                "Name",
                "Website",
                "Industry",
                "Description",
                "Phone",
                "NumberOfEmployees",
                "AnnualRevenue",
                "BillingCity",
                "BillingCountry",
                "Type",
                "ParentId",
                "OwnerId",
            ),
        ),
        SObject(
            "Contact",
            "003",
            (
                "FirstName",
                "LastName",
                "Email",
                "Phone",
                "Title",
                "Department",
                "MailingCity",
                "MailingCountry",
                "AccountId",
                "OwnerId",
            ),
        ),
        SObject(
            "Lead",
            "00Q",
            (
                "FirstName",
                "LastName",
                "Email",
                "Phone",
                "Title",
                "Company",
                "Industry",
                "Status",
                "LeadSource",
                "City",
                "Country",
                "IsConverted",
                "ConvertedContactId",
                "OwnerId",
            ),
            # A converted lead lives on as a contact, so only unconverted ones are read.
            live_filter="IsDeleted = false AND IsConverted = false",
        ),
        SObject(
            "Opportunity",
            "006",
            (
                "Name",
                "Amount",
                "StageName",
                "Probability",
                "IsClosed",
                "IsWon",
                "CloseDate",
                "Type",
                "LeadSource",
                "AccountId",
                "OwnerId",
            ),
        ),
        SObject(
            "Task",
            "00T",
            (
                "Subject",
                "Description",
                "TaskSubtype",
                "Status",
                "Priority",
                "ActivityDate",
                "WhoId",
                "WhatId",
                "AccountId",
                "OwnerId",
            ),
        ),
        SObject(
            "Event",
            "00U",
            (
                "Subject",
                "Description",
                "Location",
                "StartDateTime",
                "EndDateTime",
                "IsAllDayEvent",
                "WhoId",
                "WhatId",
                "AccountId",
                "OwnerId",
            ),
        ),
    )
}


class SalesforceResources:
    """Reads raw records from Salesforce, exactly as its REST API returns them.

    Every record carries Salesforce's ``attributes`` key, whose ``type`` names its object.

    Args:
        client: Sends the requests.
        extra_fields: More fields to read per object name, such as custom fields:
            ``{"Account": ["Tier__c"]}``.
    """

    def __init__(
        self,
        client: SalesforceClient,
        *,
        extra_fields: Mapping[str, Iterable[str]] | None = None,
    ) -> None:
        self._client = client
        self._extra_fields = {k: tuple(v) for k, v in (extra_fields or {}).items()}
        unknown = self._extra_fields.keys() - SOBJECTS.keys()
        if unknown:
            raise ConfigurationError(f"unknown Salesforce objects: {sorted(unknown)}")
        for name in (n for names in self._extra_fields.values() for n in names):
            if not _FIELD_NAME.fullmatch(name):
                raise ConfigurationError(f"not a Salesforce field name: {name!r}")

    async def check_access(self, sobject: SObject) -> None:
        """Make the smallest request that proves the credentials can read this object."""
        await self._client.get(
            self._client.data_path("query"), params={"q": f"SELECT Id FROM {sobject.name} LIMIT 1"}
        )

    async def records(
        self, sobject: SObject, *, changed_since: datetime | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Raw records of one object: all live ones, or all changed or deleted since a time."""
        condition = (
            sobject.live_filter
            if changed_since is None
            else f"SystemModstamp >= {soql_datetime(changed_since)}"
        )
        soql = f"SELECT {', '.join(self.fields(sobject))} FROM {sobject.name} WHERE {condition}"
        path = self._client.data_path("queryAll")
        page = await self._client.get(path, params={"q": soql})
        while True:
            for record in _records(page, path):
                yield record
            next_url = _next_records_url(page, path)
            if next_url is None:
                return
            path = next_url
            page = await self._client.get(next_url)

    async def record(self, sobject: SObject, record_id: str) -> dict[str, Any] | None:
        """One raw record, or ``None`` if it doesn't exist or was deleted."""
        if not _RECORD_ID.fullmatch(record_id):
            raise ConfigurationError(f"not a Salesforce record id: {record_id!r}")
        try:
            return await self._client.get(
                self._client.data_path(f"sobjects/{sobject.name}/{quote(record_id, safe='')}"),
                params={"fields": ",".join(self.fields(sobject))},
            )
        except ResourceNotFoundError:
            return None

    def fields(self, sobject: SObject) -> tuple[str, ...]:
        extra = self._extra_fields.get(sobject.name, ())
        return tuple(dict.fromkeys((*_ENVELOPE_FIELDS, *sobject.fields, *extra)))


def soql_datetime(moment: datetime) -> str:
    """A SOQL datetime literal, in UTC to the second, e.g. ``2026-10-01T09:30:00Z``."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _records(page: dict[str, Any], path: str) -> list[dict[str, Any]]:
    records = page.get("records")
    if not isinstance(records, list):
        raise ConnectorError(f"Salesforce {path} returned no 'records' list")
    for record in records:
        if not isinstance(record, dict) or "Id" not in record:
            raise ConnectorError(f"Salesforce {path} returned a record without an Id")
    return records


def _next_records_url(page: dict[str, Any], current: str) -> str | None:
    """The next page's path, or ``None`` on the last page."""
    if page.get("done") is True:
        return None
    following = page.get("nextRecordsUrl")
    if not isinstance(following, str) or not following.startswith("/services/data/"):
        raise ConnectorError(
            f"Salesforce {current} returned an unfinished result without a usable nextRecordsUrl"
        )
    if following == current:
        raise ConnectorError(f"Salesforce {current} returned the same page twice")
    return following
