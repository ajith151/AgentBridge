"""Zoho CRM connector tests, against a fake that enforces Zoho's documented rules."""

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
    MappingError,
    PermissionDeniedError,
)
from agentbridge.connectors import get_connector_class
from agentbridge.connectors.zoho import (
    ZohoClient,
    ZohoConfig,
    ZohoCRMConnector,
    ZohoMapper,
    api_domain,
    refresh_token_auth,
    static_token_auth,
)
from agentbridge.normalization import (
    ActivityKind,
    CompanyData,
    DealStatus,
    MappingContext,
    Relationship,
    to_record,
)

API = "https://www.zohoapis.in"
IST = "+05:30"

ACC1, ACC2 = "4150868000000224001", "4150868000000224002"
CON1, LEAD1 = "4150868000000231001", "4150868000000242001"
DEAL1 = "4150868000000255001"
CALL1, EVENT1, TASK1, NOTE1 = (
    "4150868000000261001",
    "4150868000000262001",
    "4150868000000263001",
    "4150868000000264001",
)
OCT_1 = "2026-10-01T15:30:00+05:30"


def lookup(name: str, record_id: str) -> dict[str, str]:
    return {"name": name, "id": record_id}


def zrecord(record_id: str, modified: str = OCT_1, **fields: Any) -> dict[str, Any]:
    return {
        "id": record_id,
        "Created_Time": "2026-01-15T15:00:00+05:30",
        "Modified_Time": modified,
        "Owner": {"name": "Priya", "id": "4150868000000190001", "email": "priya@abc.example"},
        "$approved": True,
        "$editable": True,
        **fields,
    }


def sample_modules() -> dict[str, list[dict[str, Any]]]:
    return {
        "Accounts": [
            zrecord(
                ACC1,
                Account_Name="ABC Technologies",
                Website="www.abc.example",
                Industry="Technology",
                Employees=250,
                Annual_Revenue=12000000.0,
                Billing_City="Bengaluru",
                Billing_Country="India",
                Tier="Gold",
                Tag=[],
            ),
            zrecord(
                ACC2,
                "2026-10-05T15:30:00+05:30",
                Account_Name="Northwind Foods",
                Parent_Account=lookup("ABC Technologies", ACC1),
            ),
        ],
        "Contacts": [
            zrecord(
                CON1,
                First_Name="Asha",
                Last_Name="Rao",
                Title="CTO",
                Email="asha@abc.example",
                Account_Name=lookup("ABC Technologies", ACC1),
            )
        ],
        "Leads": [
            zrecord(
                LEAD1,
                First_Name="Ravi",
                Last_Name="Kumar",
                Designation="Head of IT",
                Company="Contoso",
                Lead_Status="Contacted",
            )
        ],
        "Deals": [
            zrecord(
                DEAL1,
                Deal_Name="ABC enterprise plan",
                Amount=120000.0,
                Stage="Proposal/Price Quote",
                Probability=75,
                Closing_Date="2026-12-01",
                Pipeline={"name": "Standard (Standard)", "id": "4150868000000091023"},
                Account_Name=lookup("ABC Technologies", ACC1),
                Contact_Name=lookup("Asha Rao", CON1),
            )
        ],
        "Calls": [
            zrecord(
                CALL1,
                Subject="Discovery call",
                Description="Discussed the enterprise plan.",
                Call_Type="Outbound",
                Call_Start_Time="2026-10-02T10:00:00+05:30",
                Call_Duration="30:00",
                Who_Id=lookup("Asha Rao", CON1),
                What_Id=lookup("ABC enterprise plan", DEAL1),
                **{"$se_module": "Deals"},
            )
        ],
        "Events": [
            zrecord(
                EVENT1,
                Event_Title="Contract review",
                Start_DateTime="2026-10-03T11:00:00+05:30",
                What_Id=lookup("ABC Technologies", ACC1),
                **{"$se_module": "Accounts"},
            )
        ],
        "Tasks": [
            zrecord(
                TASK1,
                Subject="Send contract",
                Due_Date="2026-10-04",
                Status="Not Started",
                What_Id=lookup("Ravi Kumar", LEAD1),
                **{"$se_module": "Leads"},
            )
        ],
        "Notes": [
            zrecord(
                NOTE1,
                Note_Title=None,
                Note_Content="Budget approved.",
                Parent_Id={
                    "name": "ABC enterprise plan",
                    "id": DEAL1,
                    "module": {"api_name": "Deals", "id": "4150868000000002181"},
                },
            )
        ],
    }


