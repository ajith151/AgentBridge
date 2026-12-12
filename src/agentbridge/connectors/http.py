"""Shared plumbing for connectors that talk to web APIs.

A connector for a new web API subclasses ``HttpClient`` and overrides only what its
API does differently: how its error bodies look, which statuses mean "slow down",
and where its base URL comes from. Retrying with backoff, honouring Retry-After,
refreshing an expired OAuth token once, keeping secrets out of messages and
turning failures into AgentBridge exceptions are shared.

Needs httpx, which each web connector's extra installs, e.g.
``pip install agentbridge[salesforce]``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Any, ClassVar, Protocol, Self, runtime_checkable
from urllib.parse import urlsplit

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
        "web API connectors need httpx; install it with the connector's extra: "
        "pip install agentbridge[salesforce] for Salesforce, "
        "pip install agentbridge[zoho] for Zoho CRM, "
        "pip install agentbridge[vector] for embedding APIs"
    ) from exc

logger = logging.getLogger(__name__)

_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE"})
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def check_base_url(url: str, vendor: str) -> str:
    """Reject URLs that would send credentials in clear text, or that have no host."""
    parts = urlsplit(url)
    if parts.scheme != "https" and parts.hostname not in _LOCAL_HOSTS:
        raise ConfigurationError(
            f"{vendor} URL must use https, got {url!r}: requests carry credentials"
        )
    if not parts.hostname:
        raise ConfigurationError(f"{vendor} URL has no host: {url!r}")
    return url.rstrip("/")


@dataclass(frozen=True)
class HttpConfig:
    """Network settings shared by web API connectors."""

    base_url: str | None = None
    """Where requests go. Some APIs supply it at login instead, e.g. Salesforce's
    instance URL or Zoho's API domain; then it may be left out."""
    timeout: float = 30.0
    """Seconds allowed for each of connecting, sending, reading and getting a connection."""
    max_retries: int = 3
    """Extra attempts after the first one fails."""
    backoff_base: float = 1.0
    """Upper bound in seconds on the first retry's wait; it doubles with each retry."""
    backoff_max: float = 30.0
    rate_limit_wait: float = 10.0
    """Seconds to wait on a rate limit response that doesn't say how long."""
    max_retry_wait: float = 60.0
    """If the API asks for a longer wait than this, fail instead of blocking the sync."""

    def __post_init__(self) -> None:
        if self.base_url is not None:
            object.__setattr__(self, "base_url", check_base_url(self.base_url, "base_url"))
        if self.max_retries < 0:
            raise ConfigurationError("max_retries cannot be negative")
        if self.timeout <= 0:
            raise ConfigurationError("timeout must be positive")


class Auth(Protocol):
    """Supplies the headers that authenticate a request.

    The client asks before every attempt, so implementations that refresh tokens
    can return a new one each time.
    """

    async def headers(self) -> Mapping[str, str]: ...


@runtime_checkable
class RefreshableAuth(Protocol):
    """An ``Auth`` that can get a new token after the API rejects the current one."""

    async def headers(self) -> Mapping[str, str]: ...

    async def refresh(self, rejected: Mapping[str, str]) -> bool:
        """Forget the token in ``rejected`` headers. ``False`` if a new one can't help."""
        ...


@dataclass(frozen=True)
class StaticTokenAuth:
    """Authenticates with a fixed access token.

    Args:
        access_token: The token. Surrounding whitespace is removed.
        scheme: The word before the token in the Authorization header.
    """

    access_token: str
    scheme: str = "Bearer"

    def __post_init__(self) -> None:
        # Tokens copied from a web page or env file often bring stray whitespace.
        object.__setattr__(self, "access_token", self.access_token.strip())
        if not self.access_token:
            raise ConfigurationError("access token is empty")

    def __repr__(self) -> str:
        return f"{type(self).__name__}(scheme={self.scheme!r})"

    async def headers(self) -> Mapping[str, str]:
        return {"Authorization": f"{self.scheme} {self.access_token}"}


@dataclass(frozen=True)
class OAuthToken:
    access_token: str
    expires_at: datetime | None
    """When to stop using it; ``None`` if the server didn't say, so it's used until rejected."""
    response: Mapping[str, Any]
    """Everything the token endpoint returned, e.g. an instance URL."""


