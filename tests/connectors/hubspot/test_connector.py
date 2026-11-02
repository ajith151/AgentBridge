"""HubSpotConnector tests, against a fake server that enforces HubSpot's documented limits."""

import json
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentbridge import (
    AgentBridge,
    AuthenticationError,
    ConfigurationError,
    ConnectorError,
    PermissionDeniedError,
)
from agentbridge.connectors.hubspot import (
    AccessTokenAuth,
    HubSpotClient,
    HubSpotConnector,
)
from agentbridge.normalization import SourceRecord

FIXTURES = Path(__file__).parent / "fixtures"
COMPANIES, CONTACTS, DEALS = "0-2", "0-1", "0-3"
CALLS, EMAILS, MEETINGS, NOTES, TASKS = "0-48", "0-49", "0-47", "0-46", "0-27"
OCT_1 = datetime(2026, 10, 1, tzinfo=UTC)


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def iso(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def company(object_id: int, modified: datetime = OCT_1) -> dict[str, Any]:
    return {
        "id": str(object_id),
        "properties": {"name": f"Company {object_id}", "hs_lastmodifieddate": iso(modified)},
        "createdAt": iso(OCT_1),
        "updatedAt": iso(modified),
        "archived": False,
    }


class FakeHubSpot:
    """Serves objects the way HubSpot documents, refusing what HubSpot would refuse."""

    def __init__(self) -> None:
        self.objects: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.archived: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.links: dict[tuple[str, str], dict[str, list[int]]] = defaultdict(dict)
        self.requests: list[httpx.Request] = []
        self.ignore_archived_param = False

    def client(self) -> HubSpotClient:
        async def no_sleep(seconds: float) -> None:
            pass

        return HubSpotClient(
            AccessTokenAuth("test-token"),
            transport=httpx.MockTransport(self.handle),
            sleep=no_sleep,
        )

    def connector(self, **options: Any) -> HubSpotConnector:
        return HubSpotConnector(client=self.client(), **options)

    def requests_to(self, pattern: str) -> list[httpx.Request]:
        return [r for r in self.requests if re.search(pattern, r.url.path)]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if match := re.fullmatch(r"/crm/objects/2026-09/([\d-]+)", path):
            return self._list(match[1], request)
        if match := re.fullmatch(r"/crm/objects/2026-09/([\d-]+)/search", path):
            return self._search(match[1], request)
        if match := re.fullmatch(r"/crm/objects/2026-09/([\d-]+)/([^/]+)", path):
            return self._read(match[1], match[2])
        if match := re.fullmatch(r"/crm/associations/2026-09/([\d-]+)/([\d-]+)/batch/read", path):
            return self._associations(match[1], match[2], request)
        return httpx.Response(404, json={"message": f"no route {path}"})

    def _list(self, type_id: str, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        limit = int(params.get("limit", 10))
        if limit > 100:
            return httpx.Response(400, json={"message": "limit too high"})
        archived = params.get("archived") == "true" and not self.ignore_archived_param
        objects = (self.archived if archived else self.objects)[type_id]
        start = int(params.get("after", 0))
        body: dict[str, Any] = {"results": objects[start : start + limit]}
        if start + limit < len(objects):
            body["paging"] = {"next": {"after": str(start + limit), "link": "unused"}}
        return httpx.Response(200, json=body)

    def _search(self, type_id: str, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["limit"] > 200:
            return httpx.Response(400, json={"message": "limit too high"})
        start = int(body.get("after", 0))
        if start >= 10_000:
            return httpx.Response(400, json={"message": "cannot page past 10000 results"})
        condition = body["filterGroups"][0]["filters"][0]
        name, minimum = condition["propertyName"], int(condition["value"])
        assert condition["operator"] == "GTE"
        assert body["sorts"] == [{"propertyName": name, "direction": "ASCENDING"}]

        def modified(obj: dict[str, Any]) -> int | None:
            value = obj["properties"].get(name)
            return int(datetime.fromisoformat(value).timestamp() * 1000) if value else None

        matches = [
            obj
            for obj in self.objects[type_id]
            if (when := modified(obj)) is not None and when >= minimum
        ]
        matches.sort(key=lambda obj: modified(obj) or 0)
        page: dict[str, Any] = {
            "results": matches[start : start + body["limit"]],
            "total": len(matches),
        }
        if start + body["limit"] < len(matches):
            page["paging"] = {"next": {"after": str(start + body["limit"])}}
        return httpx.Response(200, json=page)

    def _read(self, type_id: str, object_id: str) -> httpx.Response:
        for obj in self.objects[type_id]:
            if obj["id"] == object_id:
                return httpx.Response(200, json=obj)
        return httpx.Response(404, json={"status": "error", "message": "not found"})

    def _associations(self, source: str, target: str, request: httpx.Request) -> httpx.Response:
        inputs = json.loads(request.content)["inputs"]
        if len(inputs) > 1000:
            return httpx.Response(400, json={"message": "too many inputs"})
        links = self.links[(source, target)]
        results = [
            {
                "from": {"id": item["id"]},
                "to": [
                    {
                        "toObjectId": to_id,
                        "associationTypes": [
                            {"category": "HUBSPOT_DEFINED", "typeId": 1, "label": None}
                        ],
                    }
                    for to_id in links[item["id"]]
                ],
            }
            for item in inputs
            if item["id"] in links
        ]
        return httpx.Response(200, json={"status": "COMPLETE", "results": results})


@pytest.fixture
def hubspot() -> FakeHubSpot:
    fake = FakeHubSpot()
    fake.objects[COMPANIES] = load("companies.json")
    fake.objects[CONTACTS] = load("contacts.json")
    fake.objects[DEALS] = load("deals.json")
    for type_id, objects in load("activities.json").items():
        fake.objects[type_id] = objects
    fake.links[(CONTACTS, COMPANIES)] = {"2001": [1001]}
    fake.links[(DEALS, COMPANIES)] = {"3001": [1001]}
    fake.links[(DEALS, CONTACTS)] = {"3001": [2001]}
    fake.links[(CALLS, CONTACTS)] = {"501": [2001]}
    return fake


async def mapped(
    connector: HubSpotConnector, entity_type: str, **options: Any
) -> list[SourceRecord]:
    return [
        connector.mapper.map(entity_type, raw)
        async for raw in connector.fetch(entity_type, **options)
    ]


# Full extraction


async def test_fetches_companies_from_the_documented_url(hubspot: FakeHubSpot) -> None:
    records = await mapped(hubspot.connector(), "company")

    assert [r.source_id for r in records] == ["1001", "1002"]
    assert hubspot.requests[0].url.path == f"/crm/objects/2026-09/{COMPANIES}"


async def test_source_records_keep_hubspot_data_unchanged(hubspot: FakeHubSpot) -> None:
    record = (await mapped(hubspot.connector(), "company"))[0]
    original = load("companies.json")[0]

    assert record.entity_type == "company"
    assert record.payload == {**original, "objectType": "companies", "associations": {}}
    assert record.created_at == datetime(2026, 1, 15, 9, 30, tzinfo=UTC)
    assert record.updated_at == datetime(2026, 10, 1, 10, tzinfo=UTC)
    assert record.deleted is False


async def test_requests_the_properties_it_needs(hubspot: FakeHubSpot) -> None:
    await mapped(hubspot.connector(), "company")

    params = hubspot.requests[0].url.params
    assert int(params["limit"]) == 100
    assert {"name", "industry", "annualrevenue", "numberofemployees"} <= set(
        params["properties"].split(",")
    )


async def test_extra_properties_are_requested_alongside_the_defaults(
    hubspot: FakeHubSpot,
) -> None:
    connector = hubspot.connector(extra_properties={"companies": ["tier__c", "name"]})

    await mapped(connector, "company")

    requested = hubspot.requests[0].url.params["properties"].split(",")
    assert "tier__c" in requested
    assert requested.count("name") == 1


async def test_follows_pages_until_the_last_one(hubspot: FakeHubSpot) -> None:
    hubspot.objects[COMPANIES] = [company(i) for i in range(250)]

    records = await mapped(hubspot.connector(), "company")

    assert [r.source_id for r in records] == [str(i) for i in range(250)]
    active_pages = [
        r for r in hubspot.requests_to(f"/{COMPANIES}$") if r.url.params.get("archived") is None
    ]
    assert [r.url.params.get("after") for r in active_pages] == [None, "100", "200"]


async def test_each_page_of_a_listing_asks_for_the_same_properties(hubspot: FakeHubSpot) -> None:
    hubspot.objects[COMPANIES] = [company(i) for i in range(150)]

    await mapped(hubspot.connector(), "company")

    first, second = hubspot.requests_to(f"/{COMPANIES}$")[:2]
    assert first.url.params["properties"] == second.url.params["properties"]


@pytest.mark.parametrize(
    ("entity_type", "object_ids"),
    [
        ("contact", ["2001", "2002"]),
        ("deal", ["3001"]),
    ],
)
async def test_fetches_contacts_and_deals(
    hubspot: FakeHubSpot, entity_type: str, object_ids: list[str]
) -> None:
    records = await mapped(hubspot.connector(), entity_type)

    assert [r.source_id for r in records] == object_ids
    assert {r.entity_type for r in records} == {entity_type}


async def test_activities_come_from_all_five_object_types(hubspot: FakeHubSpot) -> None:
    records = await mapped(hubspot.connector(), "activity")

    assert [r.source_id for r in records] == [
        "calls:501",
        "emails:502",
        "meetings:503",
        "notes:504",
        "tasks:505",
    ]
    assert {r.entity_type for r in records} == {"activity"}
    assert records[0].payload["properties"]["hs_call_title"] == "Discovery call"


async def test_activity_ids_stay_distinct_across_object_types(hubspot: FakeHubSpot) -> None:
    hubspot.objects[NOTES] = [{**hubspot.objects[CALLS][0], "id": "501"}]

    records = await mapped(hubspot.connector(), "activity")

    assert {"calls:501", "notes:501"} <= {r.source_id for r in records}


# Associations


async def test_records_include_their_links(hubspot: FakeHubSpot) -> None:
    records = await mapped(hubspot.connector(), "contact")

    linked, unlinked = records
    assert [to["toObjectId"] for to in linked.payload["associations"]["companies"]] == [1001]
    assert unlinked.payload["associations"] == {}


async def test_deals_link_to_companies_and_contacts(hubspot: FakeHubSpot) -> None:
    deal = (await mapped(hubspot.connector(), "deal"))[0]

    assert [to["toObjectId"] for to in deal.payload["associations"]["companies"]] == [1001]
    assert [to["toObjectId"] for to in deal.payload["associations"]["contacts"]] == [2001]


async def test_activities_keep_their_links(hubspot: FakeHubSpot) -> None:
    records = await mapped(hubspot.connector(), "activity")

    assert records[0].payload["associations"]["contacts"][0]["toObjectId"] == 2001


async def test_empty_pages_make_no_association_requests(hubspot: FakeHubSpot) -> None:
    hubspot.objects[CONTACTS] = []

    assert await mapped(hubspot.connector(), "contact") == []
    assert hubspot.requests_to("/crm/associations/") == []


async def test_companies_make_no_association_requests(hubspot: FakeHubSpot) -> None:
    await mapped(hubspot.connector(), "company")

    assert hubspot.requests_to("/crm/associations/") == []


async def test_a_partial_association_response_is_accepted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "associations" in request.url.path:
            return httpx.Response(
                207,
                json={
                    "status": "COMPLETE",
                    "results": [],
                    "errors": [{"status": "error", "category": "VALIDATION_ERROR"}],
                },
            )
        return httpx.Response(200, json={"results": load("contacts.json")})

    client = HubSpotClient(AccessTokenAuth("t"), transport=httpx.MockTransport(handler))
    connector = HubSpotConnector(client=client, entity_types=["contact"])

    records = await mapped(connector, "contact")

    assert records[0].payload["associations"] == {}


# Incremental extraction


async def test_changes_use_search_and_only_return_changed_records(hubspot: FakeHubSpot) -> None:
    connector = hubspot.connector(sync_overlap=timedelta(0))

    records = await mapped(connector, "company", since=datetime(2026, 10, 3, tzinfo=UTC))

    assert [r.source_id for r in records] == ["1002"]
    assert hubspot.requests[0].method == "POST"
    assert hubspot.requests[0].url.path == f"/crm/objects/2026-09/{COMPANIES}/search"


@pytest.mark.parametrize(
    ("entity_type", "type_id", "modified_property"),
    [
        ("company", COMPANIES, "hs_lastmodifieddate"),
        ("contact", CONTACTS, "lastmodifieddate"),
        ("deal", DEALS, "hs_lastmodifieddate"),
    ],
)
async def test_changes_filter_on_the_right_property_per_object_type(
    hubspot: FakeHubSpot, entity_type: str, type_id: str, modified_property: str
) -> None:
    await mapped(hubspot.connector(), entity_type, since=OCT_1)

    body = json.loads(hubspot.requests_to(f"/{type_id}/search$")[0].content)
    assert body["filterGroups"][0]["filters"][0]["propertyName"] == modified_property
    assert body["limit"] == 200


async def test_search_requests_the_same_properties_as_listing(hubspot: FakeHubSpot) -> None:
    await mapped(hubspot.connector(), "company", since=OCT_1)

    body = json.loads(hubspot.requests_to("/search$")[0].content)
    assert "industry" in body["properties"]


async def test_changed_records_still_get_their_links(hubspot: FakeHubSpot) -> None:
    record = (await mapped(hubspot.connector(), "contact", since=OCT_1))[0]

    assert [to["toObjectId"] for to in record.payload["associations"]["companies"]] == [1001]


async def test_changes_look_back_by_the_overlap(hubspot: FakeHubSpot) -> None:
    connector = hubspot.connector(sync_overlap=timedelta(minutes=5))
    # 1002 changed 4 minutes before the cursor, so it may not have been indexed then.
    since = datetime(2026, 10, 5, 10, 4, tzinfo=UTC)

    records = await mapped(connector, "company", since=since)

    assert [r.source_id for r in records] == ["1002"]


async def test_no_changes_returns_nothing(hubspot: FakeHubSpot) -> None:
    since = datetime(2027, 1, 1, tzinfo=UTC)

    assert await mapped(hubspot.connector(), "company", since=since) == []


async def test_searches_past_the_10000_result_cap_in_windows(hubspot: FakeHubSpot) -> None:
    hubspot.objects[COMPANIES] = [company(i, OCT_1 + timedelta(seconds=i)) for i in range(10_500)]

    records = await mapped(hubspot.connector(), "company", since=OCT_1)

    assert {r.source_id for r in records} == {str(i) for i in range(10_500)}
    searches = [json.loads(r.content) for r in hubspot.requests_to("/search$")]
    windows = {s["filterGroups"][0]["filters"][0]["value"] for s in searches}
    assert len(windows) == 2
    assert max(int(s["after"]) for s in searches) < 10_000


async def test_records_sharing_a_time_at_the_window_edge_are_not_lost(
    hubspot: FakeHubSpot,
) -> None:
    # The 10,000th result shares its timestamp with the next few.
    edge = OCT_1 + timedelta(hours=5)
    hubspot.objects[COMPANIES] = [
        *[company(i, OCT_1 + timedelta(seconds=i)) for i in range(9_990)],
        *[company(i, edge) for i in range(9_990, 10_020)],
    ]

    records = await mapped(hubspot.connector(), "company", since=OCT_1)

    assert {r.source_id for r in records} == {str(i) for i in range(10_020)}


async def test_too_many_records_at_one_time_fail_instead_of_looping_forever(
    hubspot: FakeHubSpot,
) -> None:
    moment = OCT_1 + timedelta(hours=1)
    hubspot.objects[COMPANIES] = [company(i, moment) for i in range(10_100)]

    with pytest.raises(ConnectorError, match="share one modification time"):
        await mapped(hubspot.connector(), "company", since=OCT_1)


# Deletions


def archive(obj: dict[str, Any], archived_at: datetime) -> dict[str, Any]:
    return {**obj, "archived": True, "archivedAt": iso(archived_at)}


async def test_archived_records_are_reported_as_deleted(hubspot: FakeHubSpot) -> None:
    moment = datetime(2026, 10, 20, tzinfo=UTC)
    hubspot.archived[COMPANIES] = [archive(company(9), moment)]

    records = await mapped(hubspot.connector(), "company")

    assert records[-1].source_id == "9"
    assert records[-1].deleted is True
    assert records[-1].updated_at == moment


async def test_incremental_fetch_only_reports_recent_deletions(hubspot: FakeHubSpot) -> None:
    hubspot.archived[COMPANIES] = [
        archive(company(8), datetime(2026, 1, 1, tzinfo=UTC)),
        archive(company(9), datetime(2026, 10, 20, tzinfo=UTC)),
    ]
    since = datetime(2026, 10, 10, tzinfo=UTC)

    records = await mapped(hubspot.connector(), "company", since=since)

    assert [r.source_id for r in records if r.deleted] == ["9"]


async def test_deleted_activities_keep_their_prefixed_ids(hubspot: FakeHubSpot) -> None:
    hubspot.archived[CALLS] = [archive(company(9), datetime(2026, 10, 20, tzinfo=UTC))]

    records = await mapped(hubspot.connector(), "activity")

    assert [r.source_id for r in records if r.deleted] == ["calls:9"]


async def test_live_records_are_never_deleted_if_the_archived_filter_is_ignored(
    hubspot: FakeHubSpot,
) -> None:
    hubspot.ignore_archived_param = True

    records = await mapped(hubspot.connector(), "company")

    assert [r.source_id for r in records] == [
        "1001",
        "1002",
    ]
    assert not any(r.deleted for r in records)


# Single records


async def test_fetch_one_returns_the_record_with_its_links(hubspot: FakeHubSpot) -> None:
    record = await hubspot.connector().fetch_one("contact", "2001")

    assert record is not None
    assert record["properties"]["firstname"] == "Asha"
    assert record["associations"]["companies"][0]["toObjectId"] == 1001
    assert "firstname" in hubspot.requests[0].url.params["properties"]


async def test_fetch_one_finds_activities_by_prefixed_id(hubspot: FakeHubSpot) -> None:
    record = await hubspot.connector().fetch_one("activity", "notes:504")

    assert record is not None
    assert record["objectType"] == "notes"
    assert record["id"] == "504"
    assert hubspot.requests[0].url.path == f"/crm/objects/2026-09/{NOTES}/504"


async def test_fetch_one_returns_none_when_the_record_is_gone(hubspot: FakeHubSpot) -> None:
    assert await hubspot.connector().fetch_one("company", "404404") is None


@pytest.mark.parametrize("source_id", ["501", "calls:", "chats:501"])
async def test_fetch_one_rejects_malformed_activity_ids(
    hubspot: FakeHubSpot, source_id: str
) -> None:
    with pytest.raises(ConfigurationError, match="calls:123"):
        await hubspot.connector().fetch_one("activity", source_id)


async def test_fetch_one_cannot_be_steered_to_another_endpoint(hubspot: FakeHubSpot) -> None:
    await hubspot.connector().fetch_one("company", "../../other?x=1")

    path, _, query = hubspot.requests[0].url.raw_path.partition(b"?")
    assert path == b"/crm/objects/2026-09/0-2/..%2F..%2Fother%3Fx%3D1"
    assert b"x=1" not in query


@pytest.mark.parametrize("failing_path", ["/search", "/batch/read"])
async def test_read_only_posts_are_retried_after_a_temporary_failure(
    hubspot: FakeHubSpot, failing_path: str
) -> None:
    failures = [httpx.Response(503)]

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(failing_path) and failures:
            return failures.pop()
        return hubspot.handle(request)

    async def no_sleep(seconds: float) -> None:
        pass

    client = HubSpotClient(
        AccessTokenAuth("t"), transport=httpx.MockTransport(flaky), sleep=no_sleep
    )

    records = await mapped(HubSpotConnector(client=client), "contact", since=OCT_1)

    assert not failures
    assert [r.source_id for r in records] == ["2001", "2002"]


async def test_an_empty_search_page_ends_the_search() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            after = json.loads(request.content)["after"]
            return httpx.Response(
                200, json={"results": [], "paging": {"next": {"after": str(int(after) + 200)}}}
            )
        return httpx.Response(200, json={"results": []})

    client = HubSpotClient(AccessTokenAuth("t"), transport=httpx.MockTransport(handler))

    assert await mapped(HubSpotConnector(client=client), "company", since=OCT_1) == []


# Unexpected responses


def connector_replying(body: Any, status: int = 200) -> HubSpotConnector:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    client = HubSpotClient(AccessTokenAuth("t"), transport=httpx.MockTransport(handler))
    return HubSpotConnector(client=client)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"unexpected": True}, "no 'results' list"),
        ({"results": [{"properties": {}}]}, "without an id"),
        ({"results": ["not an object"]}, "without an id"),
    ],
)
async def test_unexpected_response_shapes_raise_clear_errors(body: Any, message: str) -> None:
    with pytest.raises(ConnectorError, match=message):
        await mapped(connector_replying(body), "company")