def ztime(value: str) -> datetime:
    return datetime.fromisoformat(value)


class FakeZoho:
    """Serves records the way Zoho CRM documents, refusing what Zoho would refuse."""

    def __init__(self, page_size: int = 200) -> None:
        self.modules = sample_modules()
        self.deleted: dict[str, list[dict[str, Any]]] = {}
        self.page_size = page_size
        self.requests: list[httpx.Request] = []
        self.token_requests: list[dict[str, list[str]]] = []
        self.issued = 0
        self.valid_token = "token-1"

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def client(self) -> ZohoClient:
        async def no_sleep(seconds: float) -> None:
            pass

        return ZohoClient(
            static_token_auth("token-1"),
            config=ZohoConfig(base_url=API),
            transport=self.transport(),
            sleep=no_sleep,
        )

    def connector(self, **options: Any) -> ZohoCRMConnector:
        return ZohoCRMConnector(client=self.client(), **options)

    def requests_to(self, pattern: str) -> list[httpx.Request]:
        return [r for r in self.requests if re.search(pattern, r.url.path)]

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/v2/token":
            self.token_requests.append(parse_qs(request.content.decode()))
            self.issued += 1
            return httpx.Response(
                200,
                json={
                    "access_token": f"token-{self.issued}",
                    "api_domain": API,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                },
            )
        self.requests.append(request)
        if request.headers.get("Authorization") != f"Zoho-oauthtoken {self.valid_token}":
            return httpx.Response(
                401, json={"code": "INVALID_TOKEN", "message": "invalid oauth token", "details": {}}
            )
        path = request.url.path
        if match := re.fullmatch(r"/crm/v8/(\w+)", path):
            return self._list(match[1], request)
        if match := re.fullmatch(r"/crm/v8/(\w+)/deleted", path):
            return self._deleted(match[1], request)
        if match := re.fullmatch(r"/crm/v8/(\w+)/([^/]+)", path):
            return self._read(match[1], match[2])
        return httpx.Response(404, json={"code": "INVALID_URL_PATTERN", "message": path})

    def _since(self, request: httpx.Request) -> datetime | None:
        value = request.headers.get("If-Modified-Since")
        return None if value is None else datetime.fromisoformat(value)

    def _list(self, module: str, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        fields = params.get("fields", "")
        if not fields:
            return httpx.Response(400, json={"code": "REQUIRED_PARAM_MISSING", "message": "fields"})
        if len(fields.split(",")) > 50:
            return httpx.Response(400, json={"code": "LIMIT_EXCEEDED", "message": "fields"})
        per_page = int(params.get("per_page", 200))
        if per_page > 200:
            return httpx.Response(400, json={"code": "INVALID_DATA", "message": "per_page"})
        if "page_token" in params:
            start = int(params["page_token"].removeprefix("tok-"))
        else:
            start = (int(params.get("page", 1)) - 1) * per_page
            if start + per_page > 2000:
                return httpx.Response(
                    400, json={"code": "DISCRETE_PAGINATION_LIMIT_EXCEEDED", "message": "page"}
                )
        since = self._since(request)
        rows = [
            r
            for r in self.modules.get(module, [])
            if since is None or ztime(r["Modified_Time"]) >= since
        ]
        if not rows:
            return httpx.Response(304 if since else 204)
        page_size = min(per_page, self.page_size)
        names = set(fields.split(","))
        chunk = [
            {k: v for k, v in r.items() if k in names or k == "id" or k.startswith("$")}
            for r in rows[start : start + page_size]
        ]
        more = start + page_size < len(rows)
        info: dict[str, Any] = {"per_page": per_page, "count": len(chunk), "more_records": more}
        if more:
            info["next_page_token"] = f"tok-{start + page_size}"
        return httpx.Response(200, json={"data": chunk, "info": info})

    def _deleted(self, module: str, request: httpx.Request) -> httpx.Response:
        assert request.url.params["type"] == "all"
        since = self._since(request)
        rows = [
            r
            for r in self.deleted.get(module, [])
            if since is None or ztime(r["deleted_time"]) >= since
        ]
        if not rows:
            return httpx.Response(304 if since else 204)
        return httpx.Response(200, json={"data": rows, "info": {"more_records": False}})

    def _read(self, module: str, record_id: str) -> httpx.Response:
        for row in self.modules.get(module, []):
            if row["id"] == record_id:
                return httpx.Response(200, json={"data": [row]})
        return httpx.Response(204)


def deleted_entry(record_id: str, when: str) -> dict[str, Any]:
    return {
        "deleted_by": {"name": "Priya", "id": "4150868000000190001"},
        "id": record_id,
        "display_name": "Gone",
        "type": "recycle",
        "created_by": {"name": "Priya", "id": "4150868000000190001"},
        "deleted_time": when,
    }


@pytest.fixture
def zoho() -> FakeZoho:
    return FakeZoho()


async def raws(connector: ZohoCRMConnector, entity_type: str, **options: Any) -> list[Any]:
    return [raw async for raw in connector.fetch(entity_type, **options)]


CTX = MappingContext(source="zoho_crm", connection="zoho_crm", tenant_id="acme")


def raw_of(module: str, index: int = 0, **changes: Any) -> dict[str, Any]:
    return {**sample_modules()[module][index], "_module": module, **changes}


def to_adm(entity_type: str, raw: dict[str, Any], mapper: ZohoMapper | None = None) -> Any:
    return to_record((mapper or ZohoMapper()).map(entity_type, raw), CTX)


# Reading


async def test_full_reads_list_every_record_with_named_fields(zoho: FakeZoho) -> None:
    records = await raws(zoho.connector(), "company")

    assert [r["id"] for r in records] == [ACC1, ACC2]
    assert {r["_module"] for r in records} == {"Accounts"}
    first = zoho.requests[0]
    assert first.url.path == "/crm/v8/Accounts"
    assert first.url.params["per_page"] == "200"
    assert {"Account_Name", "Website", "Modified_Time"} <= set(
        first.url.params["fields"].split(",")
    )
    assert "If-Modified-Since" not in first.headers
    assert first.headers["Authorization"] == "Zoho-oauthtoken token-1"


async def test_pages_follow_page_tokens_past_2000_records(zoho: FakeZoho) -> None:
    zoho.modules["Accounts"] = [zrecord(str(i)) for i in range(2300)]

    records = await raws(zoho.connector(), "company")

    assert len(records) == 2300
    listing = zoho.requests_to(r"/Accounts$")
    assert listing[0].url.params.get("page") == "1"
    assert [r.url.params.get("page_token") for r in listing[1:]] == [
        f"tok-{n}" for n in range(200, 2300, 200)
    ]


async def test_contacts_include_leads(zoho: FakeZoho) -> None:
    records = await raws(zoho.connector(), "contact")

    assert [(r["_module"], r["id"]) for r in records] == [("Contacts", CON1), ("Leads", LEAD1)]


async def test_activities_come_from_four_modules(zoho: FakeZoho) -> None:
    records = await raws(zoho.connector(), "activity")

    assert [r["_module"] for r in records] == ["Calls", "Events", "Tasks", "Notes"]
    assert zoho.requests_to("/Notes/deleted") == []


async def test_extra_fields_are_requested(zoho: FakeZoho) -> None:
    await raws(zoho.connector(extra_fields={"Accounts": ["Tier", "Account_Name"]}), "company")

    requested = zoho.requests[0].url.params["fields"].split(",")
    assert "Tier" in requested
    assert requested.count("Account_Name") == 1


def test_too_many_fields_are_refused_before_asking_zoho() -> None:
    with pytest.raises(ConfigurationError, match="at most 50 fields"):
        ZohoCRMConnector(access_token="t", extra_fields={"Accounts": [f"F{i}" for i in range(40)]})


# Changes and deletions


async def test_changes_use_if_modified_since(zoho: FakeZoho) -> None:
    connector = zoho.connector(sync_overlap=timedelta(0))

    records = await raws(connector, "company", since=datetime(2026, 10, 3, tzinfo=UTC))

    assert [r["id"] for r in records] == [ACC2]
    assert zoho.requests[0].headers["If-Modified-Since"] == "2026-10-03T00:00:00+00:00"


async def test_nothing_changed_is_an_empty_result(zoho: FakeZoho) -> None:
    since = datetime(2027, 1, 1, tzinfo=UTC)

    assert await raws(zoho.connector(), "company", since=since) == []
    assert zoho.requests[0].url.path == "/crm/v8/Accounts"


async def test_deleted_records_are_reported(zoho: FakeZoho) -> None:
    zoho.deleted["Accounts"] = [
        deleted_entry("4150868000000224009", "2026-10-20T10:00:00+05:30"),
        deleted_entry("4150868000000224008", "2026-01-01T10:00:00+05:30"),
    ]

    full = await raws(zoho.connector(), "company")
    recent = await raws(zoho.connector(), "company", since=datetime(2026, 10, 10, tzinfo=UTC))

    assert [r["id"] for r in full if r.get("_deleted")] == [
        "4150868000000224009",
        "4150868000000224008",
    ]
    assert [r["id"] for r in recent if r.get("_deleted")] == ["4150868000000224009"]
    source = ZohoMapper().map("company", recent[-1])
    assert source.deleted is True
    assert source.updated_at == datetime(2026, 10, 20, 4, 30, tzinfo=UTC)


async def test_deleted_leads_and_activities_keep_their_prefixed_ids(zoho: FakeZoho) -> None:
    zoho.deleted["Leads"] = [deleted_entry("1", "2026-10-20T10:00:00+05:30")]
    zoho.deleted["Calls"] = [deleted_entry("2", "2026-10-20T10:00:00+05:30")]
    mapper = ZohoMapper()

    contacts = await raws(zoho.connector(), "contact")
    activities = await raws(zoho.connector(), "activity")

    assert mapper.map("contact", contacts[-1]).source_id == "leads:1"
    assert mapper.map("activity", activities[1]).source_id == "calls:2"


# Single records


async def test_fetch_one_undoes_the_id_prefixes(zoho: FakeZoho) -> None:
    connector = zoho.connector()

    lead = await connector.fetch_one("contact", f"leads:{LEAD1}")
    contact = await connector.fetch_one("contact", CON1)
    note = await connector.fetch_one("activity", f"notes:{NOTE1}")

    assert lead is not None and lead["Company"] == "Contoso"
    assert contact is not None and contact["First_Name"] == "Asha"
    assert note is not None and note["_module"] == "Notes"
    assert [r.url.path for r in zoho.requests] == [
        f"/crm/v8/Leads/{LEAD1}",
        f"/crm/v8/Contacts/{CON1}",
        f"/crm/v8/Notes/{NOTE1}",
    ]


async def test_fetch_one_returns_none_when_the_record_is_gone(zoho: FakeZoho) -> None:
    assert await zoho.connector().fetch_one("company", "404") is None


@pytest.mark.parametrize(
    ("entity_type", "source_id"),
    [("activity", CALL1), ("activity", "chats:1"), ("contact", "calls:1"), ("company", "")],
)
async def test_fetch_one_rejects_malformed_ids(
    zoho: FakeZoho, entity_type: str, source_id: str
) -> None:
    with pytest.raises(ConfigurationError, match="source ids look like"):
        await zoho.connector().fetch_one(entity_type, source_id)


async def test_fetch_one_cannot_be_steered_to_another_endpoint(zoho: FakeZoho) -> None:
    await zoho.connector().fetch_one("company", "../settings/users")

    assert zoho.requests[0].url.raw_path.startswith(b"/crm/v8/Accounts/..%2Fsettings%2Fusers")


# Mapping


def test_accounts_become_companies() -> None:
    record = to_adm("company", raw_of("Accounts"))

    assert record.id == f"zoho_crm:company:{ACC1}"
    assert record.data == CompanyData(
        name="ABC Technologies",
        domain="abc.example",
        industry="Technology",
        employee_count=250,
        annual_revenue=Decimal("12000000"),
        city="Bengaluru",
        country="India",
        custom_fields={
            "Website": "www.abc.example",
            "Tier": "Gold",
            "Owner": {"name": "Priya", "id": "4150868000000190001", "email": "priya@abc.example"},
        },
    )
    assert record.metadata.source_updated_at == datetime(2026, 10, 1, 10, tzinfo=UTC)


def test_parent_accounts_become_links() -> None:
    record = to_adm("company", raw_of("Accounts", 1))

    assert record.relationships == [
        Relationship(kind="subsidiary_of", target_id=f"zoho_crm:company:{ACC1}")
    ]


def test_contacts_and_leads_become_contacts() -> None:
    contact = to_adm("contact", raw_of("Contacts"))
    lead = to_adm("contact", raw_of("Leads"))

    assert contact.source_id == CON1
    assert contact.data.full_name == "Asha Rao"
    assert contact.relationships == [
        Relationship(kind="works_at", target_id=f"zoho_crm:company:{ACC1}")
    ]
    assert lead.id == f"zoho_crm:contact:leads:{LEAD1}"
    assert lead.data.lifecycle_stage == "lead"
    assert lead.data.job_title == "Head of IT"
    assert lead.data.custom_fields["Company"] == "Contoso"


def test_deals_are_translated_with_their_links() -> None:
    deal = to_adm("deal", raw_of("Deals"))

    assert deal.data.name == "ABC enterprise plan"
    assert deal.data.amount == Decimal("120000")
    assert deal.data.stage == "Proposal/Price Quote"
    assert deal.data.status == DealStatus.OPEN
    assert deal.data.pipeline == "Standard (Standard)"
    assert deal.data.close_date == date(2026, 12, 1)
    assert {r.target_id for r in deal.relationships} == {
        f"zoho_crm:company:{ACC1}",
        f"zoho_crm:contact:{CON1}",
    }


@pytest.mark.parametrize(
    ("stage", "status"),
    [
        ("Closed Won", DealStatus.WON),
        ("Closed Lost", DealStatus.LOST),
        ("Closed-Lost to Competition", DealStatus.LOST),
        ("Negotiation/Review", DealStatus.OPEN),
        (None, None),
    ],
)
def test_deal_status_is_read_from_the_stage_name(stage: str | None, status: Any) -> None:
    assert to_adm("deal", raw_of("Deals", Stage=stage)).data.status == status


def test_organisations_can_name_their_own_won_and_lost_stages() -> None:
    mapper = ZohoMapper(won_stages={"Signed"}, lost_stages={"Gone quiet"})

    assert to_adm("deal", raw_of("Deals", Stage="Signed"), mapper).data.status == "won"
    assert to_adm("deal", raw_of("Deals", Stage="Gone quiet"), mapper).data.status == "lost"
    assert to_adm("deal", raw_of("Deals", Stage="Closed Won"), mapper).data.status == "open"


@pytest.mark.parametrize(
    ("module", "kind", "subject", "body", "occurred_at", "linked"),
    [
        (
            "Calls",
            ActivityKind.CALL,
            "Discovery call",
            "Discussed the enterprise plan.",
            datetime(2026, 10, 2, 4, 30, tzinfo=UTC),
            {f"zoho_crm:contact:{CON1}", f"zoho_crm:deal:{DEAL1}"},
        ),
        (
            "Events",
            ActivityKind.MEETING,
            "Contract review",
            None,
            datetime(2026, 10, 3, 5, 30, tzinfo=UTC),
            {f"zoho_crm:company:{ACC1}"},
        ),
        (
            "Tasks",
            ActivityKind.TASK,
            "Send contract",
            None,
            datetime(2026, 10, 4, tzinfo=UTC),
            {f"zoho_crm:contact:leads:{LEAD1}"},
        ),
        (
            "Notes",
            ActivityKind.NOTE,
            None,
            "Budget approved.",
            datetime(2026, 1, 15, 9, 30, tzinfo=UTC),
            {f"zoho_crm:deal:{DEAL1}"},
        ),
    ],
)
def test_all_four_activity_modules_are_translated(
    module: str,
    kind: ActivityKind,
    subject: str | None,
    body: str | None,
    occurred_at: datetime,
    linked: set[str],
) -> None:
    record = to_adm("activity", raw_of(module))

    assert record.source_id.startswith(f"{module.lower()}:")
    assert record.data.kind == kind
    assert record.data.subject == subject
    assert record.data.body == body
    assert record.data.occurred_at == occurred_at
    assert {r.target_id for r in record.relationships} == linked


def test_zoho_bookkeeping_and_empty_values_are_left_out() -> None:
    record = to_adm("company", raw_of("Accounts"))

    assert not any(key.startswith("$") for key in record.data.custom_fields)
    assert "Tag" not in record.data.custom_fields
    assert record.raw_data["$approved"] is True


@pytest.mark.parametrize(
    ("entity_type", "raw"),
    [
        ("company", {"_module": "Accounts", "Account_Name": "No id"}),
        ("activity", {"id": "1", "_module": "Chats"}),
        ("activity", {"id": "1"}),
        ("company", {**raw_of("Accounts"), "Employees": "lots"}),
    ],
)
def test_unmappable_records_raise_mapping_errors(entity_type: str, raw: dict[str, Any]) -> None:
    with pytest.raises(MappingError, match="cannot map"):
        to_adm(entity_type, raw)


# Logging in


async def test_refresh_tokens_log_in_at_the_accounts_data_centre(zoho: FakeZoho) -> None:
    transport = zoho.transport()
    auth = refresh_token_auth(
        client_id="1000.ID",
        client_secret="secret",
        refresh_token="1000.refresh",
        data_center="in",
        transport=transport,
    )
    connector = ZohoCRMConnector(client=ZohoClient(auth, transport=transport))

    await connector.authenticate()

    assert zoho.token_requests[0]["grant_type"] == ["refresh_token"]
    assert zoho.token_requests[0]["refresh_token"] == ["1000.refresh"]
    assert str(zoho.requests[0].url).startswith(f"{API}/crm/v8/Accounts")
    assert zoho.requests[0].headers["Authorization"] == "Zoho-oauthtoken token-1"


async def test_an_invalid_token_is_renewed(zoho: FakeZoho) -> None:
    zoho.valid_token = "token-2"
    transport = zoho.transport()
    auth = refresh_token_auth(
        client_id="i", client_secret="s", refresh_token="r", data_center="in", transport=transport
    )
    connector = ZohoCRMConnector(client=ZohoClient(auth, transport=transport))

    assert [r["id"] for r in await raws(connector, "deal")] == [DEAL1]
    assert zoho.issued == 2


async def test_a_failed_grant_reported_with_a_200_is_still_a_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": "invalid_code"})

    transport = httpx.MockTransport(handler)
    auth = refresh_token_auth(
        client_id="i", client_secret="s", refresh_token="r", transport=transport
    )
    connector = ZohoCRMConnector(client=ZohoClient(auth, transport=transport))

    with pytest.raises(AuthenticationError, match="invalid_code"):
        await connector.authenticate()


async def test_a_missing_scope_is_a_permission_error_not_a_bad_token() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            401, json={"code": "OAUTH_SCOPE_MISMATCH", "message": "invalid oauth scope"}
        )

    client = ZohoClient(
        static_token_auth("t"),
        config=ZohoConfig(base_url=API),
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(PermissionDeniedError, match="OAUTH_SCOPE_MISMATCH"):
        await ZohoCRMConnector(client=client).authenticate()

    assert len(calls) == 1


@pytest.mark.parametrize(
    ("data_center", "domain"),
    [("com", "https://www.zohoapis.com"), ("in", API), ("ca", "https://www.zohoapis.ca")],
)
def test_data_centres_have_their_own_api_domain(data_center: str, domain: str) -> None:
    assert api_domain(data_center) == domain
    connector = ZohoCRMConnector(access_token="t", data_center=data_center)
    assert connector._client.config.base_url == domain


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({}, "client_id, client_secret and refresh_token"),
        ({"client_id": "i", "client_secret": "s"}, "client_id, client_secret and refresh_token"),
        ({"access_token": "t", "client_id": "i"}, "not both"),
        ({"access_token": "t", "data_center": "mars"}, "unknown Zoho data centre 'mars'"),
        ({"access_token": "t", "entity_types": ["invoice"]}, "no entity type 'invoice'"),
        ({"access_token": "t", "extra_fields": {"Account": ["x"]}}, "unknown Zoho CRM modules"),
    ],
)
def test_setup_mistakes_are_reported(options: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        ZohoCRMConnector(**options)


def test_zoho_crm_is_found_by_name() -> None:
    assert get_connector_class("zoho_crm") is ZohoCRMConnector


# Working with the rest of AgentBridge


async def test_full_then_incremental_sync_through_agentbridge(zoho: FakeZoho) -> None:
    bridge = AgentBridge()
    bridge.register(zoho.connector(extra_fields={"Accounts": ["Tier"]}))

    first = await bridge.sync()

    assert first.ok, first.failed
    assert first.results[0].upserted == 9
    assert first.results[0].skipped == 0
    task = await bridge.get(f"zoho_crm:activity:tasks:{TASK1}")
    assert task is not None
    assert [r.target_id for r in task.relationships] == [f"zoho_crm:contact:leads:{LEAD1}"]
    assert await bridge.get(f"zoho_crm:contact:leads:{LEAD1}") is not None
    assert {r.id for r in await bridge.search("enterprise plan")} >= {
        f"zoho_crm:deal:{DEAL1}",
        f"zoho_crm:activity:calls:{CALL1}",
    }
    assert await bridge.get_records("company", filters={"Tier": "Gold"})

    changed = (datetime.now(UTC) - timedelta(minutes=1)).isoformat(timespec="seconds")
    zoho.modules["Accounts"][0].update(Account_Name="ABC Tech", Modified_Time=changed)
    zoho.modules["Contacts"].clear()
    zoho.deleted["Contacts"] = [deleted_entry(CON1, changed)]
    zoho.requests.clear()

    second = await bridge.sync()

    assert second.ok, second.failed
    assert second.results[0].deleted == 1
    assert all("If-Modified-Since" in r.headers for r in zoho.requests[1:])
    renamed = await bridge.get(f"zoho_crm:company:{ACC1}")
    assert renamed is not None and renamed.data.name == "ABC Tech"
    assert await bridge.get(f"zoho_crm:contact:{CON1}") is None
