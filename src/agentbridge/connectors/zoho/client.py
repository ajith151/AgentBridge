"""Low-level HTTP client for the Zoho CRM API.

Adds what is particular to Zoho on top of the shared ``HttpClient``: the API
domain that comes from logging in, versioned paths, Zoho's error bodies
(``{"code", "message", "status"}``, sometimes inside a ``data`` list), and the
empty 204 and 304 answers Zoho gives when there's nothing to return.

https://www.zoho.com/crm/developer/docs/api/v8/status-codes.html
https://www.zoho.com/crm/developer/docs/api/v8/api-limits.html
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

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

_API_VERSION = re.compile(r"v\d+")
# A 401 that a new token can't fix: the token lacks the scope for this request.
_SCOPE_MISMATCH = "OAUTH_SCOPE_MISMATCH"


@dataclass(frozen=True)
class ZohoConfig(HttpConfig):
    """Settings for ``ZohoClient``.

    ``base_url`` is the API domain, e.g. ``https://www.zohoapis.in``. It can be left
    out when logging in with a refresh token, which supplies it.
    """

    api_version: str = "v8"

    def __post_init__(self) -> None:
        super().__post_init__()
        if not _API_VERSION.fullmatch(self.api_version):
            raise ConfigurationError(f"Zoho api_version looks like 'v8', got {self.api_version!r}")


class ZohoClient(HttpClient):
    """Sends requests to one Zoho CRM organisation.

    ``crm_path`` builds paths under the versioned CRM API::

        async with ZohoClient(auth, config=ZohoConfig()) as client:
            page = await client.get(client.crm_path("Accounts"), params={"fields": "Account_Name"})
    """

    vendor = "Zoho CRM"
    # 204: nothing matches. 304: nothing changed since If-Modified-Since.
    empty_statuses = frozenset({204, 304})
    config: ZohoConfig

    def __init__(self, auth: Auth, *, config: ZohoConfig | None = None, **options: Any) -> None:
        super().__init__(auth, config=config or ZohoConfig(), **options)

    async def base_url(self) -> str:
        if isinstance(self.auth, OAuthTokenAuth):
            domain = (await self.auth.token()).response.get("api_domain")
            if isinstance(domain, str) and domain:
                return check_base_url(domain, "Zoho API domain")
        if self.config.base_url is None:
            raise ConfigurationError(
                "Zoho CRM needs the API domain of the account's data centre, "
                "e.g. https://www.zohoapis.com"
            )
        return self.config.base_url

    def crm_path(self, path: str) -> str:
        return f"/crm/{self.config.api_version}/{path.lstrip('/')}"

    def _describe_error(self, body: Any) -> tuple[str | None, str | None, str | None]:
        if isinstance(body, dict) and isinstance(body.get("data"), list) and body["data"]:
            body = body["data"][0]
        return super()._describe_error(body)

    def _error_type(self, status: int, code: str | None) -> type[ConnectorError]:
        if code == _SCOPE_MISMATCH:
            return PermissionDeniedError
        return {
            401: AuthenticationError,
            403: PermissionDeniedError,
            404: ResourceNotFoundError,
            429: RateLimitError,
        }.get(status, ConnectorError)
