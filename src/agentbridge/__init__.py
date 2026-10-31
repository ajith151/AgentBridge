"""AgentBridge: connect enterprise data sources to AI agents."""

from agentbridge.core import (
    AgentBridge,
    AgentBridgeError,
    AuthenticationError,
    ConfigurationError,
    ConnectorError,
    ConnectorNotFoundError,
    MappingError,
    RateLimitError,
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
    "EntityType",
    "MappingError",
    "Principal",
    "RateLimitError",
    "Record",
    "SyncError",
    "SyncReport",
    "__version__",
]
