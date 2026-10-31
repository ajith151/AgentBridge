"""The interface every data source implements."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from datetime import datetime
from types import TracebackType
from typing import ClassVar, Self

from agentbridge.normalization.mapper import Mapper
from agentbridge.normalization.models import SourceRecord


class BaseConnector(ABC):
    """Base class for connectors to external systems.

    A connector authenticates with one system and pages through its records,
    returning them unchanged as ``SourceRecord``s. Its ``mapper`` then turns
    them into ADM ``Record``s, so fetching and normalization can be tested and
    customised separately.

    Fetching is generic over entity types rather than one method per type
    (``fetch_contacts``, ``fetch_deals``, ...), so non-CRM sources such as ERP
    or HR systems fit the same interface, and the sync engine has a single code
    path for all of them.

    Subclasses set ``source`` and ``entity_types`` and implement
    ``authenticate``, ``fetch``, ``fetch_one`` and ``default_mapper``.
    """

    source: ClassVar[str]
    """Identifier for the kind of system, e.g. "hubspot"."""
    entity_types: tuple[str, ...] = ()
    """Entity types this connector fetches, synced in this order."""

    def __init__(self, *, name: str | None = None, mapper: Mapper | None = None) -> None:
        """
        Args:
            name: Unique name for this connection. Defaults to ``source``; set it when
                connecting the same kind of system more than once.
            mapper: Replaces the connector's default mapping, e.g. to map custom fields.
        """
        self.name = name or self.source
        self.mapper = mapper or self.default_mapper()

    @abstractmethod
    def default_mapper(self) -> Mapper:
        """The mapper used when none is passed to the constructor."""

    @abstractmethod
    async def authenticate(self) -> None:
        """Check credentials, refreshing tokens if needed.

        Raises:
            AuthenticationError: the source rejected the credentials.
        """

    @abstractmethod
    def fetch(
        self, entity_type: str, *, since: datetime | None = None
    ) -> AsyncIterator[SourceRecord]:
        """Yield every record of ``entity_type``, or only those changed after ``since``.

        Implement as an async generator that handles pagination internally. Yield
        deleted records with ``deleted=True`` when the source reports deletions.
        Yielding a record more than once is harmless, so when the source's
        timestamps are coarse or its change feed lags, overlap the ``since``
        window (e.g. query from ``since`` minus a few minutes) rather than risk
        missing changes.
        """

    @abstractmethod
    async def fetch_one(self, entity_type: str, source_id: str) -> SourceRecord | None:
        """Fetch one record by source id, e.g. after a webhook. ``None`` if it no longer exists."""

    async def close(self) -> None:
        """Release network clients and other resources."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    def __repr__(self) -> str:
        return f"{type(self).__name__}(name={self.name!r})"
