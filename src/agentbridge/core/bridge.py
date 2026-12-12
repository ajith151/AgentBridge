"""The AgentBridge facade: the main entry point for developers."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING, Any, Self

from agentbridge.connectors.base import BaseConnector
from agentbridge.core.exceptions import ConfigurationError, SyncError
from agentbridge.ingestion.synchronizer import Synchronizer, SyncReport
from agentbridge.normalization.models import Record
from agentbridge.security.permissions import Principal, can_read
from agentbridge.storage.base import BaseStore, RecordQuery
from agentbridge.storage.memory import InMemoryStore

if TYPE_CHECKING:
    from agentbridge.retrieval.embedders import Embedder
    from agentbridge.retrieval.store import SearchMode


class AgentBridge:
    """Connects data sources, keeps their records in sync, and serves them to agents.

    ::

        bridge = AgentBridge()
        bridge.register(MemoryConnector({"company": [...]}))
        await bridge.sync()
        companies = await bridge.get_records("company", filters={"industry": "Technology"})

    Read methods take an optional ``principal``. Without one the caller is
    trusted and sees every record in the tenant; anything exposing data to
    agents should always pass one.
    """

    def __init__(
        self,
        *,
        store: BaseStore | None = None,
        tenant_id: str = "default",
        embedder: Embedder | None = None,
        search_mode: SearchMode = "hybrid",
    ) -> None:
        """
        Args:
            store: Where records are kept. Defaults to an ``InMemoryStore``.
            tenant_id: Isolates this bridge's records from other tenants sharing the store.
            embedder: Turns on search by meaning: records are embedded as they're saved,
                and ``search`` ranks by meaning as well as words. See
                ``agentbridge.retrieval``. Without one, search matches keywords.
            search_mode: With an embedder, how ``search`` ranks: ``hybrid`` (meaning and
                words), ``semantic`` (meaning only) or ``keyword``.
        """
        store = store or InMemoryStore()
        if embedder is not None:
            # Imported here so the core stays light for people who don't use vectors.
            from agentbridge.retrieval.store import VectorSearchStore

            store = VectorSearchStore(store, embedder, mode=search_mode)
        self.store = store
        self.tenant_id = tenant_id
        self._connectors: dict[str, BaseConnector] = {}

    @property
    def connectors(self) -> Mapping[str, BaseConnector]:
        """Registered connectors by name (read-only)."""
        return MappingProxyType(self._connectors)

    def register(self, connector: BaseConnector) -> BaseConnector:
        """Add a connector. Returns it, for chaining."""
        if connector.name in self._connectors:
            raise ConfigurationError(
                f"a connector named {connector.name!r} is already registered; "
                "pass name=... to connect the same system more than once"
            )
        self._connectors[connector.name] = connector
        return connector

    async def sync(
        self,
        *,
        full: bool = False,
        connectors: Iterable[str] | None = None,
        raise_on_error: bool = True,
    ) -> SyncReport:
        """Pull new and changed records from connectors into the store.

        Connectors sync concurrently. After the first sync, each one only fetches
        what changed since its last sync, unless ``full`` is set.

        Args:
            full: Re-fetch everything instead of only changes.
            connectors: Names of the connectors to sync. Defaults to all of them.
            raise_on_error: Raise ``SyncError`` if any connector failed. The others
                still sync either way.
        """
        targets = self._select(connectors)
        synchronizer = Synchronizer(self.store, tenant_id=self.tenant_id)
        results = await asyncio.gather(*(synchronizer.sync(c, full=full) for c in targets))
        report = SyncReport(results=list(results))
        if raise_on_error and not report.ok:
            names = ", ".join(result.connection for result in report.failed)
            raise SyncError(f"sync failed for {names}", report) from report.failed[0].error
        return report

    async def get_records(
        self,
        entity_type: str | None = None,
        *,
        source: str | None = None,
        filters: Mapping[str, Any] | None = None,
        related_to: str | None = None,
        limit: int = 100,
        principal: Principal | None = None,
    ) -> list[Record]:
        """Records matching exact field values, e.g. ``filters={"industry": "Technology"}``.

        ``related_to`` keeps only records linking to that ``Record.id``, e.g. the
        contacts that work at a company.
        """
        return await self.store.query(
            RecordQuery(
                tenant_id=self.tenant_id,
                entity_type=entity_type,
                source=source,
                filters=filters or {},
                principal=principal,
                related_to=related_to,
                limit=limit,
            )
        )

    async def search(
        self,
        query: str,
        *,
        entity_type: str | None = None,
        source: str | None = None,
        filters: Mapping[str, Any] | None = None,
        limit: int = 10,
        principal: Principal | None = None,
    ) -> list[Record]:
        """Records relevant to a natural-language ``query``, most relevant first.

        With an ``embedder`` this finds records by meaning as well as by their words.
        """
        return await self.store.query(
            RecordQuery(
                tenant_id=self.tenant_id,
                text=query,
                entity_type=entity_type,
                source=source,
                filters=filters or {},
                principal=principal,
                limit=limit,
            )
        )

    async def get(self, record_id: str, *, principal: Principal | None = None) -> Record | None:
        """One record by its ``Record.id``, or ``None`` if missing or not readable."""
        record = await self.store.get(record_id, tenant_id=self.tenant_id)
        if record is None or not can_read(principal, record):
            return None
        return record

    async def close(self) -> None:
        """Close every connector and the store."""
        await asyncio.gather(*(connector.close() for connector in self._connectors.values()))
        await self.store.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    def _select(self, names: Iterable[str] | None) -> list[BaseConnector]:
        if names is None:
            if not self._connectors:
                raise ConfigurationError("no connectors registered; call register() first")
            return list(self._connectors.values())
        selected = []
        for name in names:
            if name not in self._connectors:
                raise ConfigurationError(f"no connector named {name!r} is registered")
            selected.append(self._connectors[name])
        return selected