async def test_a_repeated_cursor_fails_instead_of_looping_forever() -> None:
    body = {"results": [company(1)], "paging": {"next": {"after": "5"}}}

    with pytest.raises(ConnectorError, match="same page cursor twice"):
        await mapped(connector_replying(body), "company")


# Setup and credentials


def test_needs_exactly_one_of_token_and_client(hubspot: FakeHubSpot) -> None:
    with pytest.raises(ConfigurationError, match="either access_token or client"):
        HubSpotConnector()
    with pytest.raises(ConfigurationError, match="either access_token or client"):
        HubSpotConnector("token", client=hubspot.client())


def test_unknown_entity_types_are_rejected() -> None:
    with pytest.raises(ConfigurationError, match="no entity type 'invoice'"):
        HubSpotConnector("token", entity_types=["invoice"])
    with pytest.raises(ConfigurationError, match="cannot be empty"):
        HubSpotConnector("token", entity_types=[])


def test_unknown_object_types_in_extra_properties_are_rejected() -> None:
    with pytest.raises(ConfigurationError, match="unknown HubSpot object types"):
        HubSpotConnector("token", extra_properties={"company": ["x"]})


async def test_fetching_an_unsupported_entity_type_raises(hubspot: FakeHubSpot) -> None:
    with pytest.raises(ConfigurationError, match="no entity type"):
        await mapped(hubspot.connector(), "invoice")


