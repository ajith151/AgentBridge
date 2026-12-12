"""The MCP server's settings file.

A TOML file says who the server answers as, which systems to connect, and how
often to sync. Secrets don't belong in it: write ``${NAME}`` and the value is
read from the environment variable ``NAME`` when the server starts::

    name = "AgentBridge"
    tenant_id = "acme"

    [principal]                      # who every request runs as
    id = "sales-agent-india"
    tags = ["territory:india"]       # sees untagged records plus these tags

    [sync]
    on_start = true
    interval_minutes = 15            # 0 syncs only at start

    [[connectors]]
    type = "hubspot"
    access_token = "${HUBSPOT_TOKEN}"

    [[connectors]]
    type = "zoho_crm"
    client_id = "${ZOHO_CLIENT_ID}"
    client_secret = "${ZOHO_CLIENT_SECRET}"
    refresh_token = "${ZOHO_REFRESH_TOKEN}"
    data_center = "in"

Every key of a ``[[connectors]]`` entry except ``type`` is passed to that
connector's constructor.

An optional ``[search]`` table turns on search by meaning::

    [search]
    embedder = "hashing"             # offline, no model needed
    mode = "hybrid"                  # or "semantic" or "keyword"

    [search]
    embedder = "openai-compatible"   # any OpenAI-style embeddings API
    model = "text-embedding-3-small"
    api_key = "${OPENAI_API_KEY}"
    min_similarity = 0.25

Keys other than ``embedder``, ``mode`` and ``min_similarity`` go to the embedder.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from agentbridge.connectors.registry import get_connector_class
from agentbridge.core.bridge import AgentBridge
from agentbridge.core.exceptions import ConfigurationError
from agentbridge.retrieval import Embedder, HashingEmbedder, SearchMode, VectorSearchStore
from agentbridge.security.permissions import Principal
from agentbridge.storage.base import BaseStore
from agentbridge.storage.memory import InMemoryStore

_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_TOP_LEVEL = frozenset(
    {"name", "tenant_id", "max_results", "principal", "sync", "connectors", "search"}
)
_EMBEDDERS = ("hashing", "openai-compatible")
_SEARCH_MODES = ("hybrid", "semantic", "keyword")


@dataclass(frozen=True)
class SearchSpec:
    embedder: str
    """``hashing`` or ``openai-compatible``."""
    mode: SearchMode = "hybrid"
    min_similarity: float | None = None
    options: Mapping[str, Any] = field(default_factory=dict)
    """Passed to the embedder, e.g. ``model`` and ``api_key``."""

    def build_store(self) -> BaseStore:
        """An in-memory store that searches by meaning with this embedder."""
        embedder: Embedder
        try:
            if self.embedder == "hashing":
                embedder = HashingEmbedder(**self.options)
            else:
                from agentbridge.retrieval.http_embedder import OpenAICompatibleEmbedder

                embedder = OpenAICompatibleEmbedder(**self.options)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(f"search ({self.embedder}): {exc}") from None
        return VectorSearchStore(
            InMemoryStore(), embedder, mode=self.mode, min_similarity=self.min_similarity
        )


@dataclass(frozen=True)
class ConnectorSpec:
    type: str
    """The connector's registered name, e.g. ``hubspot`` or ``salesforce``."""
    options: Mapping[str, Any]
    """Constructor arguments, with ``${NAME}`` already replaced."""


@dataclass(frozen=True)
class ServerConfig:
    principal: Principal
    connectors: tuple[ConnectorSpec, ...]
    name: str = "AgentBridge"
    tenant_id: str = "default"
    max_results: int = 50
    sync_on_start: bool = True
    sync_interval: timedelta | None = timedelta(minutes=15)
    search: SearchSpec | None = None
    """Search by meaning; ``None`` searches by keywords."""

    def build_bridge(self) -> AgentBridge:
        """An ``AgentBridge`` with every configured connector registered."""
        store = None if self.search is None else self.search.build_store()
        bridge = AgentBridge(tenant_id=self.tenant_id, store=store)
        for index, spec in enumerate(self.connectors):
            where = f"connectors[{index}] ({spec.type})"
            connector_class = get_connector_class(spec.type)
            try:
                connector = connector_class(**spec.options)
            except TypeError as exc:
                raise ConfigurationError(f"{where}: {exc}") from None
            except ConfigurationError as exc:
                raise ConfigurationError(f"{where}: {exc}") from None
            bridge.register(connector)
        return bridge


