"""Connects one Salesforce org to AgentBridge."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from agentbridge.connectors.base import BaseConnector
from agentbridge.connectors.http import Auth, StaticTokenAuth
from agentbridge.connectors.registry import register_connector
from agentbridge.connectors.salesforce.auth import (
    LOGIN_URL,
    client_credentials_auth,
    refresh_token_auth,
)
from agentbridge.connectors.salesforce.client import SalesforceClient, SalesforceConfig
from agentbridge.connectors.salesforce.mapper import SalesforceMapper
from agentbridge.connectors.salesforce.resources import SOBJECTS, SalesforceResources, SObject
from agentbridge.core.exceptions import ConfigurationError
from agentbridge.normalization.mapper import Mapper
from agentbridge.normalization.models import EntityType

_ENTITY_SOBJECTS: dict[str, tuple[str, ...]] = {
    EntityType.COMPANY: ("Account",),
    EntityType.CONTACT: ("Contact", "Lead"),
    EntityType.DEAL: ("Opportunity",),
    EntityType.ACTIVITY: ("Task", "Event"),
}


@register_connector
class SalesforceConnector(BaseConnector):
    """Syncs accounts, contacts, leads, opportunities, tasks and events from one org.

    They become companies, contacts (leads too, with ``lifecycle_stage="lead"``),
    deals and activities. Data flows from ``SalesforceClient`` through
    ``SalesforceResources``, which returns raw records, to ``SalesforceMapper``.

    Log in one of three ways::

        # An access token you already have
        SalesforceConnector(instance_url="https://acme.my.salesforce.com", access_token="...")

        # A connected app's refresh token (instance URL comes from the login)
        SalesforceConnector(client_id="...", client_secret="...", refresh_token="...")

        # A connected app's client credentials flow (needs the My Domain URL)
        SalesforceConnector(
            instance_url="https://acme.my.salesforce.com", client_id="...", client_secret="..."
        )

    Args:
        instance_url: The org's URL. Needed with ``access_token`` and for the client
            credentials flow.
        access_token: A ready access token.
        client_id: The connected app's consumer key.
        client_secret: The connected app's consumer secret.
        refresh_token: Selects the refresh token flow.
        login_url: Where the refresh token flow logs in: ``https://test.salesforce.com``
            for sandboxes, or the org's My Domain URL.
        client: A ready-made client, instead of credentials. The caller closes it.
        config: Client settings, such as ``api_version``, when passing credentials.
        entity_types: What to sync. Defaults to everything.
        include_leads: Whether ``contact`` includes leads as well as contacts.
        extra_fields: More fields to read per object, such as custom fields:
            ``{"Account": ["Tier__c"]}``. They become custom fields.
        sync_overlap: How far before the last sync to look for changes. A record saved
            by a long transaction can carry a time slightly before it became visible.
    """

    source = "salesforce"
    entity_types: tuple[str, ...] = (
        EntityType.COMPANY,
        EntityType.CONTACT,
        EntityType.DEAL,
        EntityType.ACTIVITY,
    )

    def __init__(
        self,
        *,
        instance_url: str | None = None,
        access_token: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        refresh_token: str | None = None,
        login_url: str = LOGIN_URL,
        client: SalesforceClient | None = None,
        config: SalesforceConfig | None = None,
        entity_types: Iterable[str] | None = None,
        include_leads: bool = True,
        extra_fields: Mapping[str, Iterable[str]] | None = None,
        sync_overlap: timedelta = timedelta(minutes=5),
        name: str | None = None,
        mapper: Mapper | None = None,
    ) -> None:
        super().__init__(name=name, mapper=mapper)
        credentials = (instance_url, access_token, client_id, client_secret, refresh_token)
        if client is not None:
            if any(value is not None for value in credentials) or config is not None:
                raise ConfigurationError("pass either client or credentials, not both")
            self._owns_client = False
            self._client = client
        else:
            if config is not None and config.base_url and instance_url:
                raise ConfigurationError("pass instance_url or config.base_url, not both")
            if instance_url is not None:
                config = replace(config or SalesforceConfig(), base_url=instance_url)
            auth = _auth(
                instance_url=instance_url or (config.base_url if config else None),
                access_token=access_token,
                client_id=client_id,
                client_secret=client_secret,
                refresh_token=refresh_token,
                login_url=login_url,
            )
            self._owns_client = True
            self._client = SalesforceClient(auth, config=config)
        self._resources = SalesforceResources(self._client, extra_fields=extra_fields)
        self._sync_overlap = sync_overlap
        self._include_leads = include_leads

        if entity_types is not None:
            self.entity_types = tuple(entity_types)
            for entity_type in self.entity_types:
                self._sobjects(entity_type)
        if not self.entity_types:
            raise ConfigurationError("entity_types cannot be empty")

    def default_mapper(self) -> Mapper:
        return SalesforceMapper()

    async def authenticate(self) -> None:
        await self._resources.check_access(self._sobjects(self.entity_types[0])[0])

    async def fetch(
        self, entity_type: str, *, since: datetime | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        changed_since = None if since is None else since - self._sync_overlap
        for sobject in self._sobjects(entity_type):
            async for raw in self._resources.records(sobject, changed_since=changed_since):
                yield raw

    async def fetch_one(self, entity_type: str, source_id: str) -> dict[str, Any] | None:
        sobjects = self._sobjects(entity_type)
        for sobject in sobjects:
            if source_id.startswith(sobject.key_prefix):
                return await self._resources.record(sobject, source_id)
        expected = " or ".join(f"'{s.key_prefix}…' ({s.name})" for s in sobjects)
        raise ConfigurationError(f"{entity_type} ids start with {expected}, got {source_id!r}")

    async def close(self) -> None:
        if self._owns_client:
            await self._client.close()

    def _sobjects(self, entity_type: str) -> tuple[SObject, ...]:
        names = _ENTITY_SOBJECTS.get(entity_type)
        if names is None:
            raise ConfigurationError(f"Salesforce has no entity type {entity_type!r}")
        if not self._include_leads:
            names = tuple(name for name in names if name != "Lead")
        return tuple(SOBJECTS[name] for name in names)


def _auth(
    *,
    instance_url: str | None,
    access_token: str | None,
    client_id: str | None,
    client_secret: str | None,
    refresh_token: str | None,
    login_url: str,
) -> Auth:
    if access_token is not None:
        if any(v is not None for v in (client_id, client_secret, refresh_token)):
            raise ConfigurationError("pass access_token or OAuth app credentials, not both")
        if instance_url is None:
            raise ConfigurationError("access_token needs instance_url")
        return StaticTokenAuth(access_token)
    if client_id is None or client_secret is None:
        raise ConfigurationError(
            "pass access_token and instance_url, or client_id and client_secret "
            "(with refresh_token, or with instance_url for the client credentials flow)"
        )
    if refresh_token is not None:
        return refresh_token_auth(
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            login_url=login_url,
        )
    if instance_url is None:
        raise ConfigurationError(
            "the client credentials flow needs instance_url, the org's My Domain URL"
        )
    return client_credentials_auth(
        client_id=client_id, client_secret=client_secret, my_domain_url=instance_url
    )
