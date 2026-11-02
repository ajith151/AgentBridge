"""A connector that serves records held in Python dicts."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Mapping
from datetime import datetime
from typing import Any

from pydantic import TypeAdapter

from agentbridge.connectors.base import BaseConnector
from agentbridge.connectors.registry import register_connector
from agentbridge.normalization.mapper import Mapper, PassthroughMapper

_TIMESTAMP: TypeAdapter[datetime | None] = TypeAdapter(datetime | None)


@register_connector
class MemoryConnector(BaseConnector):
    """Serves records from Python dicts: for tests, demos and small internal datasets.

    Records use ADM field names (see ``PassthroughMapper``) plus ``id``
    (required), and optionally ``created_at``, ``updated_at`` (timezone-aware) and
    ``deleted``::

        MemoryConnector({
            "company": [{"id": "1", "name": "ABC Technologies", "industry": "Technology"}],
        })
    """

    source = "memory"

    def __init__(
        self,
        records: Mapping[str, Iterable[Mapping[str, Any]]],
        *,
        name: str | None = None,
        mapper: Mapper | None = None,
    ) -> None:
        super().__init__(name=name, mapper=mapper)
        self._records: dict[str, dict[str, dict[str, Any]]] = {}
        for entity_type, payloads in records.items():
            for payload in payloads:
                self.put(entity_type, payload)

    def put(self, entity_type: str, payload: Mapping[str, Any]) -> None:
        """Add or replace a record, as if it changed in the source."""
        self._records.setdefault(str(entity_type), {})[str(payload["id"])] = dict(payload)
        self.entity_types = tuple(self._records)

    def default_mapper(self) -> Mapper:
        return PassthroughMapper()

    async def authenticate(self) -> None:
        pass

    async def fetch(
        self, entity_type: str, *, since: datetime | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        for payload in list(self._records.get(entity_type, {}).values()):
            updated_at = _TIMESTAMP.validate_python(payload.get("updated_at"))
            if since is None or updated_at is None or updated_at > since:
                yield payload

    async def fetch_one(self, entity_type: str, source_id: str) -> dict[str, Any] | None:
        payload = self._records.get(entity_type, {}).get(source_id)
        if payload is None or payload.get("deleted"):
            return None
        return payload
