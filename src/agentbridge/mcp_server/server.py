"""The MCP server: lets any MCP-capable agent app read AgentBridge's records.

Tools are read-only and always run as a ``Principal``, so access tags apply to
everything an agent sees. Records are returned in the Agent Data Model, without
the source's raw payload, and lists are capped so an agent fetches what it needs
rather than the whole dataset.

https://modelcontextprotocol.io/specification
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import Field

from agentbridge.core.bridge import AgentBridge
from agentbridge.core.exceptions import AgentBridgeError
from agentbridge.ingestion.synchronizer import SyncReport
from agentbridge.normalization.models import Record, get_entity_model, utcnow
from agentbridge.retrieval.store import VectorSearchStore
from agentbridge.security.permissions import Principal

try:
    from mcp.server.mcpserver import Context, MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations
except ModuleNotFoundError as exc:
    raise ModuleNotFoundError(
        "the MCP server needs the mcp package; install it with: pip install agentbridge[mcp]"
    ) from exc

logger = logging.getLogger(__name__)

PrincipalResolver = Callable[[Context], Principal | None]
"""Works out who is asking from the request, e.g. from an authenticated HTTP session.
Returning ``None`` refuses the request."""

Transport = Literal["stdio", "streamable-http"]

_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
_LIST_TEXT_LIMIT = 500
_TRUNCATED = " … [truncated; call get_record for the full text]"
_MAX_REPORTED_ERRORS = 5

_INSTRUCTIONS = """\
AgentBridge holds CRM data (companies, contacts, deals and activities such as calls,
emails, meetings, notes and tasks) copied from systems like HubSpot, Salesforce and
Zoho CRM, translated into one standard format whichever system it came from.

Start with describe_data to see which kinds of records and fields exist and how
fresh the data is. Use search_records for questions in words, get_records for exact
field values (e.g. {"industry": "Technology"} or {"status": "open"}), get_record for
one record by id, and get_related_records to follow links, e.g. from a company to its
contacts and deals. Ask for what you need; results are capped.
"""


@dataclass
class ConnectionStatus:
    """How one connection's last sync went."""

    connection: str
    ok: bool
    finished_at: datetime
    upserted: int = 0
    deleted: int = 0
    skipped: int = 0
    error: str | None = None
    skipped_reasons: list[str] = field(default_factory=list)


class SyncRunner:
    """Keeps the bridge's copy fresh while the server runs.

    A full copy can take a while, so it runs in the background and tools answer
    from whatever has been copied so far; ``describe_data`` reports progress. A
    failed connector is reported and retried on the next run, without stopping the
    server or the other connectors.

    Args:
        bridge: The bridge to sync.
        interval: Time between syncs after the first. ``None`` syncs once.
        on_start: Whether to sync as soon as the server starts.
    """

    def __init__(
        self,
        bridge: AgentBridge,
        *,
        interval: timedelta | None = timedelta(minutes=15),
        on_start: bool = True,
    ) -> None:
        if interval is not None and interval <= timedelta(0):
            raise ValueError("sync interval must be positive")
        self.bridge = bridge
        self.interval = interval
        self.on_start = on_start
        self.running = False
        self.last_started: datetime | None = None
        self.last_finished: datetime | None = None
        self.connections: dict[str, ConnectionStatus] = {}
        self._lock = asyncio.Lock()

    async def run_once(self, *, full: bool = False) -> SyncReport | None:
        """Sync every connector now. ``None`` if the sync couldn't start at all."""
        async with self._lock:
            self.running = True
            self.last_started = utcnow()
            try:
                report = await self.bridge.sync(full=full, raise_on_error=False)
            except Exception:
                logger.exception("AgentBridge sync could not start")
                return None
            finally:
                self.running = False
                self.last_finished = utcnow()
            for result in report.results:
                status = ConnectionStatus(
                    connection=result.connection,
                    ok=result.ok,
                    finished_at=self.last_finished,
                    upserted=result.upserted,
                    deleted=result.deleted,
                    skipped=result.skipped,
                    error=None if result.error is None else _describe(result.error),
                    skipped_reasons=result.errors[:_MAX_REPORTED_ERRORS],
                )
                self.connections[result.connection] = status
                if result.ok:
                    logger.info(
                        "synced %s: %d saved, %d deleted, %d skipped",
                        result.connection,
                        result.upserted,
                        result.deleted,
                        result.skipped,
                    )
                else:
                    logger.warning("sync of %s failed: %s", result.connection, status.error)
            return report

    async def run_forever(self) -> None:
        """Sync on start (if set), then every ``interval`` until cancelled."""
        if self.on_start:
            await self.run_once()
        while self.interval is not None:
            await asyncio.sleep(self.interval.total_seconds())
            await self.run_once()

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "last_started": _iso(self.last_started),
            "last_finished": _iso(self.last_finished),
            "interval_minutes": (
                None if self.interval is None else self.interval.total_seconds() / 60
            ),
            "connections": [
                {
                    "connection": s.connection,
                    "ok": s.ok,
                    "finished_at": _iso(s.finished_at),
                    "saved": s.upserted,
                    "deleted": s.deleted,
                    "skipped": s.skipped,
                    **({"error": s.error} if s.error else {}),
                    **({"skipped_reasons": s.skipped_reasons} if s.skipped_reasons else {}),
                }
                for s in self.connections.values()
            ],
        }


