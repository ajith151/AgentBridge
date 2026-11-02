"""Connects one HubSpot account to AgentBridge."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from agentbridge.connectors.base import BaseConnector
from agentbridge.connectors.hubspot.auth import AccessTokenAuth
from agentbridge.connectors.hubspot.client import HubSpotClient, HubSpotConfig
from agentbridge.connectors.hubspot.mapper import HubSpotMapper
from agentbridge.connectors.hubspot.resources import OBJECT_TYPES, HubSpotResources, ObjectType
from agentbridge.connectors.registry import register_connector
from agentbridge.core.exceptions import ConfigurationError
from agentbridge.normalization.mapper import Mapper
from agentbridge.normalization.models import EntityType

_ENTITY_OBJECT_TYPES: dict[str, tuple[str, ...]] = {
    EntityType.COMPANY: ("companies",),
    EntityType.CONTACT: ("contacts",),
    EntityType.DEAL: ("deals",),
    EntityType.ACTIVITY: ("calls", "emails", "meetings", "notes", "tasks"),
}


@register_connector
class HubSpotConnector(BaseConnector):
    """Syncs companies, contacts, deals and activities from one HubSpot account.

    Data flows from ``HubSpotClient`` through ``HubSpotResources``, which returns raw
    records, to ``HubSpotMapper``, which translates them.

    Args:
        access_token: A HubSpot access token, such as a private app token.
        client: A ready-made client, instead of ``access_token``. The caller closes it.
        config: Client settings, when passing ``access_token``.
        entity_types: What to sync. Defaults to everything; narrow it if the token lacks
            the scopes for some types, or to keep activities such as email text out.
        extra_properties: More properties to request per object type, such as custom
            properties: ``{"contacts": ["favourite_colour"]}``. They become custom fields.
        sync_overlap: How far before the last sync to look for changes. New changes can
            take a few moments to reach HubSpot's search index, and re-reading a
            record is harmless.
    """

    source = "hubspot"
    entity_types: tuple[str, ...] = (
        EntityType.COMPANY,
        EntityType.CONTACT,
        EntityType.DEAL,
        EntityType.ACTIVITY,
    )

    def __init__(
        self,
        access_token: str | None = None,
        *,
        client: HubSpotClient | None = None,
        config: HubSpotConfig | None = None,
        entity_types: Iterable[str] | None = None,
        extra_properties: Mapping[str, Iterable[str]] | None = None,
        sync_overlap: timedelta = timedelta(minutes=5),
        name: str | None = None,
        mapper: Mapper | None = None,
    ) -> None:
        super().__init__(name=name, mapper=mapper)
        if (access_token is None) == (client is None):
            raise ConfigurationError("pass either access_token or client")
        if client is not None and config is not None:
            raise ConfigurationError("config only applies when passing access_token")
        self._owns_client = client is None
        self._client = client or HubSpotClient(AccessTokenAuth(access_token or ""), config=config)
        self._resources = HubSpotResources(self._client, extra_properties=extra_properties)
        self._sync_overlap = sync_overlap

        if entity_types is not None:
            self.entity_types = tuple(entity_types)
            for entity_type in self.entity_types:
                self._object_types(entity_type)
        if not self.entity_types:
            raise ConfigurationError("entity_types cannot be empty")

    def default_mapper(self) -> Mapper:
        return HubSpotMapper()

    async def authenticate(self) -> None:
        await self._resources.check_access(self._object_types(self.entity_types[0])[0])

    async def fetch(
        self, entity_type: str, *, since: datetime | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        changed_since = None if since is None else since - self._sync_overlap
        for object_type in self._object_types(entity_type):
            async for raw in self._resources.records(object_type, changed_since=changed_since):
                yield raw

    async def fetch_one(self, entity_type: str, source_id: str) -> dict[str, Any] | None:
        object_type, object_id = self._parse_source_id(entity_type, source_id)
        return await self._resources.record(object_type, object_id)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.close()

    @staticmethod
    def _object_types(entity_type: str) -> tuple[ObjectType, ...]:
        names = _ENTITY_OBJECT_TYPES.get(entity_type)
        if names is None:
            raise ConfigurationError(f"HubSpot has no entity type {entity_type!r}")
        return tuple(OBJECT_TYPES[name] for name in names)

    def _parse_source_id(self, entity_type: str, source_id: str) -> tuple[ObjectType, str]:
        object_types = self._object_types(entity_type)
        if entity_type != EntityType.ACTIVITY:
            return object_types[0], source_id
        name, _, object_id = source_id.partition(":")
        for object_type in object_types:
            if object_type.name == name and object_id:
                return object_type, object_id
        raise ConfigurationError(f"activity source ids look like 'calls:123', got {source_id!r}")
