"""HubSpotClient tests. All run offline: httpx.MockTransport stands in for HubSpot."""

import json
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentbridge import (
    AuthenticationError,
    ConfigurationError,
    ConnectorError,
    ConnectorTimeoutError,
    PermissionDeniedError,
    RateLimitError,
    ResourceNotFoundError,
)
from agentbridge.connectors.hubspot import AccessTokenAuth, HubSpotClient, HubSpotConfig

FIXTURES = Path(__file__).parent / "fixtures"
TOKEN = "pat-test-secret-token"
OK = httpx.Response(200, json={"ok": True})
CONTACTS = "/crm/objects/{version}/contacts"


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


Reply = httpx.Response | Exception


@dataclass
class Harness:
    """A client whose requests are answered from a script and whose waits are recorded."""

    client: HubSpotClient
    requests: list[httpx.Request] = field(default_factory=list)
    sleeps: list[float] = field(default_factory=list)


@pytest.fixture
def harness() -> Callable[..., Harness]:
    def build(replies: Iterable[Reply] = (OK,), **config: Any) -> Harness:
        queue = list(replies)
        requests: list[httpx.Request] = []
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            reply = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(reply, Exception):
                raise reply
            return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

        async def record_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        client = HubSpotClient(
            AccessTokenAuth(TOKEN),
            config=HubSpotConfig(**config),
            transport=httpx.MockTransport(handler),
            sleep=record_sleep,
        )
        return Harness(client, requests, sleeps)

    return build


# URLs and versions


async def test_version_is_placed_where_the_path_asks(harness: Callable[..., Harness]) -> None:
    h = harness()

    await h.client.get(CONTACTS)

    assert str(h.requests[0].url) == "https://api.hubapi.com/crm/objects/2026-09/contacts"


async def test_base_url_and_version_are_configurable(harness: Callable[..., Harness]) -> None:
    h = harness(base_url="https://proxy.example.com/hubspot/", api_version="2026-03")

    await h.client.get(CONTACTS)

    assert (
        str(h.requests[0].url) == "https://proxy.example.com/hubspot/crm/objects/2026-03/contacts"
    )


async def test_version_can_be_overridden_per_request(harness: Callable[..., Harness]) -> None:
    h = harness()

    await h.client.get("/crm/{version}/objects/contacts", api_version="v3")

    assert h.requests[0].url.path == "/crm/v3/objects/contacts"


async def test_params_and_json_body_are_sent(harness: Callable[..., Harness]) -> None:
    h = harness()

    await h.client.post(CONTACTS + "/search", json={"limit": 5}, params={"archived": "false"})

    assert h.requests[0].method == "POST"
    assert h.requests[0].url.params["archived"] == "false"
    assert json.loads(h.requests[0].content) == {"limit": 5}


# Authentication


async def test_requests_carry_the_bearer_token(harness: Callable[..., Harness]) -> None:
    h = harness()

    await h.client.get(CONTACTS)

    assert h.requests[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert h.requests[0].headers["Accept"] == "application/json"


async def test_auth_is_asked_again_on_every_attempt() -> None:
    class RotatingAuth:
        calls = 0

        async def headers(self) -> Mapping[str, str]:
            self.calls += 1
            return {"Authorization": f"Bearer token-{self.calls}"}

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return httpx.Response(503 if len(seen) == 1 else 200, json={})

    async def no_sleep(seconds: float) -> None:
        pass

    client = HubSpotClient(RotatingAuth(), transport=httpx.MockTransport(handler), sleep=no_sleep)
    await client.get(CONTACTS)

    assert seen == ["Bearer token-1", "Bearer token-2"]


def test_empty_tokens_are_rejected() -> None:
    with pytest.raises(ConfigurationError, match="empty"):
        AccessTokenAuth("   ")


def test_surrounding_whitespace_is_removed_from_tokens() -> None:
    assert AccessTokenAuth(f" {TOKEN}\n").access_token == TOKEN


def test_token_stays_out_of_repr() -> None:
    assert TOKEN not in repr(AccessTokenAuth(TOKEN))


async def test_token_stays_out_of_errors_and_logs(
    harness: Callable[..., Harness], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="agentbridge")
    h = harness([httpx.Response(500), httpx.Response(401, json=fixture("error_401.json"))])

    with pytest.raises(AuthenticationError) as excinfo:
        await h.client.get(CONTACTS)

    assert TOKEN not in str(excinfo.value)
    assert TOKEN not in caplog.text


async def test_redirects_are_not_followed_so_the_token_cannot_leak(
    harness: Callable[..., Harness],
) -> None:
    h = harness([httpx.Response(302, headers={"Location": "https://evil.example.com/"})])

    with pytest.raises(ConnectorError) as excinfo:
        await h.client.get(CONTACTS)

    assert excinfo.value.status_code == 302
    assert len(h.requests) == 1


# Response bodies


async def test_returns_the_parsed_body(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(200, json={"results": [{"id": "1"}]})])

    assert await h.client.get(CONTACTS) == {"results": [{"id": "1"}]}


