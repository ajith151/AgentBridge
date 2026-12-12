"""A store that keeps everything in process memory."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import Any

from agentbridge.normalization.models import Record
from agentbridge.security.permissions import can_read
from agentbridge.storage.base import BaseStore, RecordQuery

_STOPWORDS = frozenset(
    "a an and are as at be by for from in is of on or that the to with who what which".split()
)


class InMemoryStore(BaseStore):
    """The default store. Data is lost when the process exits.

    Text search is plain keyword matching, ranked by how many query words a
    record contains. To also search by meaning, wrap it in
    ``agentbridge.retrieval.VectorSearchStore`` (or give ``AgentBridge`` an embedder).
    """

    def __init__(self) -> None:
        self._records: dict[tuple[str, str], Record] = {}
        self._cursors: dict[str, datetime] = {}

    async def upsert(self, records: Sequence[Record]) -> None:
        for record in records:
            self._records[(record.metadata.tenant_id, record.id)] = record

    async def delete(self, record_ids: Sequence[str], *, tenant_id: str) -> None:
        for record_id in record_ids:
            self._records.pop((tenant_id, record_id), None)

    async def get(self, record_id: str, *, tenant_id: str) -> Record | None:
        return self._records.get((tenant_id, record_id))

    async def query(self, query: RecordQuery) -> list[Record]:
        matches = [
            record
            for (tenant_id, _), record in self._records.items()
            if tenant_id == query.tenant_id and _matches(record, query)
        ]
        if query.text:
            terms = _tokenize(query.text) - _STOPWORDS
            scored = [(len(terms & _record_tokens(record)), record) for record in matches]
            scored.sort(key=lambda item: item[0], reverse=True)
            matches = [record for score, record in scored if score > 0]
        return matches[: query.limit]

    async def get_cursor(self, key: str) -> datetime | None:
        return self._cursors.get(key)

    async def set_cursor(self, key: str, value: datetime) -> None:
        self._cursors[key] = value


def _matches(record: Record, query: RecordQuery) -> bool:
    if query.entity_type is not None and record.entity_type != query.entity_type:
        return False
    if query.source is not None and record.source != query.source:
        return False
    if query.related_to is not None and not any(
        link.target_id == query.related_to for link in record.relationships
    ):
        return False
    for key, expected in query.filters.items():
        value = _field_value(record, key)
        if isinstance(expected, list | tuple | set | frozenset):
            if value not in expected:
                return False
        elif value != expected:
            return False
    return can_read(query.principal, record)


def _field_value(record: Record, key: str) -> Any:
    data = record.data
    if key in type(data).model_fields and key != "custom_fields":
        return getattr(data, key)
    if data.model_extra and key in data.model_extra:
        return data.model_extra[key]
    return data.custom_fields.get(key)


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.lower()))


def _record_tokens(record: Record) -> set[str]:
    tokens: set[str] = set()
    for value in _leaf_values(record.data.model_dump(exclude_none=True)):
        if isinstance(value, str):
            tokens |= _tokenize(value)
    return tokens


def _leaf_values(value: Any) -> Iterator[Any]:
    if isinstance(value, dict):
        for item in value.values():
            yield from _leaf_values(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _leaf_values(item)
    else:
        yield value
