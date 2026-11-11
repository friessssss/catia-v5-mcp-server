"""Small helpers shared by the platform endpoint modules."""

from __future__ import annotations

import re
import time
from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import Any

from catia_mcp.errors import InvalidArgument

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}$")


def safe_id(value: Any, what: str = "id") -> str:
    """Ids go into URL paths: accept only id-shaped text (physical ids are
    32 hex characters)."""
    text = str(value or "").strip()
    if not _ID.match(text):
        raise InvalidArgument(
            f"{what} must be a platform object id (letters, digits, '.', '_' or '-'), got "
            f"{text[:40]!r}."
        )
    return text


def chunks(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def unique(items: Any) -> list[Any]:
    return list(dict.fromkeys(items))


def now_ms() -> int:
    return int(time.time() * 1000)


def normalize_ein(value: Any) -> str:
    """Enterprise Item Numbers lose leading zeros in spreadsheets: compare
    with them stripped."""
    text = str(value or "").strip()
    return text.lstrip("0") or ("0" if text else "")


def parse_platform_date(value: Any) -> datetime | None:
    """Search dates are US-format strings (`MM/DD/YYYY hh:mm:ss AM`), not ISO."""
    text = str(value or "").strip()
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def members(payload: Any, wrapper: str | None = None) -> list[dict[str, Any]]:
    """`member[]` of a modeler response, unwrapping the per-item wrapper key
    some services add (derivedOutputRule, engRepInstance, ...)."""
    if isinstance(payload, dict):
        items = payload.get("member")
        if items is None:
            return []
    elif isinstance(payload, list):
        items = payload
    else:
        return []
    out = []
    for item in items:
        if wrapper and isinstance(item, dict) and isinstance(item.get(wrapper), dict):
            item = item[wrapper]
        if isinstance(item, dict):
            out.append(item)
    return out
