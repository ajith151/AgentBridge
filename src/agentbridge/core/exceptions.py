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


class AuthenticationError(ConnectorError):
    """The source system rejected the connector's credentials."""


class RateLimitError(ConnectorError):
    """The source system is throttling requests."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        """Seconds the source asked us to wait, if it said."""


class MappingError(AgentBridgeError):
    """A source record could not be converted to the Agent Data Model."""


class SyncError(AgentBridgeError):
    """One or more connectors failed during a sync. ``report`` has the details."""

    def __init__(self, message: str, report: SyncReport) -> None:
        super().__init__(message)
        self.report = report
