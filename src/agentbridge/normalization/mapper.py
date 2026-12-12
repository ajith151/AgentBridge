"""Translation of one source's raw data into source-neutral SourceRecords."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from agentbridge.core.exceptions import MappingError
from agentbridge.normalization.models import SourceLink, SourceRecord


def domain_from_website(website: Any) -> str | None:
    """A company's domain from its website: ``https://www.abc.example/about`` -> ``abc.example``.

    CRMs that only store a website use this to fill the ADM's ``domain``.
    """
    if not isinstance(website, str) or not website.strip():
        return None
    text = website.strip()
    try:
        host = urlsplit(text if "//" in text else f"//{text}").hostname
    except ValueError:  # e.g. an unclosed IPv6 bracket
        return None
    return host.removeprefix("www.") if host else None


class Mapper:
    """Translates raw records from one kind of source into SourceRecords.

    Subclasses add a ``map_<entity_type>`` method per supported entity type, e.g.
    ``map_company(raw) -> SourceRecord``. This is the only place that needs to know
    a source's field names; everything after it is shared by all sources.
    """

    def map(self, entity_type: str, raw: dict[str, Any]) -> SourceRecord:
        try:
            return self.convert(entity_type, raw)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            # pydantic's ValidationError is a ValueError.
            raise MappingError(f"cannot map {entity_type} {raw.get('id')!r}: {exc}") from exc

    def convert(self, entity_type: str, raw: dict[str, Any]) -> SourceRecord:
        method = getattr(self, f"map_{entity_type}", None)
        if method is None:
            raise MappingError(
                f"{type(self).__name__} has no map_{entity_type} method "
                f"for entity type {entity_type!r}"
            )
        record: SourceRecord = method(raw)
        return record


# Raw keys PassthroughMapper reads as record envelope rather than entity data.
_ENVELOPE_KEYS = frozenset(
    {"id", "created_at", "updated_at", "deleted", "relationships", "access_tags"}
)


class PassthroughMapper(Mapper):
    """Maps raw records that already use ADM field names.

    ``id`` is required. These keys are read as envelope, and all others as fields:

    - ``created_at``, ``updated_at``, ``deleted``
    - ``relationships``: list of ``{"kind", "entity_type", "id"}`` dicts pointing at
      records from the same connection.
    - ``access_tags``: list of tags restricting who can read the record.
    """

    def convert(self, entity_type: str, raw: dict[str, Any]) -> SourceRecord:
        return SourceRecord(
            entity_type=entity_type,
            source_id=str(raw["id"]),
            fields={key: value for key, value in raw.items() if key not in _ENVELOPE_KEYS},
            links=[
                SourceLink(
                    kind=link["kind"], entity_type=link["entity_type"], source_id=str(link["id"])
                )
                for link in raw.get("relationships") or []
            ],
            access_tags=frozenset(raw.get("access_tags") or ()),
            payload=raw,
            created_at=raw.get("created_at"),
            updated_at=raw.get("updated_at"),
            deleted=bool(raw.get("deleted", False)),
        )
