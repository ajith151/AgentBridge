"""The resource layer: knows which HubSpot endpoints hold which data, and returns it raw.

Which endpoint it uses depends on what is needed:

- Everything: the list endpoint, which has no limit on how many records it returns.
- Only changes: the search endpoint, the only one that can filter by modification
  time. It stops at 10,000 results per query, so longer runs are split into windows.
- Deletions: the list endpoint with ``archived=true``, because search never returns
  archived records and can't filter them by time.

Neither search nor batch reads return associations, so they are always read from
the associations batch endpoint, giving every record the same shape.

https://developers.hubspot.com/docs/api-reference/latest/crm/search-the-crm
https://developers.hubspot.com/docs/api-reference/latest/crm/associations/associate-records/guide
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote

from agentbridge.connectors.hubspot.client import HubSpotClient
from agentbridge.core.exceptions import (
    ConfigurationError,
    ConnectorError,
    ResourceNotFoundError,
)

_LIST_PAGE_SIZE = 100
_SEARCH_PAGE_SIZE = 200  # HubSpot's maximum; larger pages make fewer rate-limited calls.
_SEARCH_RESULT_CAP = 10_000  # Paging past this many results of one query returns a 400.


@dataclass(frozen=True)
class ObjectType:
    name: str
    """Identifies this type in ``extra_properties``, raw records and association keys."""
    type_id: str
    """Used in URLs: HubSpot only accepts names there for some object types."""
    modified_property: str
    properties: tuple[str, ...]
    """Requested explicitly because HubSpot otherwise returns only a few defaults."""
    associations: tuple[str, ...] = ()
    """Names of the object types this one links to. Each link is read from one side only."""


OBJECT_TYPES = {
    object_type.name: object_type
    for object_type in (
        ObjectType(
            "companies",
            "0-2",
            "hs_lastmodifieddate",
            (
                "name",
                "domain",
                "industry",
                "description",
                "phone",
                "numberofemployees",
                "annualrevenue",
                "city",
                "country",
                "createdate",
                "hs_lastmodifieddate",
            ),
        ),
        ObjectType(
            "contacts",
            "0-1",
            "lastmodifieddate",
            (
                "firstname",
                "lastname",
                "email",
                "phone",
                "jobtitle",
                "lifecyclestage",
                "city",
                "country",
                "createdate",
                "lastmodifieddate",
            ),
            ("companies",),
        ),
        ObjectType(
            "deals",
            "0-3",
            "hs_lastmodifieddate",
            (
                "dealname",
                "amount",
                "deal_currency_code",
                "dealstage",
                "pipeline",
                "closedate",
                "hs_is_closed",
                "hs_is_closed_won",
                "createdate",
                "hs_lastmodifieddate",
            ),
            ("companies", "contacts"),
        ),
        ObjectType(
            "calls",
            "0-48",
            "hs_lastmodifieddate",
            (
                "hs_call_title",
                "hs_call_body",
                "hs_call_direction",
                "hs_call_duration",
                "hs_call_status",
                "hs_timestamp",
                "hs_createdate",
                "hs_lastmodifieddate",
            ),
            ("companies", "contacts", "deals"),
        ),
        ObjectType(
            "emails",
            "0-49",
            "hs_lastmodifieddate",
            (
                "hs_email_subject",
                "hs_email_text",
                "hs_email_direction",
                "hs_email_status",
                "hs_timestamp",
                "hs_createdate",
                "hs_lastmodifieddate",
            ),
            ("companies", "contacts", "deals"),
        ),
        ObjectType(
            "meetings",
            "0-47",
            "hs_lastmodifieddate",
            (
                "hs_meeting_title",
                "hs_meeting_body",
                "hs_meeting_start_time",
                "hs_meeting_end_time",
                "hs_timestamp",
                "hs_createdate",
                "hs_lastmodifieddate",
            ),
            ("companies", "contacts", "deals"),
        ),
        ObjectType(
            "notes",
            "0-46",
            "hs_lastmodifieddate",
            ("hs_note_body", "hs_timestamp", "hs_createdate", "hs_lastmodifieddate"),
            ("companies", "contacts", "deals"),
        ),
        ObjectType(
            "tasks",
            "0-27",
            "hs_lastmodifieddate",
            (
                "hs_task_subject",
                "hs_task_body",
                "hs_task_status",
                "hs_task_priority",
                "hs_timestamp",
                "hs_createdate",
                "hs_lastmodifieddate",
            ),
            ("companies", "contacts", "deals"),
        ),
    )
}


class HubSpotResources:
    """Reads raw CRM objects from HubSpot.

    Each raw record is the object as HubSpot returned it, plus two keys: ``objectType``,
    the name of its object type, and ``associations``, HubSpot's link entries by
    linked object type name.

    Args:
        client: Sends the requests.
        extra_properties: More properties to request per object type name.
    """

    def __init__(
        self,
        client: HubSpotClient,
        *,
        extra_properties: Mapping[str, Iterable[str]] | None = None,
    ) -> None:
        self._client = client
        self._extra_properties = {k: tuple(v) for k, v in (extra_properties or {}).items()}
        unknown = self._extra_properties.keys() - OBJECT_TYPES.keys()
        if unknown:
            raise ConfigurationError(f"unknown HubSpot object types: {sorted(unknown)}")

    async def check_access(self, object_type: ObjectType) -> None:
        """Make the smallest request that proves the credentials can read this type."""
        await self._client.get(_objects_path(object_type), params={"limit": 1})

    async def records(
        self, object_type: ObjectType, *, changed_since: datetime | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Raw records of one type: all, or those changed since a time, then the archived."""
        pages = (
            self._list_pages(object_type)
            if changed_since is None
            else self._search_pages(object_type, changed_since)
        )
        async for page in pages:
            links = await self._read_associations(object_type, [obj["id"] for obj in page])
            for obj in page:
                yield _raw_record(object_type, obj, links.get(str(obj["id"]), {}))

        path = _objects_path(object_type)
        async for page in self._list_pages(object_type, archived=True):
            for obj in page:
                # Trust the record itself, not the query: treating a live record as
                # deleted would silently remove it if the parameter were ever ignored.
                if not obj.get("archived"):
                    continue
                moment = obj.get("archivedAt") or obj.get("updatedAt")
                if (
                    changed_since is None
                    or moment is None
                    or _timestamp(moment, path) >= changed_since
                ):
                    yield _raw_record(object_type, obj, {})

    async def record(self, object_type: ObjectType, object_id: str) -> dict[str, Any] | None:
        """One raw record, or ``None`` if it doesn't exist."""
        try:
            obj = await self._client.get(
                f"{_objects_path(object_type)}/{quote(object_id, safe='')}",
                params={"properties": ",".join(self._properties(object_type))},
            )
        except ResourceNotFoundError:
            return None
        links = await self._read_associations(object_type, [object_id])
        return _raw_record(object_type, obj, links.get(object_id, {}))

    async def _list_pages(
        self, object_type: ObjectType, *, archived: bool = False
    ) -> AsyncIterator[list[dict[str, Any]]]:
        path = _objects_path(object_type)
        params: dict[str, Any] = {
            "limit": _LIST_PAGE_SIZE,
            "properties": ",".join(self._properties(object_type)),
        }
        if archived:
            params["archived"] = "true"
        after = None
        while True:
            page = await self._client.get(
                path, params=params if after is None else {**params, "after": after}
            )
            yield _results(page, path)
            next_after = _next_after(page, after, path)
            if next_after is None:
                return
            after = next_after

    async def _search_pages(
        self, object_type: ObjectType, start: datetime
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """Pages of records changed since ``start``, oldest first.

        When a query nears the 10,000 result cap, a new query continues from the
        last modification time seen. The time filter is inclusive, so records at
        that exact time come back twice rather than being missed.
        """
        path = f"{_objects_path(object_type)}/search"
        window_start = _to_millis(start)
        while True:
            seen = 0
            after = "0"
            while True:
                page = await self._client.post(
                    path,
                    json=self._search_body(object_type, window_start, after),
                    idempotent=True,
                )
                results = _results(page, path)
                yield results
                seen += len(results)
                next_after = _next_after(page, after, path)
                if next_after is None or not results:
                    return
                after = next_after
                if seen + _SEARCH_PAGE_SIZE > _SEARCH_RESULT_CAP:
                    break

            next_start = _to_millis(_timestamp(results[-1].get("updatedAt"), path))
            if next_start <= window_start:
                raise ConnectorError(
                    f"HubSpot {path}: over {_SEARCH_RESULT_CAP} {object_type.name} share one "
                    "modification time, which search can't page past; run a full sync instead"
                )
            window_start = next_start

    def _search_body(
        self, object_type: ObjectType, window_start: int, after: str
    ) -> dict[str, Any]:
        modified = object_type.modified_property
        return {
            "filterGroups": [
                {
                    "filters": [
                        {"propertyName": modified, "operator": "GTE", "value": str(window_start)}
                    ]
                }
            ],
            "sorts": [{"propertyName": modified, "direction": "ASCENDING"}],
            "properties": list(self._properties(object_type)),
            "limit": _SEARCH_PAGE_SIZE,
            "after": after,
        }

    async def _read_associations(
        self, object_type: ObjectType, object_ids: Sequence[str]
    ) -> dict[str, dict[str, list[Any]]]:
        """Each record's links, by record id and then by linked object type name.

        Pages are always within the endpoint's limit of 1,000 ids per request.
        """
        links: dict[str, dict[str, list[Any]]] = {str(i): {} for i in object_ids}
        if not object_ids:
            return links
        for target_name in object_type.associations:
            target = OBJECT_TYPES[target_name]
            path = (
                f"/crm/associations/{{version}}/{object_type.type_id}/{target.type_id}/batch/read"
            )
            page = await self._client.post(
                path, json={"inputs": [{"id": str(i)} for i in object_ids]}, idempotent=True
            )
            # Records without links may be left out or reported under "errors" (a 207).
            for item in _list_field(page, "results", path):
                from_id = item.get("from", {}).get("id") if isinstance(item, dict) else None
                if from_id is None:
                    raise ConnectorError(f"HubSpot {path} returned a result without from.id")
                links.setdefault(str(from_id), {})[target_name] = item.get("to") or []
        return links

    def _properties(self, object_type: ObjectType) -> tuple[str, ...]:
        extra = self._extra_properties.get(object_type.name, ())
        return tuple(dict.fromkeys((*object_type.properties, *extra)))


def _objects_path(object_type: ObjectType) -> str:
    return f"/crm/objects/{{version}}/{object_type.type_id}"


def _raw_record(
    object_type: ObjectType, obj: dict[str, Any], links: dict[str, list[Any]]
) -> dict[str, Any]:
    return {**obj, "objectType": object_type.name, "associations": links}


def _results(page: dict[str, Any], path: str) -> list[dict[str, Any]]:
    results = _list_field(page, "results", path)
    for obj in results:
        if not isinstance(obj, dict) or "id" not in obj:
            raise ConnectorError(f"HubSpot {path} returned a result without an id")
    return results


def _list_field(page: dict[str, Any], field: str, path: str) -> list[Any]:
    value = page.get(field)
    if not isinstance(value, list):
        raise ConnectorError(f"HubSpot {path} returned no {field!r} list")
    return value


def _next_after(page: dict[str, Any], current: Any, path: str) -> Any:
    """The next page's cursor, or ``None`` on the last page."""
    paging = page.get("paging")
    following = paging.get("next") if isinstance(paging, dict) else None
    after = following.get("after") if isinstance(following, dict) else None
    if not after:
        return None
    if after == current:
        raise ConnectorError(f"HubSpot {path} returned the same page cursor twice: {after!r}")
    return after


def _timestamp(value: Any, path: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ConnectorError(f"HubSpot {path} returned an unreadable time: {value!r}") from exc


def _to_millis(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)
