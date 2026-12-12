"""Salesforce connector tests, against a fake org that answers SOQL the way Salesforce does."""

import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from agentbridge import (
    AgentBridge,
    AuthenticationError,
    ConfigurationError,
    ConnectorError,
    MappingError,
    RateLimitError,
)
from agentbridge.connectors import get_connector_class
from agentbridge.connectors.http import StaticTokenAuth
from agentbridge.connectors.salesforce import (
    SalesforceClient,
    SalesforceConfig,
    SalesforceConnector,
    SalesforceMapper,
    refresh_token_auth,
)
from agentbridge.normalization import (
    ActivityKind,
    CompanyData,
    DealStatus,
    MappingContext,
    Relationship,
    to_record,
)

INSTANCE = "https://acme.my.salesforce.com"
QUERY_ALL = "/services/data/v66.0/queryAll"


def sid(prefix: str, n: int) -> str:
    """An 18-character Salesforce id."""
    return f"{prefix}{n:012d}AAA"


ACME, NORTHWIND = sid("001", 1), sid("001", 2)
ASHA, RAVI, MEERA = sid("003", 1), sid("00Q", 1), sid("00Q", 2)
DEAL = sid("006", 1)
CALL, MEETING = sid("00T", 1), sid("00U", 1)
CASE = sid("500", 1)  # An object AgentBridge doesn't sync.