def load_config(path: str | Path, *, environ: Mapping[str, str] | None = None) -> ServerConfig:
    """Read and check a settings file.

    Raises:
        ConfigurationError: The file is missing, isn't valid TOML, or a setting is
            wrong or refers to an environment variable that isn't set.
    """
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigurationError(f"no settings file at {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigurationError(f"{path} is not valid TOML: {exc}") from None
    return parse_config(raw, environ=os.environ if environ is None else environ)


def parse_config(raw: Mapping[str, Any], *, environ: Mapping[str, str]) -> ServerConfig:
    """Check settings already read from TOML (or built in code)."""
    unknown = raw.keys() - _TOP_LEVEL
    if unknown:
        raise ConfigurationError(f"unknown settings: {', '.join(sorted(unknown))}")

    principal = raw.get("principal")
    if not isinstance(principal, Mapping) or not isinstance(principal.get("id"), str):
        raise ConfigurationError(
            "the MCP server needs a [principal] with an id: every agent request runs as it. "
            "Give it tags = [...] to see tagged records; with tags = [] it sees only "
            "untagged ones"
        )
    tags = principal.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise ConfigurationError("principal.tags must be a list of strings")

    connectors = raw.get("connectors")
    if not isinstance(connectors, list) or not connectors:
        raise ConfigurationError("add at least one [[connectors]] entry")
    specs = []
    for index, entry in enumerate(connectors):
        if not isinstance(entry, Mapping) or not isinstance(entry.get("type"), str):
            raise ConfigurationError(f'connectors[{index}] needs a type, e.g. type = "hubspot"')
        options = {k: v for k, v in entry.items() if k != "type"}
        specs.append(
            ConnectorSpec(
                type=entry["type"],
                options=_expand(options, environ, f"connectors[{index}]"),
            )
        )

    sync = raw.get("sync", {})
    if not isinstance(sync, Mapping):
        raise ConfigurationError("[sync] must be a table")
    minutes = sync.get("interval_minutes", 15)
    if not isinstance(minutes, int | float) or isinstance(minutes, bool) or minutes < 0:
        raise ConfigurationError("sync.interval_minutes must be a number, 0 or more")
    on_start = sync.get("on_start", True)
    if not isinstance(on_start, bool):
        raise ConfigurationError("sync.on_start must be true or false")

    max_results = raw.get("max_results", 50)
    if not isinstance(max_results, int) or isinstance(max_results, bool) or max_results < 1:
        raise ConfigurationError("max_results must be a whole number, 1 or more")

    search = None if "search" not in raw else _search(raw["search"], environ)

    return ServerConfig(
        principal=Principal(id=principal["id"], tags=frozenset(tags)),
        connectors=tuple(specs),
        name=str(raw.get("name", "AgentBridge")),
        tenant_id=str(raw.get("tenant_id", "default")),
        max_results=max_results,
        sync_on_start=on_start,
        sync_interval=timedelta(minutes=minutes) if minutes else None,
        search=search,
    )


def _search(raw: Any, environ: Mapping[str, str]) -> SearchSpec:
    if not isinstance(raw, Mapping):
        raise ConfigurationError("[search] must be a table")
    embedder = raw.get("embedder")
    if embedder not in _EMBEDDERS:
        raise ConfigurationError(f"search.embedder must be one of: {', '.join(_EMBEDDERS)}")
    mode = raw.get("mode", "hybrid")
    if mode not in _SEARCH_MODES:
        raise ConfigurationError(f"search.mode must be one of: {', '.join(_SEARCH_MODES)}")
    min_similarity = raw.get("min_similarity")
    if min_similarity is not None and (
        not isinstance(min_similarity, int | float)
        or isinstance(min_similarity, bool)
        or not -1 <= min_similarity <= 1
    ):
        raise ConfigurationError("search.min_similarity must be a number from -1 to 1")
    options = {k: v for k, v in raw.items() if k not in ("embedder", "mode", "min_similarity")}
    return SearchSpec(
        embedder=embedder,
        mode=mode,
        min_similarity=None if min_similarity is None else float(min_similarity),
        options=_expand(options, environ, "search"),
    )


def _expand(value: Any, environ: Mapping[str, str], where: str) -> Any:
    """Replace ``${NAME}`` in strings with environment variables, all the way down."""
    if isinstance(value, str):

        def lookup(match: re.Match[str]) -> str:
            name = match[1]
            if name not in environ:
                raise ConfigurationError(f"{where} uses ${{{name}}}, but {name} is not set")
            return environ[name]

        return _VARIABLE.sub(lookup, value)
    if isinstance(value, Mapping):
        return {k: _expand(v, environ, f"{where}.{k}") for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v, environ, f"{where}[{i}]") for i, v in enumerate(value)]
    return value
