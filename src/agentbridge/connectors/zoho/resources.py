"""The resource layer: knows which Zoho CRM modules hold which data, and returns it raw.

- Everything: the module's records endpoint, page by page. Pages past the first
  2,000 records need the ``page_token`` Zoho returns, so it is always followed.
- Only changes: the same endpoint with an ``If-Modified-Since`` header. Zoho answers
  304 when nothing changed.
- Deletions: the module's ``deleted`` endpoint, which lists records in the Recycle
  Bin and permanently deleted ones, and also honours ``If-Modified-Since``.

Every request names its fields, as Zoho requires, at most 50 per request.

https://www.zoho.com/crm/developer/docs/api/v8/get-records.html
https://www.zoho.com/crm/developer/docs/api/v8/get-deleted-records.html
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from agentbridge.connectors.zoho.client import ZohoClient
from agentbridge.core.exceptions import (
    ConfigurationError,
    ConnectorError,
    ResourceNotFoundError,
)

_PAGE_SIZE = 200  # Zoho's maximum.
_MAX_FIELDS = 50  # Zoho refuses requests for more fields than this.
_ENVELOPE_FIELDS = ("Created_Time", "Modified_Time")

MODULE_KEY = "_module"
"""Added to each raw record: the API name of the module it came from."""
DELETED_KEY = "_deleted"
"""Added to raw records from the deleted endpoint, set to ``True``."""


@dataclass(frozen=True)
class Module:
    name: str
    """The module's API name, e.g. ``Accounts``."""
    fields: tuple[str, ...]
    """Requested explicitly, as Zoho requires. The envelope fields are added."""
    tracks_deletions: bool = True
    """Whether Zoho's deleted records endpoint covers this module."""


MODULES = {
    module.name: module
    for module in (
        Module(
            "Accounts",
            (
                "Account_Name",
                "Website",
                "Industry",
                "Description",
                "Phone",
                "Employees",
                "Annual_Revenue",
                "Billing_City",
                "Billing_Country",
                "Account_Type",
                "Parent_Account",
                "Owner",
            ),
        ),
        Module(
            "Contacts",
            (
                "First_Name",
                "Last_Name",
                "Email",
                "Phone",
                "Mobile",
                "Title",
                "Department",
                "Mailing_City",
                "Mailing_Country",
                "Account_Name",
                "Lead_Source",
                "Owner",
            ),
        ),
        Module(
            "Leads",
            (
                "First_Name",
                "Last_Name",
                "Email",
                "Phone",
                "Mobile",
                "Designation",
                "Company",
                "Industry",
                "Lead_Status",
                "Lead_Source",
                "City",
                "Country",
                "Owner",
            ),
        ),
        Module(
            "Deals",
            (
                "Deal_Name",
                "Amount",
                "Stage",
                "Probability",
                "Closing_Date",
                "Pipeline",
                "Type",
                "Lead_Source",
                "Account_Name",
                "Contact_Name",
                "Owner",
            ),
        ),
        Module(
            "Calls",
            (
                "Subject",
                "Description",
                "Call_Type",
                "Call_Start_Time",
                "Call_Duration",
                "Who_Id",
                "What_Id",
                "Owner",
            ),
        ),
        Module(
            "Events",
            (
                "Event_Title",
                "Description",
                "Start_DateTime",
                "End_DateTime",
                "Venue",
                "Who_Id",
                "What_Id",
                "Owner",
            ),
        ),
        Module(
            "Tasks",
            (
                "Subject",
                "Description",
                "Due_Date",
                "Status",
                "Priority",
                "Who_Id",
                "What_Id",
                "Owner",
            ),
        ),
        Module(
            "Notes",
            ("Note_Title", "Note_Content", "Parent_Id", "Owner"),
            tracks_deletions=False,
        ),
    )
}