def stamp(moment: datetime) -> str:
    """How Salesforce writes datetimes."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000+0000")


OCT_1 = datetime(2026, 10, 1, tzinfo=UTC)


def record(
    sobject: str, record_id: str, modified: datetime = OCT_1, **fields: Any
) -> dict[str, Any]:
    return {
        "attributes": {
            "type": sobject,
            "url": f"/services/data/v66.0/sobjects/{sobject}/{record_id}",
        },
        "Id": record_id,
        "IsDeleted": False,
        "CreatedDate": stamp(datetime(2026, 1, 15, 9, 30, tzinfo=UTC)),
        "SystemModstamp": stamp(modified),
        **fields,
    }


def sample_records() -> dict[str, list[dict[str, Any]]]:
    return {
        "Account": [
            record(
                "Account",
                ACME,
                Name="ABC Technologies",
                Website="https://www.abc.example/about",
                Industry="Technology",
                NumberOfEmployees=250,
                AnnualRevenue=12000000.0,
                BillingCity="Bengaluru",
                BillingCountry="India",
                Tier__c="Gold",
            ),
            record(
                "Account",
                NORTHWIND,
                OCT_1 + timedelta(days=4),
                Name="Northwind Foods",
                ParentId=ACME,
            ),
        ],
        "Contact": [
            record(
                "Contact",
                ASHA,
                FirstName="Asha",
                LastName="Rao",
                Title="CTO",
                Email="asha@abc.example",
                AccountId=ACME,
            )
        ],
        "Lead": [
            record(
                "Lead",
                RAVI,
                FirstName="Ravi",
                LastName="Kumar",
                Company="Contoso",
                Status="Working - Contacted",
                IsConverted=False,
            ),
            record("Lead", MEERA, FirstName="Meera", IsConverted=True, ConvertedContactId=ASHA),
        ],
        "Opportunity": [
            record(
                "Opportunity",
                DEAL,
                Name="ABC enterprise plan",
                Amount=120000.0,
                StageName="Proposal/Price Quote",
                IsClosed=False,
                IsWon=False,
                CloseDate="2026-12-01",
                AccountId=ACME,
            )
        ],
        "Task": [
            record(
                "Task",
                CALL,
                Subject="Discovery call",
                Description="Discussed the enterprise plan.",
                TaskSubtype="Call",
                Status="Completed",
                ActivityDate="2026-10-02",
                WhoId=ASHA,
                WhatId=DEAL,
                AccountId=ACME,
            )
        ],
        "Event": [
            record(
                "Event",
                MEETING,
                Subject="Contract review",
                StartDateTime=stamp(datetime(2026, 10, 3, 11, tzinfo=UTC)),
                WhatId=CASE,
                AccountId=ACME,
            )
        ],
    }


class FakeSalesforce:
    """Answers the SOQL this connector sends, the way Salesforce documents it."""

    def __init__(self, page_size: int = 2000) -> None:
        self.records = sample_records()
        self.page_size = page_size
        self.requests: list[httpx.Request] = []
        self.cursors: dict[str, list[dict[str, Any]]] = {}
        self.token_requests: list[dict[str, list[str]]] = []
        self.valid_token = "token"

    def client(self, **config: Any) -> SalesforceClient:
        async def no_sleep(seconds: float) -> None:
            pass

        return SalesforceClient(
            StaticTokenAuth("token"),
            config=SalesforceConfig(base_url=INSTANCE, **config),
            transport=httpx.MockTransport(self.handle),
            sleep=no_sleep,
        )

    def connector(self, **options: Any) -> SalesforceConnector:
        return SalesforceConnector(client=self.client(), **options)

    def queries(self) -> list[str]:
        return [r.url.params["q"] for r in self.requests if "q" in r.url.params]

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/services/oauth2/token":
            self.token_requests.append(parse_qs(request.content.decode()))
            return httpx.Response(
                200,
                json={"access_token": "token", "instance_url": INSTANCE, "token_type": "Bearer"},
            )
        self.requests.append(request)
        if request.headers.get("Authorization") != f"Bearer {self.valid_token}":
            return httpx.Response(
                401,
                json=[{"message": "Session expired or invalid", "errorCode": "INVALID_SESSION_ID"}],
            )
        path = request.url.path
        if path in (QUERY_ALL, "/services/data/v66.0/query"):
            return self._query(request.url.params["q"], include_deleted=path == QUERY_ALL)
        if match := re.fullmatch(r"/services/data/v66\.0/queryAll/(\w+)-(\d+)", path):
            return self._page(match[1], int(match[2]))
        if match := re.fullmatch(r"/services/data/v66\.0/sobjects/(\w+)/(.+)", path):
            return self._read(match[1], match[2], request.url.params["fields"].split(","))
        return httpx.Response(404, json=[{"message": "no route", "errorCode": "NOT_FOUND"}])

    def _query(self, soql: str, *, include_deleted: bool) -> httpx.Response:
        match = re.fullmatch(r"SELECT (.+) FROM (\w+)(?: WHERE (.+?))?(?: LIMIT (\d+))?", soql)
        assert match, soql
        fields, sobject, condition = match[1].split(", "), match[2], match[3] or ""
        rows = [r for r in self.records.get(sobject, []) if include_deleted or not r["IsDeleted"]]
        if since := re.fullmatch(r"SystemModstamp >= (\S+)", condition):
            minimum = datetime.fromisoformat(since[1])
            rows = [r for r in rows if _parse(r["SystemModstamp"]) >= minimum]
        elif condition:
            for clause in condition.split(" AND "):
                name, value = clause.split(" = ")
                rows = [r for r in rows if r.get(name, False) is (value == "true")]
        if match[4]:
            rows = rows[: int(match[4])]
        selected = [
            {
                "attributes": r["attributes"],
                **{f: r.get(f) for f in fields if f != "Id"},
                "Id": r["Id"],
            }
            for r in rows
        ]
        key = f"01g{len(self.cursors):015d}"
        self.cursors[key] = selected
        return self._page(key, 0)

    def _page(self, key: str, start: int) -> httpx.Response:
        rows = self.cursors[key]
        end = start + self.page_size
        body: dict[str, Any] = {
            "totalSize": len(rows),
            "done": end >= len(rows),
            "records": rows[start:end],
        }
        if end < len(rows):
            body["nextRecordsUrl"] = f"{QUERY_ALL}/{key}-{end}"
        return httpx.Response(200, json=body)

    def _read(self, sobject: str, record_id: str, fields: list[str]) -> httpx.Response:
        for row in self.records.get(sobject, []):
            if row["Id"] == record_id and not row["IsDeleted"]:
                return httpx.Response(
                    200, json={"attributes": row["attributes"], **{f: row.get(f) for f in fields}}
                )
        return httpx.Response(
            404,
            json=[{"message": "The requested resource does not exist", "errorCode": "NOT_FOUND"}],
        )


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("+0000", "+00:00"))


@pytest.fixture
def salesforce() -> FakeSalesforce:
    return FakeSalesforce()


async def raws(
    connector: SalesforceConnector, entity_type: str, **options: Any
) -> list[dict[str, Any]]:
    return [raw async for raw in connector.fetch(entity_type, **options)]


CTX = MappingContext(source="salesforce", connection="salesforce", tenant_id="acme")


def to_adm(entity_type: str, raw: dict[str, Any]) -> Any:
    return to_record(SalesforceMapper().map(entity_type, raw), CTX)


# Reading


async def test_full_reads_use_query_all_for_live_records(salesforce: FakeSalesforce) -> None:
    records = await raws(salesforce.connector(), "company")

    assert [r["Id"] for r in records] == [ACME, NORTHWIND]
    soql = salesforce.queries()[0]
    assert soql.startswith("SELECT Id, IsDeleted, CreatedDate, SystemModstamp, Name, Website")
    assert soql.endswith("FROM Account WHERE IsDeleted = false")
    assert salesforce.requests[0].url.path == QUERY_ALL


async def test_pages_are_followed_until_done(salesforce: FakeSalesforce) -> None:
    salesforce.page_size = 2
    salesforce.records["Account"] = [record("Account", sid("001", i)) for i in range(5)]

    records = await raws(salesforce.connector(), "company")

    assert len(records) == 5
    assert [r.url.path for r in salesforce.requests[1:]] == [
        f"{QUERY_ALL}/01g000000000000000-2",
        f"{QUERY_ALL}/01g000000000000000-4",
    ]


async def test_contacts_include_unconverted_leads(salesforce: FakeSalesforce) -> None:
    records = await raws(salesforce.connector(), "contact")

    assert [r["Id"] for r in records] == [ASHA, RAVI]
    assert "FROM Lead WHERE IsDeleted = false AND IsConverted = false" in salesforce.queries()[1]


async def test_leads_can_be_left_out(salesforce: FakeSalesforce) -> None:
    records = await raws(salesforce.connector(include_leads=False), "contact")

    assert [r["Id"] for r in records] == [ASHA]


async def test_activities_come_from_tasks_and_events(salesforce: FakeSalesforce) -> None:
    records = await raws(salesforce.connector(), "activity")

    assert [r["attributes"]["type"] for r in records] == ["Task", "Event"]


async def test_extra_fields_are_read(salesforce: FakeSalesforce) -> None:
    connector = salesforce.connector(extra_fields={"Account": ["Tier__c", "Owner.Name", "Name"]})

    records = await raws(connector, "company")

    soql = salesforce.queries()[0]
    assert ", Tier__c, Owner.Name FROM" in soql
    assert soql.count("Name,") == 1
    assert records[0]["Tier__c"] == "Gold"


@pytest.mark.parametrize("field", ["Name FROM User --", "1Bad", "Tier__c,Secret__c", ""])
def test_field_names_that_could_change_the_query_are_refused(field: str) -> None:
    with pytest.raises(ConfigurationError, match="not a Salesforce field name"):
        SalesforceConnector(
            instance_url=INSTANCE, access_token="t", extra_fields={"Account": [field]}
        )


# Changes and deletions


async def test_changes_are_read_by_system_modstamp(salesforce: FakeSalesforce) -> None:
    connector = salesforce.connector(sync_overlap=timedelta(0))

    records = await raws(connector, "company", since=datetime(2026, 10, 3, tzinfo=UTC))

    assert [r["Id"] for r in records] == [NORTHWIND]
    assert salesforce.queries()[0].endswith("WHERE SystemModstamp >= 2026-10-03T00:00:00Z")


async def test_changes_look_back_by_the_overlap(salesforce: FakeSalesforce) -> None:
    since = datetime(2026, 10, 5, 0, 3, tzinfo=UTC)

    await raws(salesforce.connector(sync_overlap=timedelta(minutes=5)), "company", since=since)

    assert salesforce.queries()[0].endswith(">= 2026-10-04T23:58:00Z")


async def test_deleted_records_come_back_with_changes(salesforce: FakeSalesforce) -> None:
    deleted = datetime(2026, 10, 20, tzinfo=UTC)
    salesforce.records["Account"][0].update(IsDeleted=True, SystemModstamp=stamp(deleted))
    connector = salesforce.connector()

    full = await raws(connector, "company")
    changes = await raws(connector, "company", since=datetime(2026, 10, 10, tzinfo=UTC))

    assert [r["Id"] for r in full] == [NORTHWIND]
    source = SalesforceMapper().map("company", changes[0])
    assert (source.source_id, source.deleted, source.updated_at) == (ACME, True, deleted)


async def test_converted_leads_are_removed_once_they_become_contacts(
    salesforce: FakeSalesforce,
) -> None:
    records = await raws(salesforce.connector(), "contact", since=OCT_1)

    meera = next(r for r in records if r["Id"] == MEERA)
    assert SalesforceMapper().map("contact", meera).deleted is True


# Single records


async def test_fetch_one_picks_the_object_from_the_id(salesforce: FakeSalesforce) -> None:
    connector = salesforce.connector()

    lead = await connector.fetch_one("contact", RAVI)
    event = await connector.fetch_one("activity", MEETING)

    assert lead is not None and lead["Company"] == "Contoso"
    assert event is not None and event["Subject"] == "Contract review"
    assert [r.url.path for r in salesforce.requests] == [
        f"/services/data/v66.0/sobjects/Lead/{RAVI}",
        f"/services/data/v66.0/sobjects/Event/{MEETING}",
    ]


async def test_fetch_one_returns_none_when_the_record_is_gone(salesforce: FakeSalesforce) -> None:
    assert await salesforce.connector().fetch_one("company", sid("001", 404)) is None


@pytest.mark.parametrize("source_id", [DEAL, "001/../../x", "001short"])
async def test_fetch_one_rejects_ids_of_other_objects_or_odd_shapes(
    salesforce: FakeSalesforce, source_id: str
) -> None:
    with pytest.raises(ConfigurationError):
        await salesforce.connector().fetch_one("company", source_id)

    assert salesforce.requests == []


# Mapping


def test_accounts_become_companies() -> None:
    record_ = to_adm("company", sample_records()["Account"][0])

    assert record_.id == f"salesforce:company:{ACME}"
    assert record_.data == CompanyData(
        name="ABC Technologies",
        domain="abc.example",
        industry="Technology",
        employee_count=250,
        annual_revenue=Decimal("12000000"),
        city="Bengaluru",
        country="India",
        custom_fields={"Website": "https://www.abc.example/about", "Tier__c": "Gold"},
    )
    assert record_.metadata.source_created_at == datetime(2026, 1, 15, 9, 30, tzinfo=UTC)
    assert record_.metadata.source_updated_at == OCT_1


def test_parent_accounts_become_links() -> None:
    record_ = to_adm("company", sample_records()["Account"][1])

    assert record_.relationships == [
        Relationship(kind="subsidiary_of", target_id=f"salesforce:company:{ACME}")
    ]


def test_contacts_and_leads_become_contacts() -> None:
    contact = to_adm("contact", sample_records()["Contact"][0])
    lead = to_adm("contact", sample_records()["Lead"][0])

    assert contact.data.full_name == "Asha Rao"
    assert contact.data.job_title == "CTO"
    assert contact.data.lifecycle_stage is None
    assert contact.relationships == [
        Relationship(kind="works_at", target_id=f"salesforce:company:{ACME}")
    ]
    assert lead.data.lifecycle_stage == "lead"
    assert lead.data.custom_fields["Company"] == "Contoso"
    assert "IsConverted" not in lead.data.custom_fields


def test_opportunities_become_deals() -> None:
    deal = to_adm("deal", sample_records()["Opportunity"][0])

    assert deal.data.name == "ABC enterprise plan"
    assert deal.data.amount == Decimal("120000")
    assert deal.data.stage == "Proposal/Price Quote"
    assert deal.data.status == DealStatus.OPEN
    assert deal.data.close_date == date(2026, 12, 1)
    assert "IsWon" not in deal.data.custom_fields


@pytest.mark.parametrize(
    ("closed", "won", "status"),
    [
        (False, False, DealStatus.OPEN),
        (True, True, DealStatus.WON),
        (True, False, DealStatus.LOST),
        (None, None, None),
    ],
)
def test_deal_status_comes_from_the_closed_flags(
    closed: bool | None, won: bool | None, status: DealStatus | None
) -> None:
    raw = {**sample_records()["Opportunity"][0], "IsClosed": closed, "IsWon": won}

    assert to_adm("deal", raw).data.status == status


def test_multi_currency_orgs_report_the_currency() -> None:
    raw = {**sample_records()["Opportunity"][0], "CurrencyIsoCode": "INR"}

    assert to_adm("deal", raw).data.currency == "INR"


def test_tasks_become_activities_linked_to_what_they_are_about() -> None:
    call = to_adm("activity", sample_records()["Task"][0])

    assert call.id == f"salesforce:activity:{CALL}"
    assert call.data.kind == ActivityKind.CALL
    assert call.data.subject == "Discovery call"
    assert call.data.body == "Discussed the enterprise plan."
    assert call.data.occurred_at == datetime(2026, 10, 2, tzinfo=UTC)
    assert {r.target_id for r in call.relationships} == {
        f"salesforce:contact:{ASHA}",
        f"salesforce:deal:{DEAL}",
        f"salesforce:company:{ACME}",
    }


@pytest.mark.parametrize(
    ("subtype", "kind"),
    [("Email", ActivityKind.EMAIL), ("ListEmail", ActivityKind.EMAIL), ("Task", ActivityKind.TASK)],
)
def test_task_subtypes_decide_the_activity_kind(subtype: str, kind: ActivityKind) -> None:
    raw = {**sample_records()["Task"][0], "TaskSubtype": subtype}

    assert to_adm("activity", raw).data.kind == kind


def test_events_become_meetings_and_skip_links_to_unsynced_objects() -> None:
    meeting = to_adm("activity", sample_records()["Event"][0])

    assert meeting.data.kind == ActivityKind.MEETING
    assert meeting.data.occurred_at == datetime(2026, 10, 3, 11, tzinfo=UTC)
    assert meeting.relationships == [
        Relationship(kind="associated_with", target_id=f"salesforce:company:{ACME}")
    ]


def test_nested_relationship_fields_lose_their_attributes() -> None:
    raw = {
        **sample_records()["Account"][0],
        "Owner": {"attributes": {"type": "User", "url": "/x"}, "Name": "Priya"},
    }

    assert to_adm("company", raw).data.custom_fields["Owner"] == {"Name": "Priya"}


@pytest.mark.parametrize(
    ("entity_type", "raw"),
    [
        ("company", {"Name": "No id"}),
        ("activity", record("Case", CASE)),
        ("company", {**record("Account", ACME), "NumberOfEmployees": "lots"}),
    ],
)
def test_unmappable_records_raise_mapping_errors(entity_type: str, raw: dict[str, Any]) -> None:
    with pytest.raises(MappingError, match="cannot map"):
        to_adm(entity_type, raw)


# Errors and logging in


async def test_the_api_request_limit_fails_without_retrying(salesforce: FakeSalesforce) -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            403,
            json=[
                {"message": "TotalRequests Limit exceeded.", "errorCode": "REQUEST_LIMIT_EXCEEDED"}
            ],
        )

    client = SalesforceClient(
        StaticTokenAuth("t"),
        config=SalesforceConfig(base_url=INSTANCE),
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(RateLimitError, match="REQUEST_LIMIT_EXCEEDED: TotalRequests Limit"):
        await SalesforceConnector(client=client).authenticate()

    assert len(calls) == 1


async def test_an_expired_session_is_renewed_with_the_refresh_token(
    salesforce: FakeSalesforce,
) -> None:
    salesforce.valid_token = "renewed"
    issued = iter(["stale", "renewed"])

    def token_endpoint(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/services/oauth2/token":
            return httpx.Response(
                200, json={"access_token": next(issued), "instance_url": INSTANCE}
            )
        return salesforce.handle(request)

    transport = httpx.MockTransport(token_endpoint)
    auth = refresh_token_auth(
        client_id="id", client_secret="secret", refresh_token="refresh", transport=transport
    )
    connector = SalesforceConnector(client=SalesforceClient(auth, transport=transport))

    records = await raws(connector, "deal")

    assert [r["Id"] for r in records] == [DEAL]
    assert len(salesforce.requests) == 2


async def test_requests_go_to_the_instance_the_login_names(salesforce: FakeSalesforce) -> None:
    transport = httpx.MockTransport(salesforce.handle)
    auth = refresh_token_auth(
        client_id="id",
        client_secret="secret",
        refresh_token="refresh",
        login_url="https://test.salesforce.com",
        transport=transport,
    )
    connector = SalesforceConnector(client=SalesforceClient(auth, transport=transport))

    await connector.authenticate()

    assert salesforce.requests[0].url.host == "acme.my.salesforce.com"
    assert salesforce.token_requests[0]["grant_type"] == ["refresh_token"]


async def test_a_bad_refresh_token_is_an_authentication_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": "invalid_grant", "error_description": "expired access/refresh token"},
        )

    transport = httpx.MockTransport(handler)
    auth = refresh_token_auth(
        client_id="id", client_secret="secret", refresh_token="refresh", transport=transport
    )
    connector = SalesforceConnector(client=SalesforceClient(auth, transport=transport))

    with pytest.raises(AuthenticationError, match="expired access/refresh token"):
        await connector.authenticate()


async def test_an_unfinished_page_without_a_next_url_fails_clearly() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"done": False, "records": []})

    client = SalesforceClient(
        StaticTokenAuth("t"),
        config=SalesforceConfig(base_url=INSTANCE),
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(ConnectorError, match="without a usable nextRecordsUrl"):
        await raws(SalesforceConnector(client=client), "company")


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({}, "pass access_token and instance_url"),
        ({"access_token": "t"}, "access_token needs instance_url"),
        ({"client_id": "i", "client_secret": "s"}, "client credentials flow needs instance_url"),
        (
            {"access_token": "t", "instance_url": INSTANCE, "client_id": "i"},
            "not both",
        ),
        ({"instance_url": "http://acme.my.salesforce.com", "access_token": "t"}, "https"),
        ({"instance_url": INSTANCE, "access_token": "t", "entity_types": ["invoice"]}, "invoice"),
        ({"instance_url": INSTANCE, "access_token": "t", "entity_types": []}, "cannot be empty"),
        ({"instance_url": INSTANCE, "access_token": "t", "extra_fields": {"Acount": []}}, "Acount"),
    ],
)
def test_setup_mistakes_are_reported(options: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        SalesforceConnector(**options)


def test_api_version_is_checked() -> None:
    with pytest.raises(ConfigurationError, match="66.0"):
        SalesforceConfig(api_version="v66")


async def test_client_credentials_log_in_at_my_domain() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "t", "instance_url": INSTANCE})
        return httpx.Response(200, json={"done": True, "records": []})

    connector = SalesforceConnector(instance_url=INSTANCE, client_id="i", client_secret="s")
    connector._client._http._transport = httpx.MockTransport(handler)
    connector._client.auth._http._transport = httpx.MockTransport(handler)  # type: ignore[attr-defined]

    await connector.authenticate()
    await connector.close()

    assert str(seen[0].url) == f"{INSTANCE}/services/oauth2/token"
    assert parse_qs(seen[0].content.decode())["grant_type"] == ["client_credentials"]


def test_salesforce_is_found_by_name() -> None:
    assert get_connector_class("salesforce") is SalesforceConnector


# Working with the rest of AgentBridge


async def test_full_then_incremental_sync_through_agentbridge(salesforce: FakeSalesforce) -> None:
    bridge = AgentBridge()
    bridge.register(salesforce.connector())

    first = await bridge.sync()

    assert first.ok, first.failed
    assert first.results[0].upserted == 7  # Meera's lead was converted, so isn't copied.
    assert first.results[0].skipped == 0
    deal = await bridge.get(f"salesforce:deal:{DEAL}")
    assert deal is not None and deal.data.status == "open"
    assert [r.target_id for r in deal.relationships] == [f"salesforce:company:{ACME}"]
    leads = await bridge.get_records("contact", filters={"lifecycle_stage": "lead"})
    assert [r.source_id for r in leads] == [RAVI]
    assert {r.id for r in await bridge.search("enterprise plan")} >= {
        f"salesforce:deal:{DEAL}",
        f"salesforce:activity:{CALL}",
    }

    changed = datetime.now(UTC) - timedelta(minutes=1)
    salesforce.records["Account"][0].update(Name="ABC Tech", SystemModstamp=stamp(changed))
    salesforce.records["Lead"][0].update(IsDeleted=True, SystemModstamp=stamp(changed))
    salesforce.requests.clear()

    second = await bridge.sync()

    assert second.ok
    assert second.results[0].deleted >= 1
    assert all("SystemModstamp >=" in q for q in salesforce.queries()[1:])
    renamed = await bridge.get(f"salesforce:company:{ACME}")
    assert renamed is not None and renamed.data.name == "ABC Tech"
    assert await bridge.get(f"salesforce:contact:{RAVI}") is None
