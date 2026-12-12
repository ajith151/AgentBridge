"""Zoho CRM support. Needs the optional dependency: pip install agentbridge[zoho]."""

from agentbridge.connectors.zoho.auth import (
    DATA_CENTERS,
    api_domain,
    refresh_token_auth,
    static_token_auth,
)
from agentbridge.connectors.zoho.client import ZohoClient, ZohoConfig
from agentbridge.connectors.zoho.connector import ZohoCRMConnector
from agentbridge.connectors.zoho.mapper import ZohoMapper
from agentbridge.connectors.zoho.resources import ZohoResources

__all__ = [
    "DATA_CENTERS",
    "ZohoCRMConnector",
    "ZohoClient",
    "ZohoConfig",
    "ZohoMapper",
    "ZohoResources",
    "api_domain",
    "refresh_token_auth",
    "static_token_auth",
]
