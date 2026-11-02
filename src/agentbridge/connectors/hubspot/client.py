"""Low-level HTTP client for the HubSpot API.

Handles what every HubSpot request needs: building the versioned URL,
authenticating, waiting out rate limits, retrying transient failures, and turning
failures into AgentBridge exceptions. It knows nothing about companies, contacts
or pagination; those belong to the connector built on top of it.

Retry behaviour follows HubSpot's error handling and usage guidelines:
https://developers.hubspot.com/docs/api-reference/error-handling
https://developers.hubspot.com/docs/developer-tooling/platform/usage-guidelines
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlsplit

from agentbridge.connectors.hubspot.auth import HubSpotAuth
from agentbridge.core.exceptions import (
    AuthenticationError,
    ConfigurationError,
    ConnectorError,
    ConnectorTimeoutError,
    PermissionDeniedError,
    RateLimitError,
    ResourceNotFoundError,
)

try:
    import httpx
except ModuleNotFoundError as exc:
    raise ModuleNotFoundError(
        "the HubSpot connector needs httpx; install it with: pip install agentbridge[hubspot]"
    ) from exc

logger = logging.getLogger(__name__)

_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE"})

# The request may or may not have taken effect, so these are only retried when
# repeating it is safe. 429, 423 and 477 mean it was refused, so they always are.
_TRANSIENT_STATUSES = frozenset({500, 502, 503, 504, 521, 523, 524})

_LOCKED_STATUS = 423
_RATE_LIMITED_STATUS = 429
_MIGRATING_STATUS = 477

_LOCKED_MIN_WAIT = 2.0  # HubSpot asks for at least 2 seconds between requests on a 423.
_DAILY_POLICY = "DAILY"  # Resets at midnight in the account's time zone, so waiting is pointless.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True)
class HubSpotConfig:
    base_url: str = "https://api.hubapi.com"
    api_version: str = "2026-09"
    """Replaces ``{version}`` in request paths."""
    timeout: float = 30.0
    """Seconds allowed for each of connecting, sending, reading and getting a connection."""
    max_retries: int = 3
    """Extra attempts after the first one fails."""
    backoff_base: float = 1.0
    """Upper bound in seconds on the first retry's wait; it doubles with each retry."""
    backoff_max: float = 30.0
    rate_limit_wait: float = 10.0
    """Seconds to wait on a 429 that doesn't say how long. HubSpot's search responses carry
    no rate limit headers, and its general burst limit is measured over 10 seconds."""
    max_retry_wait: float = 60.0
    """If HubSpot asks for a longer wait than this, fail instead of blocking the sync."""

    def __post_init__(self) -> None:
        url = urlsplit(self.base_url)
        if url.scheme != "https" and url.hostname not in _LOCAL_HOSTS:
            raise ConfigurationError(
                f"HubSpot base_url must use https, got {self.base_url!r}: "
                "requests carry the access token"
            )
        if not url.hostname:
            raise ConfigurationError(f"HubSpot base_url has no host: {self.base_url!r}")
        if self.max_retries < 0:
            raise ConfigurationError("HubSpot max_retries cannot be negative")
        if self.timeout <= 0:
            raise ConfigurationError("HubSpot timeout must be positive")