class OAuthTokenAuth:
    """Gets access tokens from an OAuth 2.0 token endpoint and renews them.

    A token is fetched before the first request, renewed shortly before it
    expires, and renewed once more if the API rejects it anyway. Works for the
    refresh token and client credentials grants, which only differ in ``form``.

    Args:
        token_url: The token endpoint.
        form: The grant's form fields, e.g. ``grant_type``, ``client_id`` and secrets.
            Never shown in reprs or error messages.
        scheme: The word before the token in the Authorization header.
        vendor: Names the service in error messages.
        transport: Replaces the network layer; tests pass an ``httpx.MockTransport``.
        expiry_margin: How long before expiry to renew.
    """

    def __init__(
        self,
        token_url: str,
        form: Mapping[str, str],
        *,
        scheme: str = "Bearer",
        vendor: str = "OAuth",
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        expiry_margin: timedelta = timedelta(minutes=5),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.token_url = check_base_url(token_url, f"{vendor} token")
        missing = [key for key, value in form.items() if not str(value).strip()]
        if missing:
            raise ConfigurationError(f"{vendor} credentials are empty: {', '.join(missing)}")
        self._form = {key: str(value).strip() for key, value in form.items()}
        self.scheme = scheme
        self.vendor = vendor
        self._expiry_margin = expiry_margin
        self._clock = clock
        self._http = httpx.AsyncClient(
            timeout=timeout, transport=transport, headers={"Accept": "application/json"}
        )
        self._token: OAuthToken | None = None
        self._lock = asyncio.Lock()

    def __repr__(self) -> str:
        return f"{type(self).__name__}(token_url={self.token_url!r})"

    async def headers(self) -> Mapping[str, str]:
        token = await self.token()
        return {"Authorization": f"{self.scheme} {token.access_token}"}

    async def token(self) -> OAuthToken:
        """The current token, fetching a new one if there is none or it's about to expire."""
        async with self._lock:
            if self._token is None or self._expired(self._token):
                self._token = await self._request_token()
            return self._token

    async def refresh(self, rejected: Mapping[str, str]) -> bool:
        async with self._lock:
            current = self._token
            if (
                current is not None
                and rejected.get("Authorization") == f"{self.scheme} {current.access_token}"
            ):
                self._token = None
        return True

    async def close(self) -> None:
        await self._http.aclose()

    def _expired(self, token: OAuthToken) -> bool:
        return token.expires_at is not None and self._clock() >= token.expires_at

    async def _request_token(self) -> OAuthToken:
        where = f"{self.vendor} token request"
        try:
            response = await self._http.post(self.token_url, data=self._form)
        except httpx.TransportError as exc:
            raise _error_from_transport(exc, where, self.vendor) from exc
        body = json_body(response)
        body = body if isinstance(body, dict) else {}
        # Some servers, Zoho's among them, report a failed grant with a 200.
        problem = body.get("error")
        if problem or not response.is_success:
            detail = body.get("error_description") or problem or response.reason_phrase
            error_type = AuthenticationError if response.status_code < 500 else ConnectorError
            raise error_type(
                f"{where} failed with {response.status_code}: {detail}",
                status_code=response.status_code,
            )
        access_token = body.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise AuthenticationError(f"{where} returned no access_token")
        expires_at = None
        expires_in = body.get("expires_in")
        if isinstance(expires_in, int | float | str):
            seconds = non_negative_float(str(expires_in))
            if seconds is not None:
                expires_at = self._clock() + timedelta(seconds=seconds) - self._expiry_margin
        return OAuthToken(access_token=access_token, expires_at=expires_at, response=body)


class HttpClient:
    """Sends requests to one web API and returns their parsed JSON bodies.

    Subclasses set ``vendor`` and override the ``_describe_error``,
    ``_error_type`` and ``_retry_delay`` hooks where their API differs, and
    ``base_url`` when the API's address is only known after logging in.

    Args:
        auth: Supplies the authentication headers. If it is a ``RefreshableAuth``,
            a rejected token is renewed once per request.
        config: Base URL, timeouts and retry settings.
        transport: Replaces the network layer; tests pass an ``httpx.MockTransport``.
        sleep: Replaces the wait between retries, so tests don't really wait.
    """

    vendor: ClassVar[str] = "API"
    """Names the service in error messages."""
    empty_statuses: ClassVar[frozenset[int]] = frozenset({204})
    """Statuses that mean success with nothing to return."""
    transient_statuses: ClassVar[frozenset[int]] = frozenset({500, 502, 503, 504})
    """Failures that may have taken effect, so only retried when repeating is safe."""

    def __init__(
        self,
        auth: Auth,
        *,
        config: HttpConfig | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config or HttpConfig()
        self.auth = auth
        self._sleep = sleep
        self._http = httpx.AsyncClient(
            timeout=self.config.timeout,
            transport=transport,
            headers={"Accept": "application/json"},
        )

    async def base_url(self) -> str:
        """Where requests go. Override when the API's address comes from logging in."""
        if self.config.base_url is None:
            raise ConfigurationError(f"{self.vendor} needs a base_url")
        return self.config.base_url

    async def get(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        return await self.request("GET", path, params=params, headers=headers)

    async def post(
        self,
        path: str,
        *,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        idempotent: bool = False,
    ) -> dict[str, Any]:
        """Send a POST. Pass ``idempotent=True`` for read-only ones such as searches,
        so they are retried after failures that leave the outcome unknown."""
        return await self.request("POST", path, json=json, params=params, idempotent=idempotent)

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        idempotent: bool | None = None,
    ) -> dict[str, Any]:
        """Send a request, retrying where that is safe, and return the JSON body.

        Args:
            path: Path from the base URL.
            idempotent: Whether repeating the request is safe. Defaults by HTTP method.

        Raises:
            ConnectorError: The request failed. Subclasses say how: ``AuthenticationError``,
                ``PermissionDeniedError``, ``ResourceNotFoundError``, ``RateLimitError``
                and ``ConnectorTimeoutError``.
        """
        method = method.upper()
        where = f"{method} {path.split('?', 1)[0]}"
        if idempotent is None:
            idempotent = method in _IDEMPOTENT_METHODS
        refreshed = False

        attempt = 0
        while True:
            url = f"{await self.base_url()}/{path.lstrip('/')}"
            auth_headers = await self.auth.headers()
            delay: float | None
            try:
                response = await self._http.request(
                    method,
                    url,
                    params=params,
                    json=json,
                    headers={**(headers or {}), **auth_headers},
                )
            except httpx.TransportError as exc:
                error = _error_from_transport(exc, where, self.vendor)
                delay = self._backoff(attempt) if idempotent else None
            else:
                if response.status_code in self.empty_statuses:
                    return {}
                if response.is_success:
                    return self._parse_body(response, where)
                error = self._error_from_response(response, where)
                if (
                    isinstance(error, AuthenticationError)
                    and not refreshed
                    and isinstance(self.auth, RefreshableAuth)
                    and await self.auth.refresh(auth_headers)
                ):
                    # The token expired or was revoked; a new one doesn't count as a retry.
                    refreshed = True
                    logger.info("%s; retrying with a new token", error)
                    continue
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
        closer = getattr(self.auth, "close", None)
        if closer is not None:
            await closer()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    # Hooks for subclasses

    def _describe_error(self, body: Any) -> tuple[str | None, str | None, str | None]:
        """The ``(code, message, correlation_id)`` in an error body; any may be ``None``."""
        if not isinstance(body, dict):
            return None, None, None
        code = body.get("code") or body.get("errorCode") or body.get("error")
        message = body.get("message") or body.get("error_description")
        return _text(code), _text(message), None

    def _error_type(self, status: int, code: str | None) -> type[ConnectorError]:
        """The exception type for a failed response."""
        return {
            401: AuthenticationError,
            403: PermissionDeniedError,
            404: ResourceNotFoundError,
            429: RateLimitError,
        }.get(status, ConnectorError)

    def _retry_delay(
        self, response: httpx.Response, error: ConnectorError, attempt: int, idempotent: bool
    ) -> float | None:
        """Seconds to wait before retrying this response, or ``None`` not to retry it."""
        if isinstance(error, RateLimitError):
            return self.config.rate_limit_wait if error.retry_after is None else error.retry_after
        if response.status_code in self.transient_statuses and idempotent:
            return self._backoff(attempt) if error.retry_after is None else error.retry_after
        return None

    # Shared helpers

    def _backoff(self, attempt: int) -> float:
        """Exponential backoff with jitter, so concurrent syncs don't retry in lockstep."""
        ceiling = min(self.config.backoff_max, self.config.backoff_base * 2**attempt)
        return random.uniform(ceiling / 2, ceiling)

    def _parse_body(self, response: httpx.Response, where: str) -> dict[str, Any]:
        if not response.content:
            return {}
        body = json_body(response)
        if not isinstance(body, dict):
            raise ConnectorError(
                f"{self.vendor} {where} returned {response.status_code} without a JSON object",
                status_code=response.status_code,
            )
        return body

    def _error_from_response(self, response: httpx.Response, where: str) -> ConnectorError:
        # Gateways return HTML rather than the API's JSON, so every part is optional.
        status = response.status_code
        code, message, correlation_id = self._describe_error(json_body(response))
        text = f"{self.vendor} {where} returned {status}"
        if code:
            text += f" {code}"
        text += f": {message or response.reason_phrase}"
        if correlation_id:
            text += f" (correlation id {correlation_id})"
        return self._error_type(status, code)(
            text,
            status_code=status,
            correlation_id=correlation_id,
            retry_after=retry_after(response),
        )


def json_body(response: httpx.Response) -> Any:
    """The response's JSON, or ``None`` if it isn't JSON."""
    try:
        return response.json()
    except ValueError:
        return None


def retry_after(response: httpx.Response) -> float | None:
    """The Retry-After header in seconds. It can be a number of seconds or an HTTP date."""
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    seconds = non_negative_float(value)
    if seconds is not None:
        return seconds
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def non_negative_float(value: str) -> float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _error_from_transport(exc: httpx.TransportError, where: str, vendor: str) -> ConnectorError:
    error: ConnectorError
    if isinstance(exc, httpx.TimeoutException):
        error = ConnectorTimeoutError(f"{vendor} {where} timed out ({type(exc).__name__})")
    else:
        error = ConnectorError(f"{vendor} {where} failed: {type(exc).__name__}: {exc}")
    error.__cause__ = exc
    return error
