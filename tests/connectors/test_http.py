"""Tests for the shared web API plumbing. All offline: httpx.MockTransport stands in."""

import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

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
from agentbridge.connectors.http import (
    HttpClient,
    HttpConfig,
    OAuthTokenAuth,
    StaticTokenAuth,
)

SECRET = "very-secret-value"
TOKEN_URL = "https://login.example.com/oauth/token"
OK = httpx.Response(200, json={"ok": True})

Reply = httpx.Response | Exception


@dataclass
class Harness:
    client: HttpClient
    requests: list[httpx.Request] = field(default_factory=list)
    sleeps: list[float] = field(default_factory=list)


@pytest.fixture
def harness() -> Callable[..., Harness]:
    def build(replies: Iterable[Reply] = (OK,), *, auth: Any = None, **config: Any) -> Harness:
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

        client = HttpClient(
            auth or StaticTokenAuth(SECRET),
            config=HttpConfig(base_url="https://api.example.com", **config),
            transport=httpx.MockTransport(handler),
            sleep=record_sleep,
        )
        return Harness(client, requests, sleeps)

    return build


class FakeTokenServer:
    """An OAuth token endpoint that hands out numbered tokens."""

    def __init__(self, *replies: httpx.Response) -> None:
        self.replies = list(replies)
        self.issued = 0
        self.forms: list[dict[str, list[str]]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.forms.append(parse_qs(request.content.decode()))
        if self.replies:
            return self.replies.pop(0)
        self.issued += 1
        return httpx.Response(
            200, json={"access_token": f"token-{self.issued}", "expires_in": 3600}
        )

    def auth(self, **options: Any) -> OAuthTokenAuth:
        return OAuthTokenAuth(
            TOKEN_URL,
            {"grant_type": "refresh_token", "refresh_token": SECRET, "client_secret": SECRET},
            vendor="Example",
            transport=httpx.MockTransport(self.handle),
            **options,
        )


# Requests and responses


async def test_requests_go_to_the_base_url_with_auth(harness: Callable[..., Harness]) -> None:
    h = harness()

    assert await h.client.get("/v1/things", params={"limit": 5}) == {"ok": True}

    request = h.requests[0]
    assert str(request.url) == "https://api.example.com/v1/things?limit=5"
    assert request.headers["Authorization"] == f"Bearer {SECRET}"
    assert request.headers["Accept"] == "application/json"


async def test_extra_headers_are_sent_but_cannot_replace_auth(
    harness: Callable[..., Harness],
) -> None:
    h = harness()

    await h.client.get("/x", headers={"If-Modified-Since": "now", "Authorization": "forged"})

    assert h.requests[0].headers["If-Modified-Since"] == "now"
    assert h.requests[0].headers["Authorization"] == f"Bearer {SECRET}"


async def test_no_content_is_an_empty_result(harness: Callable[..., Harness]) -> None:
    assert await harness([httpx.Response(204)]).client.get("/x") == {}


async def test_success_without_a_json_object_is_an_error(harness: Callable[..., Harness]) -> None:
    with pytest.raises(ConnectorError, match="without a JSON object"):
        await harness([httpx.Response(200, json=[1])]).client.get("/x")


async def test_a_missing_base_url_is_reported() -> None:
    client = HttpClient(StaticTokenAuth("t"))

    with pytest.raises(ConfigurationError, match="needs a base_url"):
        await client.get("/x")


# Errors


@pytest.mark.parametrize(
    ("status", "error_type"),
    [
        (401, AuthenticationError),
        (403, PermissionDeniedError),
        (404, ResourceNotFoundError),
        (400, ConnectorError),
    ],
)
async def test_client_errors_are_raised_without_retrying(
    harness: Callable[..., Harness], status: int, error_type: type[ConnectorError]
) -> None:
    h = harness([httpx.Response(status, json={"code": "NOPE", "message": "Not allowed"})])

    with pytest.raises(error_type, match="returned .* NOPE: Not allowed") as excinfo:
        await h.client.get("/x")

    assert type(excinfo.value) is error_type
    assert excinfo.value.status_code == status
    assert len(h.requests) == 1


async def test_secrets_stay_out_of_errors_logs_and_reprs(
    harness: Callable[..., Harness], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="agentbridge")
    h = harness([httpx.Response(503), httpx.Response(401)])

    with pytest.raises(AuthenticationError) as excinfo:
        await h.client.get("/x")

    assert SECRET not in str(excinfo.value)
    assert SECRET not in caplog.text
    assert SECRET not in repr(StaticTokenAuth(SECRET))
    assert SECRET not in repr(FakeTokenServer().auth())


async def test_redirects_are_not_followed(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(302, headers={"Location": "https://evil.example.com/"})])

    with pytest.raises(ConnectorError):
        await h.client.get("/x")

    assert len(h.requests) == 1