class HubSpotClient:
    """Sends requests to HubSpot and returns their parsed JSON bodies.

    Paths may contain ``{version}``, because its position differs between
    HubSpot's APIs::

        async with HubSpotClient(AccessTokenAuth(token)) as client:
            page = await client.get("/crm/objects/{version}/contacts", params={"limit": 100})

    Args:
        auth: Supplies the authentication headers.
        config: Base URL, version, timeouts and retry settings.
        transport: Replaces the network layer; tests pass an ``httpx.MockTransport``.
        sleep: Replaces the wait between retries, so tests don't really wait.
    """

    def __init__(
        self,
        auth: HubSpotAuth,
        *,
        config: HubSpotConfig | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config or HubSpotConfig()
        self._auth = auth
        self._sleep = sleep
        self._http = httpx.AsyncClient(
            timeout=self.config.timeout,
            transport=transport,
            headers={"Accept": "application/json"},
        )

    async def get(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        api_version: str | None = None,
    ) -> dict[str, Any]:
        return await self.request("GET", path, params=params, api_version=api_version)

    async def post(
        self,
        path: str,
        *,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        api_version: str | None = None,
        idempotent: bool = False,
    ) -> dict[str, Any]:
        """Send a POST. Pass ``idempotent=True`` for read-only ones such as CRM search,
        so they are retried after failures that leave the outcome unknown."""
        return await self.request(
            "POST", path, json=json, params=params, api_version=api_version, idempotent=idempotent
        )

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        api_version: str | None = None,
        idempotent: bool | None = None,
    ) -> dict[str, Any]:
        """Send a request, retrying where that is safe, and return the JSON body.

        Args:
            path: Path from the base URL; ``{version}`` is replaced with the API version.
            api_version: Overrides the configured version for this request.
            idempotent: Whether repeating the request is safe. Defaults by HTTP method.

        Raises:
            ConnectorError: The request failed. Subclasses say how: ``AuthenticationError``,
                ``PermissionDeniedError``, ``ResourceNotFoundError``, ``RateLimitError``
                and ``ConnectorTimeoutError``.
        """
        method = method.upper()
        path = path.replace("{version}", api_version or self.config.api_version)
        url = f"{self.config.base_url.rstrip('/')}/{path.lstrip('/')}"
        where = f"{method} {path}"
        if idempotent is None:
            idempotent = method in _IDEMPOTENT_METHODS

        attempt = 0
        while True:
            delay: float | None
            try:
                response = await self._http.request(
                    method, url, params=params, json=json, headers=await self._auth.headers()
                )
            except httpx.TransportError as exc:
                error = _error_from_transport(exc, where)
                delay = self._backoff(attempt) if idempotent else None
            else:
                if response.is_success:
                    return _parse_body(response, where)
                error = _error_from_response(response, where)
                delay = self._retry_delay(response, error, attempt, idempotent)

            if (
                delay is None
                or delay > self.config.max_retry_wait
                or attempt >= self.config.max_retries
            ):
                raise error
            attempt += 1
            logger.info(
                "%s; retry %d of %d in %.1fs", error, attempt, self.config.max_retries, delay
            )
            await self._sleep(delay)

    async def close(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    def _retry_delay(
        self, response: httpx.Response, error: ConnectorError, attempt: int, idempotent: bool
    ) -> float | None:
        """Seconds to wait before retrying this response, or ``None`` not to retry it."""
        status = response.status_code
        if status == _RATE_LIMITED_STATUS:
            if _policy_name(response) == _DAILY_POLICY:
                return None
            return self.config.rate_limit_wait if error.retry_after is None else error.retry_after
        if status == _MIGRATING_STATUS:
            return error.retry_after
        if status == _LOCKED_STATUS:
            return max(_LOCKED_MIN_WAIT, self._backoff(attempt))
        if status in _TRANSIENT_STATUSES and idempotent:
            return self._backoff(attempt) if error.retry_after is None else error.retry_after
        return None

    def _backoff(self, attempt: int) -> float:
        """Exponential backoff with jitter, so concurrent syncs don't retry in lockstep."""
        ceiling = min(self.config.backoff_max, self.config.backoff_base * 2**attempt)
        return random.uniform(ceiling / 2, ceiling)


def _parse_body(response: httpx.Response, where: str) -> dict[str, Any]:
    if not response.content:
        return {}
    body = _json_object(response)
    if body is None:
        raise ConnectorError(
            f"HubSpot {where} returned {response.status_code} without a JSON object",
            status_code=response.status_code,
        )
    return body


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _policy_name(response: httpx.Response) -> str | None:
    policy = (_json_object(response) or {}).get("policyName")
    return policy if isinstance(policy, str) else None


def _error_from_response(response: httpx.Response, where: str) -> ConnectorError:
    # Every field is optional, and gateways return HTML rather than HubSpot's JSON.
    body = _json_object(response) or {}
    status = response.status_code
    correlation_id = body.get("correlationId")
    correlation_id = correlation_id if isinstance(correlation_id, str) else None

    error_type: type[ConnectorError] = ConnectorError
    if status == 401:
        error_type = AuthenticationError
    elif status == 403:
        error_type = PermissionDeniedError
    elif status == 404:
        error_type = ResourceNotFoundError
    elif status == _RATE_LIMITED_STATUS:
        error_type = RateLimitError

    retry_after = _retry_after(response)
    if status == _RATE_LIMITED_STATUS and retry_after is None:
        if _policy_name(response) != _DAILY_POLICY:
            retry_after = _rate_limit_interval(response)

    message = f"HubSpot {where} returned {status}: {body.get('message') or response.reason_phrase}"
    if correlation_id:
        message += f" (correlation id {correlation_id})"
    return error_type(
        message, status_code=status, correlation_id=correlation_id, retry_after=retry_after
    )


def _error_from_transport(exc: httpx.TransportError, where: str) -> ConnectorError:
    error: ConnectorError
    if isinstance(exc, httpx.TimeoutException):
        error = ConnectorTimeoutError(f"HubSpot {where} timed out ({type(exc).__name__})")
    else:
        error = ConnectorError(f"HubSpot {where} failed: {type(exc).__name__}: {exc}")
    error.__cause__ = exc
    return error


def _retry_after(response: httpx.Response) -> float | None:
    """The Retry-After header in seconds. It can be a number of seconds or an HTTP date."""
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    seconds = _non_negative_float(value)
    if seconds is not None:
        return seconds
    try:
        when = parsedate_to_datetime(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _rate_limit_interval(response: httpx.Response) -> float | None:
    """The length of the rate limit window in seconds, if HubSpot reported it."""
    milliseconds = _non_negative_float(
        response.headers.get("X-HubSpot-RateLimit-Interval-Milliseconds", "")
    )
    return None if milliseconds is None else milliseconds / 1000


def _non_negative_float(value: str) -> float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None