async def test_empty_success_returns_an_empty_dict(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(204)])

    assert await h.client.request("DELETE", CONTACTS + "/1") == {}


@pytest.mark.parametrize(
    "reply",
    [httpx.Response(200, text="<html>not json</html>"), httpx.Response(200, json=[1, 2])],
)
async def test_success_without_a_json_object_is_an_error(
    harness: Callable[..., Harness], reply: httpx.Response
) -> None:
    h = harness([reply])

    with pytest.raises(ConnectorError, match="without a JSON object"):
        await h.client.get(CONTACTS)


# Errors that retrying can't fix


@pytest.mark.parametrize(
    ("status", "body", "error_type"),
    [
        (401, fixture("error_401.json"), AuthenticationError),
        (403, fixture("error_403.json"), PermissionDeniedError),
        (404, {"status": "error", "message": "Not found"}, ResourceNotFoundError),
        (400, {"status": "error", "message": "Bad filter"}, ConnectorError),
    ],
)
async def test_client_errors_are_raised_without_retrying(
    harness: Callable[..., Harness],
    status: int,
    body: dict[str, Any],
    error_type: type[ConnectorError],
) -> None:
    h = harness([httpx.Response(status, json=body)])

    with pytest.raises(error_type) as excinfo:
        await h.client.get(CONTACTS)

    assert type(excinfo.value) is error_type
    assert excinfo.value.status_code == status
    assert body["message"] in str(excinfo.value)
    assert excinfo.value.correlation_id == body.get("correlationId")
    assert len(h.requests) == 1
    assert h.sleeps == []


async def test_correlation_id_is_quoted_for_support(harness: Callable[..., Harness]) -> None:
    body = fixture("error_403.json")
    h = harness([httpx.Response(403, json=body)])

    with pytest.raises(PermissionDeniedError, match=body["correlationId"]):
        await h.client.get(CONTACTS)


# Transient failures


@pytest.mark.parametrize("status", [500, 502, 503, 504, 521, 523, 524])
async def test_transient_statuses_are_retried(harness: Callable[..., Harness], status: int) -> None:
    h = harness([httpx.Response(status), OK])

    assert await h.client.get(CONTACTS) == {"ok": True}
    assert len(h.requests) == 2


@pytest.mark.parametrize("status", [522, 525, 526])
async def test_statuses_hubspot_says_need_support_are_not_retried(
    harness: Callable[..., Harness], status: int
) -> None:
    h = harness([httpx.Response(status)])

    with pytest.raises(ConnectorError):
        await h.client.get(CONTACTS)

    assert len(h.requests) == 1


async def test_retries_stop_at_the_limit(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(503)], max_retries=2)

    with pytest.raises(ConnectorError) as excinfo:
        await h.client.get(CONTACTS)

    assert excinfo.value.status_code == 503
    assert len(h.requests) == 3
    assert len(h.sleeps) == 2


async def test_max_retries_zero_disables_retrying(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(503)], max_retries=0)

    with pytest.raises(ConnectorError):
        await h.client.get(CONTACTS)

    assert len(h.requests) == 1


async def test_backoff_grows_exponentially_up_to_the_cap(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(503)], max_retries=4, backoff_base=1.0, backoff_max=5.0)

    with pytest.raises(ConnectorError):
        await h.client.get(CONTACTS)

    ceilings = [1.0, 2.0, 4.0, 5.0]
    assert len(h.sleeps) == len(ceilings)
    for slept, ceiling in zip(h.sleeps, ceilings, strict=True):
        assert ceiling / 2 <= slept <= ceiling


async def test_retry_after_on_a_transient_status_is_honoured(
    harness: Callable[..., Harness],
) -> None:
    h = harness([httpx.Response(503, headers={"Retry-After": "7"}), OK])

    await h.client.get(CONTACTS)

    assert h.sleeps == [7.0]


async def test_html_error_pages_from_gateways_are_handled(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(502, text="<html>Bad gateway</html>")], max_retries=0)

    with pytest.raises(ConnectorError, match="returned 502: Bad Gateway"):
        await h.client.get(CONTACTS)


