"""Pulls records from connectors into a store."""

from __future__ import annotations

from dataclasses import dataclass, field

from agentbridge.connectors.base import BaseConnector
from agentbridge.core.exceptions import MappingError
from agentbridge.normalization.models import Record, utcnow
from agentbridge.normalization.transformer import MappingContext, to_record
from agentbridge.storage.base import BaseStore


@dataclass
class ConnectorSyncResult:
    connection: str
    upserted: int = 0
    deleted: int = 0
    skipped: int = 0
    """Records that failed to map; ``errors`` says why."""
    errors: list[str] = field(default_factory=list)
    error: Exception | None = None
    """The error that stopped this connector's sync, if one did."""

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass
class SyncReport:
    results: list[ConnectorSyncResult]

    @property
    def ok(self) -> bool:
        return all(result.ok for result in self.results)

    @property
    def failed(self) -> list[ConnectorSyncResult]:
        return [result for result in self.results if not result.ok]


class Synchronizer:
    """Runs full and incremental syncs of one connector at a time.

    Incremental syncs resume from a cursor per connection and entity type: the
    newest ``updated_at`` seen in the previous sync, but never later than when
    that sync started, because a record read early on may have changed since. The
    cursor only moves forward once an entity type has synced completely, so an
    interrupted sync is retried from the same point. Records that fail to map are
    skipped and reported rather than stopping the sync.
    """

    def __init__(self, store: BaseStore, *, tenant_id: str, batch_size: int = 500) -> None:
        self.store = store
        self.tenant_id = tenant_id
        self.batch_size = batch_size

    def cursor_key(self, connection: str, entity_type: str) -> str:
        return f"{self.tenant_id}:{connection}:{entity_type}"

    async def sync(self, connector: BaseConnector, *, full: bool = False) -> ConnectorSyncResult:
        result = ConnectorSyncResult(connection=connector.name)
        ctx = MappingContext(
            source=connector.source, connection=connector.name, tenant_id=self.tenant_id
        )
        try:
            await connector.authenticate()
            for entity_type in connector.entity_types:
                await self._sync_entity_type(connector, entity_type, ctx, full, result)
        except Exception as exc:  # reported to the caller via SyncReport
            result.error = exc
        return result

    async def _sync_entity_type(
        self,
        connector: BaseConnector,
        entity_type: str,
        ctx: MappingContext,
        full: bool,
        result: ConnectorSyncResult,
    ) -> None:
        started_at = utcnow()
        key = self.cursor_key(connector.name, entity_type)
        since = None if full else await self.store.get_cursor(key)
        newest = since
        upserts: list[Record] = []
        deletes: list[str] = []

        async for raw in connector.fetch(entity_type, since=since):
            try:
                source_record = connector.mapper.map(entity_type, raw)
                updated_at = source_record.updated_at
                if updated_at is not None and (newest is None or updated_at > newest):
                    newest = updated_at
                if source_record.deleted:
                    deletes.append(ctx.record_id(entity_type, source_record.source_id))
                else:
                    upserts.append(to_record(source_record, ctx))
            except MappingError as exc:
                result.skipped += 1
                result.errors.append(str(exc))
            if len(upserts) + len(deletes) >= self.batch_size:
                await self._flush(upserts, deletes, result)

        await self._flush(upserts, deletes, result)
        if newest is not None:
            newest = min(newest, started_at)
            if newest != since:
                await self.store.set_cursor(key, newest)

    async def _flush(
        self, upserts: list[Record], deletes: list[str], result: ConnectorSyncResult
    ) -> None:
        if upserts:
            await self.store.upsert(upserts)
            result.upserted += len(upserts)
            upserts.clear()
        if deletes:
            await self.store.delete(deletes, tenant_id=self.tenant_id)
            result.deleted += len(deletes)
            deletes.clear()
