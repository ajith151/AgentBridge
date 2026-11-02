"""HubSpot support. Needs the optional dependency: pip install agentbridge[hubspot]."""

from agentbridge.connectors.hubspot.auth import AccessTokenAuth, HubSpotAuth
from agentbridge.connectors.hubspot.client import HubSpotClient, HubSpotConfig

__all__ = ["AccessTokenAuth", "HubSpotAuth", "HubSpotClient", "HubSpotConfig"]
