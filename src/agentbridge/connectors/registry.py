"""Connector discovery.

Connectors are looked up by their ``source`` name. They become available
either through the ``register_connector`` decorator or through the
``agentbridge.connectors`` entry point group, which lets a separate package
ship a connector without changing AgentBridge::

    # pyproject.toml of agentbridge-pipedrive
    [project.entry-points."agentbridge.connectors"]
    pipedrive = "agentbridge_pipedrive:PipedriveConnector"

Entry points are only imported when first requested, so connectors with heavy
dependencies cost nothing until they are used.
"""

from __future__ import annotations

from importlib.metadata import entry_points
from typing import TypeVar

from agentbridge.connectors.base import BaseConnector
from agentbridge.core.exceptions import ConfigurationError, ConnectorNotFoundError

ENTRY_POINT_GROUP = "agentbridge.connectors"

C = TypeVar("C", bound=type[BaseConnector])

_connectors: dict[str, type[BaseConnector]] = {}


def register_connector(cls: C) -> C:
    """Class decorator that registers a connector under its ``source`` name."""
    existing = _connectors.get(cls.source)
    if existing is not None and existing is not cls:
        raise ConfigurationError(
            f"connector source {cls.source!r} is already registered to {existing.__qualname__}"
        )
    _connectors[cls.source] = cls
    return cls


def get_connector_class(source: str) -> type[BaseConnector]:
    """The connector class registered for ``source``, loading its entry point if needed."""
    if source not in _connectors:
        _load_entry_point(source)
    try:
        return _connectors[source]
    except KeyError:
        available = ", ".join(available_connectors()) or "none"
        raise ConnectorNotFoundError(
            f"no connector named {source!r} (available: {available})"
        ) from None


def available_connectors() -> list[str]:
    """Names of all registered and installed connectors."""
    installed = {ep.name for ep in entry_points(group=ENTRY_POINT_GROUP)}
    return sorted(installed | _connectors.keys())


def _load_entry_point(source: str) -> None:
    for ep in entry_points(group=ENTRY_POINT_GROUP, name=source):
        cls = ep.load()
        if not (isinstance(cls, type) and issubclass(cls, BaseConnector)):
            raise ConfigurationError(f"entry point {ep.value!r} is not a BaseConnector subclass")
        if cls.source != source:
            raise ConfigurationError(
                f"entry point {source!r} loads {cls.__qualname__}, whose source is {cls.source!r}"
            )
        register_connector(cls)
