"""Conversion of a connector's SourceRecords into ADM Records."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agentbridge.core.exceptions import MappingError
from agentbridge.normalization.models import (
    EntityData,
    Record,
    RecordMetadata,
    Relationship,
    SourceRecord,
    get_entity_model,
)


@dataclass(frozen=True)
class MappingContext:
    """Where the records being mapped came from."""

    source: str
    connection: str
    tenant_id: str

    def record_id(self, entity_type: str, source_id: str) -> str:
        """The ``Record.id`` for a record from this connection, for building relationships."""
        return Record.make_id(self.connection, entity_type, source_id)


class Mapper:
    """Converts SourceRecords from one kind of source into ADM Records.

    Subclasses add a ``map_<entity_type>`` method per supported entity type, e.g.
    ``map_company(record) -> CompanyData``. Override ``relationships`` to link
    records together and ``access_tags`` to restrict who can read them.
    """

    def to_record(self, record: SourceRecord, ctx: MappingContext) -> Record:
        try:
            return Record(
                id=ctx.record_id(record.entity_type, record.source_id),
                source=ctx.source,
                connection=ctx.connection,
                source_id=record.source_id,
                entity_type=record.entity_type,
                data=self.build_data(record),
                relationships=self.relationships(record, ctx),
                metadata=RecordMetadata(
                    tenant_id=ctx.tenant_id,
                    source_created_at=record.created_at,
                    source_updated_at=record.updated_at,
                    access_tags=self.access_tags(record),
                ),
                raw_data=record.payload,
            )
        # pydantic's ValidationError is a ValueError.
        except (ValueError, TypeError, KeyError) as exc:
            raise MappingError(
                f"cannot map {record.entity_type} {record.source_id!r}: {exc}"
            ) from exc

    def build_data(self, record: SourceRecord) -> EntityData:
        method = getattr(self, f"map_{record.entity_type}", None)
        if method is None:
            raise MappingError(
                f"{type(self).__name__} has no map_{record.entity_type} method "
                f"for entity type {record.entity_type!r}"
            )
        data: EntityData = method(record)
        return data

    def relationships(self, record: SourceRecord, ctx: MappingContext) -> list[Relationship]:
        return []

    def access_tags(self, record: SourceRecord) -> frozenset[str]:
        return frozenset()


# Payload keys PassthroughMapper treats as record envelope rather than entity data.
_ENVELOPE_KEYS = frozenset(
    {"id", "created_at", "updated_at", "deleted", "relationships", "access_tags", "custom_fields"}
)


class PassthroughMapper(Mapper):
    """Maps payloads that already use ADM field names.

    Keys that match the entity schema's fields fill those fields; any other key
    goes into ``custom_fields``. These keys are read as envelope instead:

    - ``relationships``: list of ``{"kind", "entity_type", "id"}`` dicts pointing at
      records from the same connection.
    - ``access_tags``: list of tags restricting who can read the record.
    - ``custom_fields``: merged into the record's custom fields.
    """

    def build_data(self, record: SourceRecord) -> EntityData:
        model = get_entity_model(record.entity_type)
        fields: dict[str, Any] = {}
        custom: dict[str, Any] = dict(record.payload.get("custom_fields") or {})
        for key, value in record.payload.items():
            if key in _ENVELOPE_KEYS:
                continue
            if key in model.model_fields:
                fields[key] = value
            else:
                custom[key] = value
        return model(**fields, custom_fields=custom)

    def relationships(self, record: SourceRecord, ctx: MappingContext) -> list[Relationship]:
        return [
            Relationship(
                kind=link["kind"], target_id=ctx.record_id(link["entity_type"], link["id"])
            )
            for link in record.payload.get("relationships") or []
        ]

    def access_tags(self, record: SourceRecord) -> frozenset[str]:
        return frozenset(record.payload.get("access_tags") or ())
