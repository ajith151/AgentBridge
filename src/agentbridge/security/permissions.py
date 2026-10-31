"""Record-level access control.

Records carry ``metadata.access_tags``; principals carry ``tags``. A record with
no tags is readable by anyone in its tenant, and a tagged record only by
principals that share at least one of its tags. The rule is deliberately simple
so that storage backends can apply it inside their own queries (e.g. as an
array-overlap condition in SQL) instead of filtering results afterwards.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from agentbridge.normalization.models import Record


@dataclass(frozen=True)
class Principal:
    """The identity a query runs as: usually an agent, or the user it acts for."""

    id: str
    tags: frozenset[str] = field(default_factory=frozenset)


def can_read(principal: Principal | None, record: Record) -> bool:
    """Whether ``principal`` may read ``record``.

    ``None`` stands for trusted code calling the SDK directly, which sees
    everything. Anything exposing records to agents (such as the MCP server)
    must pass a real principal.
    """
    tags = record.metadata.access_tags
    if principal is None or not tags:
        return True
    return not tags.isdisjoint(principal.tags)
