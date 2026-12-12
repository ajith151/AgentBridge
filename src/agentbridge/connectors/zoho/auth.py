"""How the Zoho CRM client proves who it is.

Zoho runs separate data centres, and an account only exists in one: its login
server and API domain both depend on it. Access tokens last an hour, so the
usual setup is a self client's refresh token, from which ``refresh_token_auth``
gets access tokens as needed. The token response names the API domain to use.

https://www.zoho.com/crm/developer/docs/api/v8/multi-dc.html
https://www.zoho.com/crm/developer/docs/api/v8/refresh.html
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentbridge.connectors.http import OAuthTokenAuth, StaticTokenAuth
from agentbridge.core.exceptions import ConfigurationError

if TYPE_CHECKING:
    import httpx

AUTH_SCHEME = "Zoho-oauthtoken"
"""Zoho's word for the token in the Authorization header, instead of Bearer."""

DATA_CENTERS: dict[str, tuple[str, str]] = {
    # Data centre: (accounts server, API domain)
    "com": ("https://accounts.zoho.com", "https://www.zohoapis.com"),
    "eu": ("https://accounts.zoho.eu", "https://www.zohoapis.eu"),
    "in": ("https://accounts.zoho.in", "https://www.zohoapis.in"),
    "com.au": ("https://accounts.zoho.com.au", "https://www.zohoapis.com.au"),
    "jp": ("https://accounts.zoho.jp", "https://www.zohoapis.jp"),
    "ca": ("https://accounts.zohocloud.ca", "https://www.zohoapis.ca"),
    "sa": ("https://accounts.zoho.sa", "https://www.zohoapis.sa"),
    "uk": ("https://accounts.zoho.uk", "https://www.zohoapis.uk"),
    "com.cn": ("https://accounts.zoho.com.cn", "https://www.zohoapis.com.cn"),
}

__all__ = ["AUTH_SCHEME", "DATA_CENTERS", "api_domain", "refresh_token_auth", "static_token_auth"]


def refresh_token_auth(
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    data_center: str = "com",
    transport: httpx.AsyncBaseTransport | None = None,
) -> OAuthTokenAuth:
    """Exchange a refresh token for access tokens, renewing them before they expire."""
    accounts, _ = _data_center(data_center)
    return OAuthTokenAuth(
        f"{accounts}/oauth/v2/token",
        {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
        },
        scheme=AUTH_SCHEME,
        vendor="Zoho",
        transport=transport,
    )


def static_token_auth(access_token: str) -> StaticTokenAuth:
    """Authenticate with an access token you already have. It stops working after an hour."""
    return StaticTokenAuth(access_token, scheme=AUTH_SCHEME)


def api_domain(data_center: str) -> str:
    """The API domain of a data centre, e.g. ``https://www.zohoapis.in`` for ``in``."""
    return _data_center(data_center)[1]


def _data_center(name: str) -> tuple[str, str]:
    try:
        return DATA_CENTERS[name]
    except KeyError:
        raise ConfigurationError(
            f"unknown Zoho data centre {name!r}; use one of {', '.join(DATA_CENTERS)}"
        ) from None