async def test_authenticate_makes_a_small_real_request(hubspot: FakeHubSpot) -> None:
    await hubspot.connector().authenticate()

    assert len(hubspot.requests) == 1
    assert hubspot.requests[0].url.params["limit"] == "1"


@pytest.mark.parametrize(
    ("status", "error_type"), [(401, AuthenticationError), (403, PermissionDeniedError)]
)
async def test_authenticate_reports_bad_credentials(
    status: int, error_type: type[ConnectorError]
) -> None:
    with pytest.raises(error_type):
        await connector_replying({"message": "no"}, status).authenticate()


async def test_authenticate_checks_an_object_the_connector_will_use(hubspot: FakeHubSpot) -> None:
    await hubspot.connector(entity_types=["deal"]).authenticate()

    assert hubspot.requests[0].url.path == f"/crm/objects/2026-09/{DEALS}"


async def test_closing_leaves_a_client_the_caller_passed_in_open(hubspot: FakeHubSpot) -> None:
    client = hubspot.client()

    await HubSpotConnector(client=client).close()

    assert not client._http.is_closed


async def test_closing_closes_a_client_the_connector_made() -> None:
    connector = HubSpotConnector("token")

    await connector.close()

    assert connector._client._http.is_closed


# Working with the rest of AgentBridge