# Requests that may not be safe to repeat


async def test_post_is_not_retried_when_the_outcome_is_unknown(
    harness: Callable[..., Harness],
) -> None:
    h = harness([httpx.Response(503)])

    with pytest.raises(ConnectorError):
        await h.client.post(CONTACTS, json={})

    assert len(h.requests) == 1


async def test_post_marked_idempotent_is_retried(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(503), OK])

    await h.client.post(CONTACTS + "/search", json={}, idempotent=True)

    assert len(h.requests) == 2


async def test_post_is_retried_when_it_was_refused(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(429, json=fixture("error_429.json")), OK])

    await h.client.post(CONTACTS, json={})

    assert len(h.requests) == 2


async def test_post_is_not_retried_after_a_timeout(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.ReadTimeout("slow")])

    with pytest.raises(ConnectorTimeoutError):
        await h.client.post(CONTACTS, json={})

    assert len(h.requests) == 1


# Timeouts and connection failures


async def test_configured_timeout_reaches_the_request(harness: Callable[..., Harness]) -> None:
    h = harness(timeout=12.5)

    await h.client.get(CONTACTS)

    assert h.requests[0].extensions["timeout"] == {
        "connect": 12.5,
        "read": 12.5,
        "write": 12.5,
        "pool": 12.5,
    }


async def test_timeouts_are_retried(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.ReadTimeout("slow"), OK])

    assert await h.client.get(CONTACTS) == {"ok": True}
    assert len(h.sleeps) == 1


async def test_timeouts_become_connector_timeout_errors(harness: Callable[..., Harness]) -> None:
    timeout = httpx.ConnectTimeout("slow")
    h = harness([timeout], max_retries=1)

    with pytest.raises(ConnectorTimeoutError, match="timed out") as excinfo:
        await h.client.get(CONTACTS)

    assert excinfo.value.__cause__ is timeout
    assert len(h.requests) == 2


async def test_connection_failures_become_connector_errors(
    harness: Callable[..., Harness],
) -> None:
    h = harness([httpx.ConnectError("no route to host")], max_retries=1)

    with pytest.raises(ConnectorError, match="no route to host"):
        await h.client.get(CONTACTS)

    assert len(h.requests) == 2


# Rate limits


def rate_limited(headers: Mapping[str, str] | None = None) -> httpx.Response:
    return httpx.Response(429, headers=headers, json=fixture("error_429.json"))


async def test_rate_limit_waits_for_retry_after(harness: Callable[..., Harness]) -> None:
    h = harness([rate_limited({"Retry-After": "3"}), OK])

    assert await h.client.get(CONTACTS) == {"ok": True}
    assert h.sleeps == [3.0]


async def test_retry_after_may_be_an_http_date(harness: Callable[..., Harness]) -> None:
    when = datetime.now(UTC) + timedelta(seconds=30)
    h = harness([rate_limited({"Retry-After": format_datetime(when, usegmt=True)}), OK])

    await h.client.get(CONTACTS)

    assert 25 <= h.sleeps[0] <= 30


async def test_retry_after_in_the_past_means_no_wait(harness: Callable[..., Harness]) -> None:
    when = datetime.now(UTC) - timedelta(minutes=5)
    h = harness([rate_limited({"Retry-After": format_datetime(when, usegmt=True)}), OK])

    await h.client.get(CONTACTS)

    assert h.sleeps == [0.0]


async def test_rate_limit_falls_back_to_the_window_header(harness: Callable[..., Harness]) -> None:
    h = harness([rate_limited({"X-HubSpot-RateLimit-Interval-Milliseconds": "10000"}), OK])

    await h.client.get(CONTACTS)

    assert h.sleeps == [10.0]


async def test_rate_limit_without_headers_uses_the_default_wait(
    harness: Callable[..., Harness],
) -> None:
    h = harness([rate_limited(), OK], rate_limit_wait=4.0)

    await h.client.get(CONTACTS)

    assert h.sleeps == [4.0]


@pytest.mark.parametrize("value", ["soon", "nan", "inf", "-5", ""])
async def test_unusable_retry_after_values_are_ignored(
    harness: Callable[..., Harness], value: str
) -> None:
    h = harness([rate_limited({"Retry-After": value}), OK], rate_limit_wait=4.0)

    await h.client.get(CONTACTS)

    assert h.sleeps == [4.0]


