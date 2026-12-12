"""Salesforce support. Needs the optional dependency: pip install agentbridge[salesforce]."""

from agentbridge.connectors.salesforce.auth import (
    LOGIN_URL,
    client_credentials_auth,
    refresh_token_auth,
)
from agentbridge.connectors.salesforce.client import SalesforceClient, SalesforceConfig
from agentbridge.connectors.salesforce.connector import SalesforceConnector
from agentbridge.connectors.salesforce.mapper import SalesforceMapper
from agentbridge.connectors.salesforce.resources import SalesforceResources

__all__ = [
    "LOGIN_URL",
    "SalesforceClient",
    "SalesforceConfig",
    "SalesforceConnector",
    "SalesforceMapper",
    "SalesforceResources",
    "client_credentials_auth",
    "refresh_token_auth",
]
