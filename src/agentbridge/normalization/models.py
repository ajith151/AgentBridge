"""The Agent Data Model (ADM).

Every connector's data is converted into ADM records. Agents only ever see
this shape, never a source system's native payloads, so an agent written
against HubSpot data works unchanged against Salesforce data.

A ``Record`` is a common envelope (ids, source, metadata, relationships) around
a typed ``EntityData`` payload. Fields with no common equivalent are kept in
``EntityData.custom_fields`` and the untouched source payload in
``Record.raw_data``, so normalization never loses information.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, Field, SerializeAsAny, model_validator


def utcnow() -> datetime:
    return datetime.now(UTC)


class EntityType(StrEnum):
    """Built-in entity types. Connectors may emit others; see ``register_entity_type``."""

    COMPANY = "company"
    CONTACT = "contact"
    DEAL = "deal"
    ACTIVITY = "activity"


class EntityData(BaseModel):
    """Typed payload of a record. Each entity type has a subclass."""

    model_config = ConfigDict(extra="forbid")

    custom_fields: dict[str, Any] = Field(default_factory=dict)
    """Source fields with no common equivalent, kept so nothing is lost."""


class GenericData(EntityData):
    """Payload for entity types that have no registered schema."""

    model_config = ConfigDict(extra="allow")


T = TypeVar("T", bound=EntityData)

_ENTITY_MODELS: dict[str, type[EntityData]] = {}


def register_entity_type(entity_type: str) -> Callable[[type[T]], type[T]]:
    """Class decorator that makes ``model`` the schema for ``entity_type`` records."""

    def decorator(model: type[T]) -> type[T]:
        existing = _ENTITY_MODELS.get(entity_type)
        if existing is not None and existing is not model:
            raise ValueError(
                f"entity type {entity_type!r} is already registered to {existing.__name__}"
            )
        _ENTITY_MODELS[str(entity_type)] = model
        return model

    return decorator


def get_entity_model(entity_type: str) -> type[EntityData]:
    """The schema registered for ``entity_type``, or ``GenericData`` if there is none."""
    return _ENTITY_MODELS.get(entity_type, GenericData)


@register_entity_type(EntityType.COMPANY)
class CompanyData(EntityData):
    name: str | None = None
    domain: str | None = None
    industry: str | None = None
    description: str | None = None
    phone: str | None = None
    employee_count: int | None = None
    annual_revenue: Decimal | None = None
    city: str | None = None
    country: str | None = None


@register_entity_type(EntityType.CONTACT)
class ContactData(EntityData):
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    phone: str | None = None
    job_title: str | None = None
    lifecycle_stage: str | None = None
    city: str | None = None
    country: str | None = None

    @property
    def full_name(self) -> str | None:
        name = " ".join(part for part in (self.first_name, self.last_name) if part)
        return name or None


class DealStatus(StrEnum):
    OPEN = "open"
    WON = "won"
    LOST = "lost"


@register_entity_type(EntityType.DEAL)
class DealData(EntityData):
    name: str | None = None
    amount: Decimal | None = None
    currency: str | None = None
    stage: str | None = None
    """The source's own stage label, e.g. "Proposal Sent"."""
    status: DealStatus | None = None
    """Open/won/lost, comparable across sources whatever their stage names."""
    pipeline: str | None = None
    close_date: date | None = None


class ActivityKind(StrEnum):
    CALL = "call"
    EMAIL = "email"
    MEETING = "meeting"
    NOTE = "note"
    TASK = "task"
    OTHER = "other"


@register_entity_type(EntityType.ACTIVITY)
class ActivityData(EntityData):
    kind: ActivityKind = ActivityKind.OTHER
    subject: str | None = None
    body: str | None = None
    occurred_at: datetime | None = None


class SourceLink(BaseModel):
    """A link from a source record to another record from the same connection."""

    model_config = ConfigDict(frozen=True)

    kind: str
    """What the link means, e.g. "works_at" or "associated_with"."""
    entity_type: str
    source_id: str


class SourceRecord(BaseModel):
    """A record after its source's mapper, in common terms but not yet validated.

    Mappers produce these from raw source data, so nothing here is specific to one
    system except ``payload``. ``to_record`` then builds and validates the ADM record,
    with the same code for every source.
    """

    entity_type: str
    source_id: str
    fields: dict[str, Any] = Field(default_factory=dict)
    """Values by ADM field name. Keys the entity's schema lacks become custom fields, as
    do the contents of a ``custom_fields`` key."""
    links: list[SourceLink] = Field(default_factory=list)
    access_tags: frozenset[str] = frozenset()
    payload: dict[str, Any] = Field(default_factory=dict)
    """The raw data this was mapped from, kept as ``Record.raw_data``."""
    created_at: datetime | None = None
    updated_at: datetime | None = None
    deleted: bool = False
    """True when the source reports the record was deleted."""


class Relationship(BaseModel):
    """A link from one record to another, e.g. a contact that works at a company."""

    model_config = ConfigDict(frozen=True)

    kind: str
    """What the link means, e.g. "works_at" or "associated_with"."""
    target_id: str
    """``Record.id`` of the linked record."""


class RecordMetadata(BaseModel):
    tenant_id: str = "default"
    source_created_at: datetime | None = None
    source_updated_at: datetime | None = None
    synced_at: datetime = Field(default_factory=utcnow)
    access_tags: frozenset[str] = frozenset()
    """Who may read the record; empty means anyone in the tenant. See ``security.can_read``."""


class Record(BaseModel):
    """One entity in the Agent Data Model."""

    id: str
    """Unique within a tenant: ``<connection>:<entity_type>:<source_id>``."""
    source: str
    """The kind of system it came from, e.g. "hubspot"."""
    connection: str
    """The connector instance it came from; differs from ``source`` when one system is
    connected more than once."""
    source_id: str
    """The record's id in the source system."""
    entity_type: str
    data: SerializeAsAny[EntityData]
    relationships: list[Relationship] = Field(default_factory=list)
    metadata: RecordMetadata = Field(default_factory=RecordMetadata)
    raw_data: dict[str, Any] = Field(default_factory=dict)
    """The untouched source payload."""

    @staticmethod
    def make_id(connection: str, entity_type: str, source_id: str) -> str:
        return f"{connection}:{entity_type}:{source_id}"

    @model_validator(mode="before")
    @classmethod
    def _parse_data(cls, values: Any) -> Any:
        # A plain dict in ``data`` (e.g. when loading from storage) is parsed with
        # the schema registered for the record's entity type.
        if isinstance(values, Mapping) and isinstance(values.get("data"), Mapping):
            model = get_entity_model(values.get("entity_type", ""))
            values = {**values, "data": model.model_validate(values["data"])}
        return values

    @model_validator(mode="after")
    def _check_data_type(self) -> Record:
        expected = get_entity_model(self.entity_type)
        if not isinstance(self.data, expected):
            raise ValueError(
                f"{self.entity_type!r} records need {expected.__name__} data, "
                f"got {type(self.data).__name__}"
            )
        return self