def create_server(
    bridge: AgentBridge,
    *,
    principal: Principal | PrincipalResolver,
    sync: SyncRunner | None = None,
    name: str = "AgentBridge",
    max_results: int = 50,
) -> MCPServer[Any]:
    """Build an MCP server that serves ``bridge``'s records to agents.

    Args:
        bridge: Where the records come from. Register connectors before serving.
        principal: Who every request runs as, or a function that works it out per
            request. There's deliberately no default: an MCP client is an agent, and
            agents must only see what their principal may.
        sync: Reported by ``describe_data``. ``serve`` runs it in the background.
        name: The name MCP clients show for this server.
        max_results: The most records one tool call returns.
    """
    if max_results < 1:
        raise ValueError("max_results must be at least 1")
    server: MCPServer[Any] = MCPServer(name, instructions=_INSTRUCTIONS)

    def who(ctx: Context) -> Principal:
        found = principal(ctx) if callable(principal) else principal
        if found is None:
            raise ToolError("this client is not allowed to read AgentBridge records")
        return found

    def known_entity_types() -> list[str]:
        types = {t for c in bridge.connectors.values() for t in c.entity_types}
        return sorted(types)

    def check_entity_type(entity_type: str | None) -> None:
        known = known_entity_types()
        if entity_type is not None and known and entity_type not in known:
            raise ToolError(f"unknown entity_type {entity_type!r}; use one of: {', '.join(known)}")

    def check_source(source: str | None) -> None:
        known = sorted({c.source for c in bridge.connectors.values()})
        if source is not None and known and source not in known:
            raise ToolError(f"unknown source {source!r}; use one of: {', '.join(known)}")

    def cap(limit: int) -> int:
        return min(limit, max_results)

    @server.tool(annotations=_READ_ONLY)
    async def search_records(
        query: Annotated[str, Field(description="What to look for, in words.", min_length=1)],
        ctx: Context,
        entity_type: Annotated[
            str | None,
            Field(description="Only this kind of record, e.g. company, contact, deal, activity."),
        ] = None,
        source: Annotated[
            str | None, Field(description="Only records from this system, e.g. salesforce.")
        ] = None,
        filters: Annotated[
            dict[str, Any] | None,
            Field(
                description="Exact field values every result must have, e.g. "
                '{"country": "India"}. A list matches any of its values.'
            ),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="Most results to return.")] = 10,
    ) -> dict[str, Any]:
        """Find records relevant to a question in words, most relevant first.

        Long texts in results are shortened; get_record returns a record in full.
        """
        check_entity_type(entity_type)
        check_source(source)
        records = await bridge.search(
            query,
            entity_type=entity_type,
            source=source,
            filters=filters,
            limit=cap(limit),
            principal=who(ctx),
        )
        return _listing(records)

    @server.tool(annotations=_READ_ONLY)
    async def get_records(
        ctx: Context,
        entity_type: Annotated[
            str | None,
            Field(description="Only this kind of record, e.g. company, contact, deal, activity."),
        ] = None,
        source: Annotated[
            str | None, Field(description="Only records from this system, e.g. hubspot.")
        ] = None,
        filters: Annotated[
            dict[str, Any] | None,
            Field(
                description="Exact field values every result must have, e.g. "
                '{"industry": "Technology"} or {"status": ["open", "won"]}. '
                "Custom fields can be used by name. A list matches any of its values."
            ),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="Most results to return.")] = 20,
    ) -> dict[str, Any]:
        """List records with exact field values, such as all open deals or Indian companies.

        Long texts in results are shortened; get_record returns a record in full.
        """
        check_entity_type(entity_type)
        check_source(source)
        records = await bridge.get_records(
            entity_type,
            source=source,
            filters=filters,
            limit=cap(limit),
            principal=who(ctx),
        )
        return _listing(records)

    @server.tool(annotations=_READ_ONLY)
    async def get_record(
        record_id: Annotated[
            str,
            Field(
                description="The record's id, as other tools return it, e.g. hubspot:company:1001.",
                min_length=1,
            ),
        ],
        ctx: Context,
    ) -> dict[str, Any]:
        """Get one record in full, with the ids of the records it links to."""
        record = await bridge.get(record_id, principal=who(ctx))
        if record is None:
            raise ToolError(f"no record {record_id!r} that you can read")
        return {"record": record_view(record)}

    @server.tool(annotations=_READ_ONLY)
    async def get_related_records(
        record_id: Annotated[str, Field(description="The record to start from.", min_length=1)],
        ctx: Context,
        entity_type: Annotated[
            str | None,
            Field(description="Only related records of this kind, e.g. deal."),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="Most results to return.")] = 20,
    ) -> dict[str, Any]:
        """Follow a record's links both ways: what it links to (a contact's company) and
        what links to it (a company's contacts, deals and activities)."""
        check_entity_type(entity_type)
        asker = who(ctx)
        record = await bridge.get(record_id, principal=asker)
        if record is None:
            raise ToolError(f"no record {record_id!r} that you can read")
        related: list[dict[str, Any]] = []
        for link in record.relationships:
            target = await bridge.get(link.target_id, principal=asker)
            if target is not None and entity_type in (None, target.entity_type):
                related.append(
                    {"direction": "links_to", "kind": link.kind, "record": _short(target)}
                )
        linking = await bridge.get_records(
            entity_type, related_to=record_id, limit=cap(limit), principal=asker
        )
        for source_record in linking:
            kinds = [r.kind for r in source_record.relationships if r.target_id == record_id]
            related.append(
                {"direction": "linked_from", "kind": kinds[0], "record": _short(source_record)}
            )
        shown = related[: cap(limit)]
        return {"record_id": record_id, "count": len(shown), "related": shown}

    @server.tool(annotations=_READ_ONLY)
    async def describe_data(ctx: Context) -> dict[str, Any]:
        """What data is available: the connected systems, the kinds of records and their
        fields (usable in filters), and when the data was last refreshed."""
        asker = who(ctx)
        entity_types = {}
        for entity_type in known_entity_types():
            model = get_entity_model(entity_type)
            entity_types[entity_type] = {
                "fields": [n for n in model.model_fields if n != "custom_fields"],
                "note": "Fields the source has beyond these are in custom_fields; "
                "filter on them by name.",
            }
        return {
            "principal": asker.id,
            "connections": [
                {"name": c.name, "source": c.source, "entity_types": list(c.entity_types)}
                for c in bridge.connectors.values()
            ],
            "entity_types": entity_types,
            "sync": None if sync is None else sync.status(),
            "search": _search_info(bridge),
            "max_results": max_results,
        }

    return server