async def test_daily_limit_fails_immediately(harness: Callable[..., Harness]) -> None:
    body = fixture("error_429_daily.json")
    headers = {"X-HubSpot-RateLimit-Interval-Milliseconds": "10000"}
    h = harness([httpx.Response(429, headers=headers, json=body)])

    with pytest.raises(RateLimitError, match="daily limit") as excinfo:
        await h.client.get(CONTACTS)

    assert excinfo.value.retry_after is None
    assert len(h.requests) == 1
    assert h.sleeps == []


async def test_wait_longer_than_the_maximum_fails_instead_of_blocking(
    harness: Callable[..., Harness],
) -> None:
    h = harness([rate_limited({"Retry-After": "3600"})], max_retry_wait=60.0)

    with pytest.raises(RateLimitError) as excinfo:
        await h.client.get(CONTACTS)

    assert excinfo.value.retry_after == 3600.0
    assert len(h.requests) == 1
    assert h.sleeps == []


async def test_exhausted_rate_limit_retries_report_the_wait(
    harness: Callable[..., Harness],
) -> None:
    h = harness([rate_limited({"Retry-After": "2"})], max_retries=2)

    with pytest.raises(RateLimitError) as excinfo:
        await h.client.get(CONTACTS)

    assert excinfo.value.retry_after == 2.0
    assert excinfo.value.status_code == 429
    assert h.sleeps == [2.0, 2.0]


# Other statuses HubSpot documents as retryable


async def test_locked_waits_at_least_two_seconds(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(423), OK], backoff_base=0.1)

    await h.client.post(CONTACTS, json={})

    assert h.sleeps == [2.0]


async def test_migration_in_progress_honours_a_short_retry_after(
    harness: Callable[..., Harness],
) -> None:
    h = harness([httpx.Response(477, headers={"Retry-After": "5"}), OK])

    await h.client.get(CONTACTS)

    assert h.sleeps == [5.0]


async def test_long_migration_fails_with_the_wait_reported(
    harness: Callable[..., Harness],
) -> None:
    h = harness([httpx.Response(477, headers={"Retry-After": "86400"})])

    with pytest.raises(ConnectorError) as excinfo:
        await h.client.get(CONTACTS)

    assert excinfo.value.retry_after == 86400.0
    assert h.sleeps == []


async def test_migration_without_a_retry_after_is_not_retried(
    harness: Callable[..., Harness],
) -> None:
    h = harness([httpx.Response(477)])

    with pytest.raises(ConnectorError):
        await h.client.get(CONTACTS)

    assert len(h.requests) == 1


# Configuration and lifecycle


@pytest.mark.parametrize(
    "base_url", ["http://api.hubapi.com", "ftp://api.hubapi.com", "api.hubapi.com", "https://"]
)
def test_unsafe_or_malformed_base_urls_are_rejected(base_url: str) -> None:
    with pytest.raises(ConfigurationError, match="base_url"):
        HubSpotConfig(base_url=base_url)


def test_plain_http_is_allowed_for_local_test_servers() -> None:
    assert HubSpotConfig(base_url="http://localhost:8080").base_url == "http://localhost:8080"


@pytest.mark.parametrize(
    ("settings", "message"),
    [({"max_retries": -1}, "max_retries"), ({"timeout": 0}, "timeout")],
)
def test_invalid_settings_are_rejected(settings: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        HubSpotConfig(**settings)


async def test_context_manager_closes_the_connection(harness: Callable[..., Harness]) -> None:
    h = harness()

    async with h.client as client:
        await client.get(CONTACTS)

    assert h.client._http.is_closed


# httpx stays optional


def run_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False, timeout=60
    )


def test_core_package_works_without_httpx() -> None:
    result = run_python(
        "import sys\n"
        "sys.modules['httpx'] = None\n"
        "import agentbridge, agentbridge.connectors\n"
        "agentbridge.AgentBridge().register(agentbridge.connectors.MemoryConnector({}))\n"
    )

    assert result.returncode == 0, result.stderr


def test_core_package_does_not_import_httpx() -> None:
    result = run_python(
        "import sys\n"
        "import agentbridge, agentbridge.connectors\n"
        "assert 'httpx' not in sys.modules\n"
    )

    assert result.returncode == 0, result.stderr


def test_hubspot_without_httpx_says_how_to_install_it() -> None:
    result = run_python(
        "import sys\nsys.modules['httpx'] = None\nimport agentbridge.connectors.hubspot\n"
    )

    assert result.returncode != 0
    assert "pip install agentbridge[hubspot]" in result.stderr