async def test_full_then_incremental_sync_through_agentbridge(hubspot: FakeHubSpot) -> None:
    bridge = AgentBridge()
    bridge.register(hubspot.connector(entity_types=["company", "contact"]))

    first = await bridge.sync()
    assert first.results[0].upserted == 4
    assert {r.data.name for r in await bridge.get_records("company")} == {
        "ABC Technologies",
        "Northwind Foods",
    }
    assert hubspot.requests_to("/search$") == []

    changed = datetime(2026, 10, 25, tzinfo=UTC)
    hubspot.objects[COMPANIES][0] = {
        **hubspot.objects[COMPANIES][0],
        "properties": {
            **hubspot.objects[COMPANIES][0]["properties"],
            "name": "ABC Tech",
            "hs_lastmodifieddate": iso(changed),
        },
        "updatedAt": iso(changed),
    }
    removed = hubspot.objects[CONTACTS].pop(1)
    hubspot.archived[CONTACTS] = [archive(removed, changed)]

    second = await bridge.sync()

    assert second.ok
    assert second.results[0].deleted == 1
    assert hubspot.requests_to("/search$")
    renamed = await bridge.get("hubspot:company:1001")
    assert renamed is not None and renamed.data.name == "ABC Tech"
    assert await bridge.get("hubspot:contact:2002") is None