# Retrying


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_transient_failures_of_reads_are_retried(
    harness: Callable[..., Harness], status: int
) -> None:
    h = harness([httpx.Response(status), OK])

    assert await h.client.get("/x") == {"ok": True}
    assert len(h.requests) == 2


async def test_posts_are_only_retried_when_marked_idempotent(
    harness: Callable[..., Harness],
) -> None:
    unsafe = harness([httpx.Response(503), OK])
    with pytest.raises(ConnectorError):
        await unsafe.client.post("/x", json={})
    assert len(unsafe.requests) == 1

    safe = harness([httpx.Response(503), OK])
    await safe.client.post("/x", json={}, idempotent=True)
    assert len(safe.requests) == 2


async def test_timeouts_are_retried_then_reported(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.ReadTimeout("slow")], max_retries=1)

    with pytest.raises(ConnectorTimeoutError, match="timed out"):
        await h.client.get("/x")

    assert len(h.requests) == 2


async def test_rate_limits_wait_as_asked(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(429, headers={"Retry-After": "3"}), OK])

    await h.client.get("/x")

    assert h.sleeps == [3.0]


async def test_rate_limits_without_retry_after_use_the_default_wait(
    harness: Callable[..., Harness],
) -> None:
    h = harness([httpx.Response(429), OK], rate_limit_wait=4.0)

    await h.client.get("/x")

    assert h.sleeps == [4.0]


async def test_long_waits_fail_instead_of_blocking(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(429, headers={"Retry-After": "3600"})])

    with pytest.raises(RateLimitError) as excinfo:
        await h.client.get("/x")

    assert excinfo.value.retry_after == 3600.0
    assert h.sleeps == []


async def test_backoff_grows_up_to_the_cap(harness: Callable[..., Harness]) -> None:
    h = harness([httpx.Response(503)], max_retries=4, backoff_base=1.0, backoff_max=5.0)

    with pytest.raises(ConnectorError):
        await h.client.get("/x")

    for slept, ceiling in zip(h.sleeps, [1.0, 2.0, 4.0, 5.0], strict=True):
        assert ceiling / 2 <= slept <= ceiling


# OAuth tokens


async def test_oauth_fetches_a_token_once_and_reuses_it(harness: Callable[..., Harness]) -> None:
    server = FakeTokenServer()
    h = harness(auth=server.auth())

    await h.client.get("/x")
    await h.client.get("/y")

    assert server.issued == 1
    assert [r.headers["Authorization"] for r in h.requests] == ["Bearer token-1"] * 2
    assert server.forms[0]["grant_type"] == ["refresh_token"]


async def test_a_rejected_token_is_renewed_once(harness: Callable[..., Harness]) -> None:
    server = FakeTokenServer()
    h = harness([httpx.Response(401), OK], auth=server.auth())

    assert await h.client.get("/x") == {"ok": True}

    assert server.issued == 2
    assert [r.headers["Authorization"] for r in h.requests] == [
        "Bearer token-1",
        "Bearer token-2",
    ]
    assert h.sleeps == []


