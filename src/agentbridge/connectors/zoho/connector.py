"""Connects one Zoho CRM organisation to AgentBridge."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from agentbridge.connectors.base import BaseConnector
from agentbridge.connectors.http import Auth
from agentbridge.connectors.registry import register_connector
from agentbridge.connectors.zoho.auth import api_domain, refresh_token_auth, static_token_auth
from agentbridge.connectors.zoho.client import ZohoClient, ZohoConfig
from agentbridge.connectors.zoho.mapper import PREFIXED_MODULES, ZohoMapper
from agentbridge.connectors.zoho.resources import MODULES, Module, ZohoResources
from agentbridge.core.exceptions import ConfigurationError
from agentbridge.normalization.mapper import Mapper
from agentbridge.normalization.models import EntityType

_ENTITY_MODULES: dict[str, tuple[str, ...]] = {
    EntityType.COMPANY: ("Accounts",),
    EntityType.CONTACT: ("Contacts", "Leads"),
    EntityType.DEAL: ("Deals",),
    EntityType.ACTIVITY: ("Calls", "Events", "Tasks", "Notes"),
}


@register_connector
class ZohoCRMConnector(BaseConnector):
    """Syncs accounts, contacts, leads, deals and activities from one Zoho CRM organisation.

    They become companies, contacts (leads too, with ``lifecycle_stage="lead"``),
    deals and activities (calls, meetings, tasks and notes). Data flows from
    ``ZohoClient`` through ``ZohoResources``, which returns raw records, to
    ``ZohoMapper``.

    Log in with a self client's refresh token, from the data centre the account is in::

        ZohoCRMConnector(
            client_id="1000.XXXX", client_secret="...", refresh_token="1000.xxxx", data_center="in"
        )

    The token needs the ``ZohoCRM.modules.READ`` scope (or narrower module scopes).

    Args:
        client_id: The Zoho API client's id.
        client_secret: The Zoho API client's secret.
        refresh_token: A refresh token for the account.
        data_center: Where the account lives: ``com`` (US), ``eu``, ``in``, ``com.au``,
            ``jp``, ``ca``, ``sa``, ``uk`` or ``com.cn``.
        access_token: A ready access token instead of the three above. It expires after
            an hour and can't be renewed, so it only suits short scripts.
        client: A ready-made client, instead of credentials. The caller closes it.
        config: Client settings, such as ``api_version``, when passing credentials.
        entity_types: What to sync. Defaults to everything.
        include_leads: Whether ``contact`` includes leads as well as contacts.
        extra_fields: More fields to read per module, such as custom fields:
            ``{"Accounts": ["Tier"]}``. They become custom fields.
        sync_overlap: How far before the last sync to look for changes. Zoho records
            times to the second, and re-reading a record is harmless.
    """

    source = "zoho_crm"
    entity_types: tuple[str, ...] = (
        EntityType.COMPANY,
        EntityType.CONTACT,
        EntityType.DEAL,
        EntityType.ACTIVITY,
    )

    def __init__(
        self,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        refresh_token: str | None = None,
        data_center: str = "com",
        access_token: str | None = None,
        client: ZohoClient | None = None,
        config: ZohoConfig | None = None,
        entity_types: Iterable[str] | None = None,
        include_leads: bool = True,
        extra_fields: Mapping[str, Iterable[str]] | None = None,
        sync_overlap: timedelta = timedelta(minutes=5),
        name: str | None = None,
        mapper: Mapper | None = None,
    ) -> None:
        super().__init__(name=name, mapper=mapper)
        credentials = (client_id, client_secret, refresh_token, access_token)
        if client is not None:
            if any(value is not None for value in credentials) or config is not None:
                raise ConfigurationError("pass either client or credentials, not both")
            self._owns_client = False
            self._client = client
        else:
            auth = _auth(
                client_id=client_id,
                client_secret=client_secret,
                refresh_token=refresh_token,
                access_token=access_token,
                data_center=data_center,
            )
            config = config or ZohoConfig()
            if config.base_url is None:
                config = replace(config, base_url=api_domain(data_center))
            self._owns_client = True
            self._client = ZohoClient(auth, config=config)
        self._resources = ZohoResources(self._client, extra_fields=extra_fields)
        self._sync_overlap = sync_overlap
        self._include_leads = include_leads

        if entity_types is not None:
            self.entity_types = tuple(entity_types)
            for entity_type in self.entity_types:
                self._modules(entity_type)
        if not self.entity_types:
            raise ConfigurationError("entity_types cannot be empty")

    def default_mapper(self) -> Mapper:
        return ZohoMapper()

    async def authenticate(self) -> None:
        await self._resources.check_access(self._modules(self.entity_types[0])[0])

    async def fetch(
        self, entity_type: str, *, since: datetime | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        changed_since = None if since is None else since - self._sync_overlap
        for module in self._modules(entity_type):
            async for raw in self._resources.records(module, changed_since=changed_since):
                yield raw

    async def fetch_one(self, entity_type: str, source_id: str) -> dict[str, Any] | None:
        module, record_id = self._parse_source_id(entity_type, source_id)
        return await self._resources.record(module, record_id)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.close()

    def _modules(self, entity_type: str) -> tuple[Module, ...]:
        names = _ENTITY_MODULES.get(entity_type)
        if names is None:
            raise ConfigurationError(f"Zoho CRM has no entity type {entity_type!r}")
        if not self._include_leads:
            names = tuple(name for name in names if name != "Leads")
        return tuple(MODULES[name] for name in names)

    def _parse_source_id(self, entity_type: str, source_id: str) -> tuple[Module, str]:
        """Undo the mapper's prefixes: ``calls:123``, ``leads:123``, or a bare id."""
        modules = self._modules(entity_type)
        prefix, sep, record_id = source_id.partition(":")
        for module in modules:
            if module.name in PREFIXED_MODULES:
                if sep and record_id and prefix == module.name.lower():
                    return module, record_id
            elif not sep and source_id:
                return module, source_id
        expected = " or ".join(
            f"'{m.name.lower()}:123'" if m.name in PREFIXED_MODULES else "'123'" for m in modules
        )
        raise ConfigurationError(
            f"Zoho CRM {entity_type} source ids look like {expected}, got {source_id!r}"
        )


def _auth(
    *,
    client_id: str | None,
    client_secret: str | None,
    refresh_token: str | None,
    access_token: str | None,
    data_center: str,
) -> Auth:
    oauth = (client_id, client_secret, refresh_token)
    if access_token is not None:
        if any(value is not None for value in oauth):
            raise ConfigurationError("pass access_token or OAuth client credentials, not both")
        return static_token_auth(access_token)
    if any(value is None for value in oauth):
        raise ConfigurationError("pass client_id, client_secret and refresh_token, or access_token")
    assert client_id is not None and client_secret is not None and refresh_token is not None
    return refresh_token_auth(
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
        data_center=data_center,
    )