class ZohoResources:
    """Reads raw records from Zoho CRM.

    Each raw record is the record as Zoho returned it plus ``_module``, the module's
    API name. Deleted records are the deleted endpoint's entries plus ``_module`` and
    ``_deleted: True``.

    Args:
        client: Sends the requests.
        extra_fields: More fields to read per module, such as custom fields:
            ``{"Accounts": ["Tier"]}``.
    """

    def __init__(
        self,
        client: ZohoClient,
        *,
        extra_fields: Mapping[str, Iterable[str]] | None = None,
    ) -> None:
        self._client = client
        self._extra_fields = {k: tuple(v) for k, v in (extra_fields or {}).items()}
        unknown = self._extra_fields.keys() - MODULES.keys()
        if unknown:
            raise ConfigurationError(f"unknown Zoho CRM modules: {sorted(unknown)}")
        for module in MODULES.values():
            count = len(self.fields(module))
            if count > _MAX_FIELDS:
                raise ConfigurationError(
                    f"Zoho CRM reads at most {_MAX_FIELDS} fields per request; "
                    f"{module.name} would need {count}"
                )

    async def check_access(self, module: Module) -> None:
        """Make the smallest request that proves the credentials can read this module."""
        await self._client.get(
            self._client.crm_path(module.name),
            params={"fields": module.fields[0], "per_page": 1},
        )

    async def records(
        self, module: Module, *, changed_since: datetime | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Raw records of one module: all, or those changed since a time, then the deleted."""
        headers = {} if changed_since is None else {"If-Modified-Since": _http_time(changed_since)}
        path = self._client.crm_path(module.name)
        params = {"fields": ",".join(self.fields(module)), "per_page": _PAGE_SIZE}
        async for page in _pages(self._client, path, params, headers, use_tokens=True):
            for record in page:
                yield {**record, MODULE_KEY: module.name}

        if not module.tracks_deletions:
            return
        path = self._client.crm_path(f"{module.name}/deleted")
        params = {"type": "all", "per_page": _PAGE_SIZE}
        async for page in _pages(self._client, path, params, headers, use_tokens=False):
            for entry in page:
                moment = entry.get("deleted_time")
                if (
                    changed_since is not None
                    and moment is not None
                    and _timestamp(moment, path) < changed_since
                ):
                    continue
                yield {**entry, MODULE_KEY: module.name, DELETED_KEY: True}

    async def record(self, module: Module, record_id: str) -> dict[str, Any] | None:
        """One raw record, or ``None`` if it doesn't exist."""
        path = self._client.crm_path(f"{module.name}/{quote(record_id, safe='')}")
        try:
            body = await self._client.get(path, params={"fields": ",".join(self.fields(module))})
        except ResourceNotFoundError:
            return None
        records = _data(body, path)
        return {**records[0], MODULE_KEY: module.name} if records else None

    def fields(self, module: Module) -> tuple[str, ...]:
        extra = self._extra_fields.get(module.name, ())
        return tuple(dict.fromkeys((*module.fields, *_ENVELOPE_FIELDS, *extra)))


async def _pages(
    client: ZohoClient,
    path: str,
    params: Mapping[str, Any],
    headers: Mapping[str, str],
    *,
    use_tokens: bool,
) -> AsyncIterator[list[dict[str, Any]]]:
    """Each page's records. Zoho says in ``info`` whether more follow, and how to ask."""
    page_number = 1
    token: str | None = None
    while True:
        cursor = {"page_token": token} if token else {"page": page_number}
        body = await client.get(path, params={**params, **cursor}, headers=headers)
        records = _data(body, path)
        yield records
        info = body.get("info")
        if not isinstance(info, dict) or info.get("more_records") is not True or not records:
            return
        next_token = info.get("next_page_token") if use_tokens else None
        if isinstance(next_token, str) and next_token:
            if next_token == token:
                raise ConnectorError(f"Zoho CRM {path} returned the same page token twice")
            token = next_token
        else:
            page_number += 1


def _data(body: dict[str, Any], path: str) -> list[dict[str, Any]]:
    if not body:  # 204 or 304: nothing to return.
        return []
    records = body.get("data")
    if not isinstance(records, list):
        raise ConnectorError(f"Zoho CRM {path} returned no 'data' list")
    for record in records:
        if not isinstance(record, dict) or "id" not in record:
            raise ConnectorError(f"Zoho CRM {path} returned a record without an id")
    return records


def _http_time(moment: datetime) -> str:
    """The ISO 8601 time Zoho expects in If-Modified-Since."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _timestamp(value: Any, path: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ConnectorError(f"Zoho CRM {path} returned an unreadable time: {value!r}") from exc
