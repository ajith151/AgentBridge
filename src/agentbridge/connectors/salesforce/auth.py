"""How the Salesforce client proves who it is.

Three ways are supported, all through a connected app (or external client app):

- A ready access token, with the org's instance URL: ``StaticTokenAuth``.
- The refresh token flow, for an app a user has authorised: ``refresh_token_auth``.
- The client credentials flow, for server-to-server access: ``client_credentials_auth``.

The token endpoint's answer includes the org's instance URL, which the client
then sends its requests to.

https://help.salesforce.com/s/articleView?id=xcloud.remoteaccess_oauth_refresh_token_flow.htm
https://help.salesforce.com/s/articleView?id=xcloud.remoteaccess_oauth_client_credentials_flow.htm
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentbridge.connectors.http import OAuthTokenAuth, StaticTokenAuth, check_base_url

if TYPE_CHECKING:
    import httpx

LOGIN_URL = "https://login.salesforce.com"
"""Production orgs. Sandboxes use https://test.salesforce.com, or the org's My Domain URL."""

__all__ = ["LOGIN_URL", "StaticTokenAuth", "client_credentials_auth", "refresh_token_auth"]


def refresh_token_auth(
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    login_url: str = LOGIN_URL,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OAuthTokenAuth:
    """Exchange a refresh token for access tokens, renewing them when they're rejected."""
    return OAuthTokenAuth(
        _token_url(login_url),
        {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
        },
        vendor="Salesforce",
        transport=transport,
    )


def client_credentials_auth(
    *,
    client_id: str,
    client_secret: str,
    my_domain_url: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OAuthTokenAuth:
    """Log in as the connected app's run-as user. Needs the org's My Domain URL,
    e.g. ``https://acme.my.salesforce.com``; login.salesforce.com refuses this flow."""
    return OAuthTokenAuth(
        _token_url(my_domain_url),
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        },
        vendor="Salesforce",
        transport=transport,
    )


def _token_url(base: str) -> str:
    return f"{check_base_url(base, 'Salesforce login')}/services/oauth2/token"