async def test_a_new_token_that_is_also_rejected_fails(harness: Callable[..., Harness]) -> None:
    server = FakeTokenServer()
    h = harness([httpx.Response(401)], auth=server.auth())

    with pytest.raises(AuthenticationError):
        await h.client.get("/x")

    assert len(h.requests) == 2


async def test_a_permission_error_does_not_renew_the_token(
    harness: Callable[..., Harness],
) -> None:
    server = FakeTokenServer()
    h = harness([httpx.Response(403)], auth=server.auth())

    with pytest.raises(PermissionDeniedError):
        await h.client.get("/x")

    assert server.issued == 1


async def test_tokens_are_renewed_before_they_expire() -> None:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    server = FakeTokenServer()
    auth = server.auth(clock=lambda: now)

    await auth.token()
    now += timedelta(minutes=50)
    await auth.token()
    assert server.issued == 1

    now += timedelta(minutes=6)  # Inside the five minute margin before the hour is up.
    await auth.token()
    assert server.issued == 2


async def test_tokens_without_an_expiry_are_kept_until_rejected() -> None:
    server = FakeTokenServer(httpx.Response(200, json={"access_token": "forever"}))
    auth = server.auth()

    token = await auth.token()

    assert token.expires_at is None
    assert (await auth.token()).access_token == "forever"


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(400, json={"error": "invalid_grant", "error_description": "expired"}),
        httpx.Response(200, json={"error": "invalid_code"}),  # Zoho's way of failing.
        httpx.Response(200, json={"token_type": "Bearer"}),
    ],
)
async def test_failed_logins_raise_authentication_errors(reply: httpx.Response) -> None:
    auth = FakeTokenServer(reply).auth()

    with pytest.raises(AuthenticationError) as excinfo:
        await auth.token()

    assert SECRET not in str(excinfo.value)


async def test_token_server_outages_are_not_called_bad_credentials() -> None:
    auth = FakeTokenServer(httpx.Response(503)).auth()

    with pytest.raises(ConnectorError) as excinfo:
        await auth.token()

    assert not isinstance(excinfo.value, AuthenticationError)


def test_empty_credentials_are_rejected() -> None:
    with pytest.raises(ConfigurationError, match="empty: refresh_token"):
        OAuthTokenAuth(TOKEN_URL, {"refresh_token": "  "})
    with pytest.raises(ConfigurationError, match="empty"):
        StaticTokenAuth(" ")


async def test_closing_the_client_closes_the_token_client(
    harness: Callable[..., Harness],
) -> None:
    auth = FakeTokenServer().auth()
    h = harness(auth=auth)

    await h.client.close()

    assert auth._http.is_closed


# Configuration


@pytest.mark.parametrize("url", ["http://api.example.com", "api.example.com", "https://"])
def test_unsafe_or_malformed_urls_are_rejected(url: str) -> None:
    with pytest.raises(ConfigurationError, match="URL"):
        HttpConfig(base_url=url)
    with pytest.raises(ConfigurationError, match="URL"):
        OAuthTokenAuth(url, {"x": "y"})


def test_plain_http_is_allowed_for_local_test_servers() -> None:
    assert HttpConfig(base_url="http://localhost:8080/").base_url == "http://localhost:8080"


@pytest.mark.parametrize("package", ["salesforce", "zoho"])
def test_web_connectors_without_httpx_say_how_to_install_it(package: str) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys\nsys.modules['httpx'] = None\nimport agentbridge.connectors.{package}\n",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode != 0
    assert f"pip install agentbridge[{package}]" in result.stderr


async def test_static_token_scheme_is_configurable() -> None:
    auth = StaticTokenAuth(" t ", scheme="Zoho-oauthtoken")

    assert await auth.headers() == {"Authorization": "Zoho-oauthtoken t"}