def _search_info(bridge: AgentBridge) -> dict[str, Any]:
    """How search_records ranks, so an agent knows whether rewording a question helps."""
    store = bridge.store
    if isinstance(store, VectorSearchStore) and store.mode != "keyword":
        return {
            "mode": store.mode,
            "embedder": store.embedder.name,
            "note": "Finds records by meaning"
            + (" and by their words." if store.mode == "hybrid" else "."),
        }
    return {"mode": "keyword", "note": "Matches the words of the query; try other wordings."}


async def serve(
    server: MCPServer[Any],
    bridge: AgentBridge,
    *,
    sync: SyncRunner | None = None,
    transport: Transport = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
) -> None:
    """Run ``server`` until the client disconnects (stdio) or the process is stopped,
    syncing in the background, then close the bridge."""
    sync_task = asyncio.create_task(sync.run_forever()) if sync is not None else None
    try:
        if transport == "stdio":
            await server.run_stdio_async()
        else:
            await server.run_streamable_http_async(host=host, port=port)
    finally:
        if sync_task is not None:
            sync_task.cancel()
            with suppress(asyncio.CancelledError):
                await sync_task
        await bridge.close()


def record_view(record: Record, *, text_limit: int | None = None) -> dict[str, Any]:
    """A record as agents see it: the ADM data and links, without the raw payload."""
    data = record.data.model_dump(mode="json", exclude_none=True)
    if not data.get("custom_fields"):
        data.pop("custom_fields", None)
    if text_limit is not None:
        data = _shorten(data, text_limit)
    view: dict[str, Any] = {
        "id": record.id,
        "entity_type": record.entity_type,
        "source": record.source,
        "connection": record.connection,
        "data": data,
    }
    if record.relationships:
        view["links"] = [{"kind": r.kind, "target_id": r.target_id} for r in record.relationships]
    if record.metadata.source_updated_at is not None:
        view["updated_at"] = record.metadata.source_updated_at.isoformat()
    return view


def _short(record: Record) -> dict[str, Any]:
    return record_view(record, text_limit=_LIST_TEXT_LIMIT)


def _listing(records: list[Record]) -> dict[str, Any]:
    return {"count": len(records), "records": [_short(r) for r in records]}


def _shorten(value: Any, limit: int) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + _TRUNCATED
    if isinstance(value, dict):
        return {k: _shorten(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_shorten(v, limit) for v in value]
    return value


def _describe(error: BaseException) -> str:
    # AgentBridge's own errors are written to be shown; other types might carry internals.
    if isinstance(error, AgentBridgeError):
        return str(error)
    return f"{type(error).__name__} (see the server log)"


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()
