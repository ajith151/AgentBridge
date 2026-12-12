"""The text that stands for a record when it is embedded."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

from agentbridge.normalization.models import Record

MAX_TEXT_LENGTH = 4000
"""Longer texts are cut, bounding the cost of embedding a record with, say, a long email."""


def record_text(record: Record, *, max_length: int = MAX_TEXT_LENGTH) -> str:
    """A record's data as labelled lines, the way a person would read it::

        type: company
        name: ABC Technologies
        industry: Technology
        tier c: Gold

    Labels are included because they carry meaning ("industry: Technology" says more
    than "Technology"). Ids, links and the raw payload are left out: they're noise to
    an embedding model.
    """
    data = record.data.model_dump(mode="json", exclude_none=True)
    custom = data.pop("custom_fields", None) or {}
    lines = [f"type: {record.entity_type}"]
    lines += [f"{label}: {value}" for label, value in _flatten(data)]
    lines += [f"{label}: {value}" for label, value in _flatten(custom)]
    return "\n".join(lines)[:max_length]


def _flatten(values: Mapping[str, Any], prefix: str = "") -> Iterator[tuple[str, str]]:
    for key, value in values.items():
        label = f"{prefix}{_label(key)}"
        if isinstance(value, Mapping):
            yield from _flatten(value, f"{label} ")
        elif isinstance(value, list):
            items = [
                str(item) for item in value if item not in (None, "") and not isinstance(item, dict)
            ]
            if items:
                yield label, ", ".join(items)
        elif value not in (None, ""):
            yield label, str(value)


def _label(key: str) -> str:
    # first_name -> "first name", Tier__c -> "tier c": closer to how people write.
    return " ".join(part for part in key.replace("$", "").lower().split("_") if part)