async def test_one_unreadable_record_does_not_stop_the_sync(hubspot: FakeHubSpot) -> None:
    hubspot.objects[COMPANIES][0] = {**hubspot.objects[COMPANIES][0], "updatedAt": "yesterday"}
    bridge = AgentBridge()
    bridge.register(hubspot.connector(entity_types=["company"]))

    report = await bridge.sync()

    assert report.ok
    assert report.results[0].upserted == 1
    assert report.results[0].skipped == 1
    assert "cannot map company '1001'" in report.results[0].errors[0]


async def test_a_full_sync_produces_linked_typed_records(hubspot: FakeHubSpot) -> None:
    bridge = AgentBridge()
    bridge.register(hubspot.connector())

    report = await bridge.sync()

    assert report.ok
    assert report.results[0].upserted == 10
    assert report.results[0].skipped == 0
    deal = await bridge.get("hubspot:deal:3001")
    assert deal is not None and deal.data.status == "open"
    linked = {r.target_id for r in deal.relationships}
    assert linked == {"hubspot:company:1001", "hubspot:contact:2001"}
    assert await bridge.get("hubspot:company:1001") is not None
    call = await bridge.get("hubspot:activity:calls:501")
    assert call is not None and call.data.kind == "call"
    enterprise = await bridge.search("enterprise plan")
    assert {r.id for r in enterprise} >= {"hubspot:deal:3001", "hubspot:activity:calls:501"}
    assert await bridge.get_records("company", filters={"tier__c": "Gold"})
