"""How the HubSpot client proves who it is."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from agentbridge.core.exceptions import ConfigurationError


class HubSpotAuth(Protocol):
    """Supplies the headers that authenticate a request.

    The client asks before every attempt, so an implementation that refreshes
    tokens (such as a future OAuth one) can return a new token on each call.
    """

    async def headers(self) -> Mapping[str, str]: ...


@dataclass(frozen=True)
class AccessTokenAuth:
    """Authenticates with a fixed access token, such as a private app token."""

    access_token: str = field(repr=False)

    def __post_init__(self) -> None:
        # Tokens copied from a web page or env file often bring stray whitespace.
        object.__setattr__(self, "access_token", self.access_token.strip())
        if not self.access_token:
            raise ConfigurationError("HubSpot access token is empty")

    async def headers(self) -> Mapping[str, str]:
        return {"Authorization": f"Bearer {self.access_token}"}
