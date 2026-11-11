"""Federated search (3DSearch index), on its own host.

Verified by the notes: `physicalid:<id>` resolves an object. The index record
carries lifecycle facets only (no part number or enterprise attributes), and
the physical id in the index can differ from the structure id for electrical
objects. Other query fields are untested.
"""

from __future__ import annotations

from typing import Any

from catia_mcp.errors import InvalidArgument
from catia_mcp.platform.client import PlatformClient
from catia_mcp.platform.util import now_ms

MAX_RESULTS = 200


def search(
    client: PlatformClient, query: str, *, start: int = 0, nresults: int = 50
) -> dict[str, Any]:
    query = (query or "").strip()
    if not query:
        raise InvalidArgument("query is required.")
    if not 1 <= nresults <= MAX_RESULTS:
        raise InvalidArgument(f"The page size must be 1 to {MAX_RESULTS}.")
    if start < 0:
        raise InvalidArgument("start must be 0 or more.")
    payload = client.call(
        "POST",
        "/federated/search",
        family="fedsearch",
        target="fedsearch",
        body={
            "with_indexing_date": False,
            "with_synthesis": False,
            "with_synthesis_attribute": False,
            "with_nls": False,
            "nresults": nresults,
            "locale": "en",
            "query": query,
            "tenant": client.config.tenant,
            "start": start,
            "label": f"catia-mcp-{now_ms()}",
        },
    )
    results = []
    if isinstance(payload, dict):
        results = payload.get("results")
        if results is None:
            results = payload.get("data") or []
    nmatch = payload.get("nmatch") if isinstance(payload, dict) else None
    try:
        total = int(nmatch) if nmatch is not None else None
    except (TypeError, ValueError):
        total = None
    more = total > start + len(results) if total is not None else len(results) >= nresults
    return {
        "results": results,
        "match_count": total,
        "start": start,
        "has_more": more,
        "next_start": start + len(results) if more and results else None,
    }
