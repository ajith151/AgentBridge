"""Builds validated ADM Records from SourceRecords. The same code serves every source."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agentbridge.core.exceptions import MappingError
from agentbridge.normalization.models import (
    Record,
    RecordMetadata,
    Relationship,
    SourceRecord,
    get_entity_model,
)


@dataclass(frozen=True)
class MappingContext:
    """Where the records being transformed came from."""

    source: str
    connection: str
    tenant_id: str

    def record_id(self, entity_type: str, source_id: str) -> str:
        """The ``Record.id`` for a record from this connection."""
        return Record.make_id(self.connection, entity_type, source_id)


def to_record(source: SourceRecord, ctx: MappingContext) -> Record:
    """Validate a SourceRecord against its entity's schema and build the ADM Record.

    Raises:
        MappingError: The values don't fit the schema, e.g. text in a number field.
    """
    model = get_entity_model(source.entity_type)
    known: dict[str, Any] = {}
    custom: dict[str, Any] = {}
    for key, value in source.fields.items():
        if key == "custom_fields":
            custom.update(value or {})
        elif key in model.model_fields:
            known[key] = value
        else:
            custom[key] = value
    try:
        return Record(
            id=ctx.record_id(source.entity_type, source.source_id),
            source=ctx.source,
            connection=ctx.connection,
            source_id=source.source_id,
            entity_type=source.entity_type,
            data=model(**known, custom_fields=custom),
            relationships=[
                Relationship(
                    kind=link.kind, target_id=ctx.record_id(link.entity_type, link.source_id)
                )
                for link in source.links
            ],
            metadata=RecordMetadata(
                tenant_id=ctx.tenant_id,
                source_created_at=source.created_at,
                source_updated_at=source.updated_at,
                access_tags=source.access_tags,
            ),
            raw_data=source.payload,
        )
    except (ValueError, TypeError) as exc:  # pydantic's ValidationError is a ValueError.
        raise MappingError(f"cannot map {source.entity_type} {source.source_id!r}: {exc}") from exc
