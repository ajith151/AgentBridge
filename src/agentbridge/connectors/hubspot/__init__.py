"""HubSpot support. Needs the optional dependency: pip install agentbridge[hubspot]."""

from agentbridge.connectors.hubspot.auth import AccessTokenAuth, HubSpotAuth
from agentbridge.connectors.hubspot.client import HubSpotClient, HubSpotConfig
from agentbridge.connectors.hubspot.connector import HubSpotConnector
from agentbridge.connectors.hubspot.mapper import HubSpotMapper
from agentbridge.connectors.hubspot.resources import HubSpotResources

__all__ = [
    "AccessTokenAuth",
    "HubSpotAuth",
    "HubSpotClient",
    "HubSpotConfig",
    "HubSpotConnector",
    "HubSpotMapper",
    "HubSpotResources",
]
