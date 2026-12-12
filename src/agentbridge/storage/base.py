"""The interface every storage backend implements."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agentbridge.normalization.models import Record
from agentbridge.security.permissions import Principal


@dataclass(frozen=True)
class RecordQuery:
    """Which records to return. All conditions must match."""

    tenant_id: str
    text: str | None = None
    """Free-text query; when set, results are ranked by relevance."""
    entity_type: str | None = None
    source: str | None = None
    filters: Mapping[str, Any] = field(default_factory=dict)
    """Exact matches on entity data fields (custom fields included). A list, tuple
    or set value matches any of its items."""
    principal: Principal | None = None
    """Only return records this principal can read (see ``security.can_read``)."""
    related_to: str | None = None
    """Only return records with a relationship pointing at this ``Record.id``, e.g. the
    contacts and deals linked to one company."""
    limit: int = 100


class BaseStore(ABC):
    """Persists ADM records and sync cursors.

    Records are keyed by ``(record.metadata.tenant_id, record.id)``, so one store
    can hold several tenants.
    """

    @abstractmethod
    async def upsert(self, records: Sequence[Record]) -> None:
        """Insert records, replacing any with the same tenant and id."""

    @abstractmethod
    async def delete(self, record_ids: Sequence[str], *, tenant_id: str) -> None:
        """Remove records; ids that don't exist are ignored."""

    @abstractmethod
    async def get(self, record_id: str, *, tenant_id: str) -> Record | None: ...

    @abstractmethod
    async def query(self, query: RecordQuery) -> list[Record]: ...

    @abstractmethod
    async def get_cursor(self, key: str) -> datetime | None:
        """The incremental sync position saved under ``key``, if any."""

    @abstractmethod
    async def set_cursor(self, key: str, value: datetime) -> None: ...

    async def close(self) -> None:
        """Release connections and other resources."""
