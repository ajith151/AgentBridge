"""Low-level HTTP client for the Salesforce REST API.

Adds what is particular to Salesforce on top of the shared ``HttpClient``: the
instance URL that comes from logging in, versioned paths, Salesforce's error
bodies (a list of ``{"errorCode", "message"}``), and its API request limit, which
it reports as a 403 rather than a 429.

https://developer.salesforce.com/docs/atlas.en-us.api_rest.meta/api_rest/errorcodes.htm
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from agentbridge.connectors.http import (
    Auth,
    HttpClient,
    HttpConfig,
    OAuthTokenAuth,
    check_base_url,
)
from agentbridge.core.exceptions import (
    AuthenticationError,
    ConfigurationError,
    ConnectorError,
    PermissionDeniedError,
    RateLimitError,
    ResourceNotFoundError,
)

if TYPE_CHECKING:
    import httpx

_LIMIT_EXCEEDED = "REQUEST_LIMIT_EXCEEDED"
_API_VERSION = re.compile(r"\d{2,3}\.0")


@dataclass(frozen=True)
class SalesforceConfig(HttpConfig):
    """Settings for ``SalesforceClient``.

    ``base_url`` is the org's instance URL, e.g. ``https://acme.my.salesforce.com``.
    It can be left out when logging in through OAuth, which supplies it.
    """

    api_version: str = "66.0"
    """The REST API version, without the ``v``. Salesforce supports each one for years."""

    def __post_init__(self) -> None:
        super().__post_init__()
        if not _API_VERSION.fullmatch(self.api_version):
            raise ConfigurationError(
                f"Salesforce api_version looks like '66.0', got {self.api_version!r}"
            )


class SalesforceClient(HttpClient):
    """Sends requests to one Salesforce org.

    ``data_path`` builds paths under the versioned REST API::

        async with SalesforceClient(auth, config=SalesforceConfig()) as client:
            soql = {"q": "SELECT Id FROM Account"}
            page = await client.get(client.data_path("query"), params=soql)
    """

    vendor = "Salesforce"
    config: SalesforceConfig

    def __init__(
        self, auth: Auth, *, config: SalesforceConfig | None = None, **options: Any
    ) -> None:
        super().__init__(auth, config=config or SalesforceConfig(), **options)

    async def base_url(self) -> str:
        if isinstance(self.auth, OAuthTokenAuth):
            instance = (await self.auth.token()).response.get("instance_url")
            if isinstance(instance, str) and instance:
                return check_base_url(instance, "Salesforce instance")
        if self.config.base_url is None:
            raise ConfigurationError(
                "Salesforce needs the org's instance URL, e.g. https://acme.my.salesforce.com"
            )
        return self.config.base_url

    def data_path(self, path: str) -> str:
        return f"/services/data/v{self.config.api_version}/{path.lstrip('/')}"

    def _describe_error(self, body: Any) -> tuple[str | None, str | None, str | None]:
        # REST errors come as a list; OAuth errors as {"error", "error_description"}.
        if isinstance(body, list) and body:
            body = body[0]
        return super()._describe_error(body)

    def _error_type(self, status: int, code: str | None) -> type[ConnectorError]:
        if code == _LIMIT_EXCEEDED:
            return RateLimitError
        return {
            401: AuthenticationError,
            403: PermissionDeniedError,
            404: ResourceNotFoundError,
        }.get(status, ConnectorError)

    def _retry_delay(
        self, response: httpx.Response, error: ConnectorError, attempt: int, idempotent: bool
    ) -> float | None:
        # The org's rolling 24-hour allowance, or its limit on long-running requests:
        # neither clears in the time a retry would wait.
        if isinstance(error, RateLimitError):
            return None
        return super()._retry_delay(response, error, attempt, idempotent)
