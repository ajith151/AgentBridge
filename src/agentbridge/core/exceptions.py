"""Exceptions raised by AgentBridge. All derive from AgentBridgeError."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentbridge.ingestion.synchronizer import SyncReport


class AgentBridgeError(Exception):
    """Base class for all AgentBridge errors."""


class ConfigurationError(AgentBridgeError):
    """AgentBridge or a connector was set up incorrectly."""


class ConnectorNotFoundError(AgentBridgeError):
    """No connector is registered under the requested name."""


class ConnectorError(AgentBridgeError):
    """A connector failed to talk to its source system."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        correlation_id: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        """HTTP status the source returned, if the failure was an HTTP response."""
        self.correlation_id = correlation_id
        """The source's id for this request, for quoting to its support team."""
        self.retry_after = retry_after
        """Seconds the source asked us to wait before trying again, if it said."""


class AuthenticationError(ConnectorError):
    """The source system rejected the connector's credentials."""


class PermissionDeniedError(ConnectorError):
    """The credentials are valid but lack permission for this request."""


class ResourceNotFoundError(ConnectorError):
    """The requested record or endpoint does not exist in the source system."""


class RateLimitError(ConnectorError):
    """The source system is throttling requests."""


class ConnectorTimeoutError(ConnectorError):
    """The source system did not respond in time."""


class MappingError(AgentBridgeError):
    """A source record could not be converted to the Agent Data Model."""


class SyncError(AgentBridgeError):
    """One or more connectors failed during a sync. ``report`` has the details."""

    def __init__(self, message: str, report: SyncReport) -> None:
        super().__init__(message)
        self.report = report
