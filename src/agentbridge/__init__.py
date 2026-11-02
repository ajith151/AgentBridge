"""AgentBridge: connect enterprise data sources to AI agents."""

from agentbridge.core import (
    AgentBridge,
    AgentBridgeError,
    AuthenticationError,
    ConfigurationError,
    ConnectorError,
    ConnectorNotFoundError,
    ConnectorTimeoutError,
    MappingError,
    PermissionDeniedError,
    RateLimitError,
    ResourceNotFoundError,
    SyncError,
)
from agentbridge.ingestion import SyncReport
from agentbridge.normalization import EntityType, Record
from agentbridge.security import Principal

__version__ = "0.1.0.dev0"

__all__ = [
    "AgentBridge",
    "AgentBridgeError",
    "AuthenticationError",
    "ConfigurationError",
    "ConnectorError",
    "ConnectorNotFoundError",
    "ConnectorTimeoutError",
    "EntityType",
    "MappingError",
    "PermissionDeniedError",
    "Principal",
    "RateLimitError",
    "Record",
    "ResourceNotFoundError",
    "SyncError",
    "SyncReport",
    "__version__",
]
